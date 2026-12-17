# A competency gap alone is not a review trigger - the same rule the
# dashboard review queue applies (see review_triggers).
from api.dashboard.review_triggers import review_flags, technical_flags


def _role_display_name(role_code):
    return (role_code or "").replace("_", " ").title()


def _candidate_queryset_for_owner(owner_type, owner):
    from api.candidates.models import Candidate

    if owner_type == "COMPANY":
        return Candidate.objects.filter(company=owner)
    return Candidate.objects.filter(created_by=owner)


def _scored_summaries_for_owner(owner_type, owner):
    """A candidate's session is "comparable" once it has real scored
    competency results - EVALUATED or REQUIRES_HUMAN_REVIEW (that status
    only means a human still needs to sign off, the scoring itself already
    ran) - never PENDING/PARTIALLY_EVALUATED/EVALUATION_FAILED."""
    from api.evaluations.models import SessionEvaluationSummary

    candidates = _candidate_queryset_for_owner(owner_type, owner)
    return (
        SessionEvaluationSummary.objects
        .filter(
            candidate__in=candidates,
            status__in=[
                SessionEvaluationSummary.STATUS_EVALUATED,
                SessionEvaluationSummary.STATUS_REQUIRES_HUMAN_REVIEW,
            ],
        )
        .exclude(session__role_code="")
        .select_related("session", "candidate", "evaluation")
    )


def get_comparison_accounts():
    """Admin/Superadmin step 0 of Candidate Comparison: the accounts
    (B2B companies and B2C users) with at least one comparable role - the
    same test get_comparable_roles applies, so picking any listed account
    always leads to a non-empty role list. Comparison never mixes accounts
    - each company or B2C user is compared within its own candidates and
    its own current rule sets, exactly as that account sees it on its own
    dashboard - so the admin first picks whose candidates to compare."""
    from api.accounts.models import Company, User
    from api.core.constants import Roles
    from api.evaluations.models import SessionEvaluationSummary

    scored = (
        SessionEvaluationSummary.objects
        .filter(status__in=[
            SessionEvaluationSummary.STATUS_EVALUATED,
            SessionEvaluationSummary.STATUS_REQUIRES_HUMAN_REVIEW,
        ])
        .exclude(session__role_code="")
    )
    company_ids = set(scored.filter(candidate__company__isnull=False).values_list("candidate__company_id", flat=True))
    user_ids = set(
        scored.filter(candidate__company__isnull=True, candidate__created_by__role=Roles.B2C)
        .values_list("candidate__created_by_id", flat=True)
    )

    owners = [("COMPANY", c, c.name, "") for c in Company.objects.filter(id__in=company_ids)]
    owners += [("USER", u, u.get_full_name() or u.email, u.email) for u in User.objects.filter(id__in=user_ids)]

    accounts = []
    for owner_type, owner, name, email in owners:
        roles = get_comparable_roles(owner_type=owner_type, owner=owner)
        if not roles:
            continue
        accounts.append({
            "owner_type": owner_type,
            "owner_id": str(owner.public_id),
            "name": name,
            "email": email,
            "candidate_count": sum(r["candidate_count"] for r in roles),
        })
    accounts.sort(key=lambda a: (a["owner_type"], a["name"].lower()))
    return accounts


def resolve_comparison_owner(owner_type, owner_id):
    """Turns an admin's (owner_type, owner_id) selection back into the
    owner object the rest of this module scopes by, or None. A USER owner
    must be a B2C account - B2B users' candidates are compared under their
    company, never per individual user."""
    from api.accounts.models import Company, User
    from api.core.constants import Roles
    from api.core.public_ids import build_object_identifier_filter

    try:
        lookup = build_object_identifier_filter(owner_id)
    except ValueError:
        return None
    if owner_type == "COMPANY":
        return Company.objects.filter(**lookup).first()
    if owner_type == "USER":
        return User.objects.filter(role=Roles.B2C, **lookup).first()
    return None


def _current_rule_set_ids(owner_type, owner, role_code):
    """The ScoringRuleSets a brand-new evaluation under this role would be
    scored against today - one per assessment type (Full and Screening each
    have their own rule set for a role). Mirrors ScoringService's own
    "most recently created, is_active" selection (company-specific rule set
    first, falling back to a non-company one), per evaluation_tier.

    This is what Candidate Comparison treats as "this role's current,
    compatible assessment version" (spec item 2): nothing in the data model
    automatically retires an older ScoringRuleSet once a newer one is added
    for the same role, so without this check two candidates scored months
    apart under genuinely different rules would silently end up side by
    side in one table.

    Previously this picked a single newest rule set per role, ignoring the
    tier. The approved bank creates the Full rule set and then the
    Screening one, so Screening always won and every Full Assessment
    candidate was excluded from comparison."""
    from api.evaluations.models import ScoringRuleSet

    company = owner if owner_type == "COMPANY" else None
    active = ScoringRuleSet.objects.filter(role_code=role_code, is_active=True).order_by("-created_at")
    current = set()
    for tier in active.values_list("evaluation_tier", flat=True).distinct():
        tier_sets = active.filter(evaluation_tier=tier)
        rule_set = tier_sets.filter(company=company).first() if company is not None else None
        if rule_set is None:
            rule_set = tier_sets.filter(company__isnull=True).first() or tier_sets.first()
        if rule_set is not None:
            current.add(rule_set.id)
    return current


def _current_rule_set_ids_by_role(owner_type, owner, role_codes):
    return {role_code: _current_rule_set_ids(owner_type, owner, role_code) for role_code in role_codes}


def _latest_current_summary(summaries):
    """A candidate's comparison result: their most complete current
    assessment - the latest Full Assessment if they have one, otherwise
    their latest Screening."""
    from django.db.models import Case, IntegerField, Value, When

    from api.core.constants import InterviewEvaluationTier

    return (
        summaries.annotate(
            tier_rank=Case(
                When(rule_set__evaluation_tier=InterviewEvaluationTier.FULL, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("tier_rank", "-created_at")
        .first()
    )


def get_comparable_roles(*, owner_type, owner):
    """Step 1 of Candidate Comparison: every role_code with at least one
    candidate whose LATEST evaluation under that role is both actually
    scored AND scored under that role's current ScoringRuleSet version -
    a candidate whose only scored attempt used a now-superseded rule set
    doesn't count here, since they would not actually be selectable in
    step 2 either (see get_eligible_candidates). Counts distinct
    candidates, not evaluations - a candidate re-assessed twice under the
    same role still counts once."""
    summaries = _scored_summaries_for_owner(owner_type, owner)
    rows = list(summaries.values("session__role_code", "session__role_name", "candidate_id", "rule_set_id"))
    role_codes = {row["session__role_code"] for row in rows}
    current_rule_set_by_role = _current_rule_set_ids_by_role(owner_type, owner, role_codes)

    by_role = {}
    # The role's display name is the one its sessions carry (the name the
    # report and certificate print, e.g. "Housekeeper" for domestic_worker),
    # so the comparison never names the same role differently.
    names = {}
    for row in rows:
        role_code = row["session__role_code"]
        if row["session__role_name"]:
            names.setdefault(role_code, row["session__role_name"])
        if row["rule_set_id"] not in current_rule_set_by_role.get(role_code, set()):
            continue
        by_role.setdefault(role_code, set()).add(row["candidate_id"])
    return [
        {
            "role_code": role_code,
            "role_name": names.get(role_code) or _role_display_name(role_code),
            "candidate_count": len(ids),
        }
        for role_code, ids in sorted(by_role.items(), key=lambda kv: kv[0])
    ]


def get_eligible_candidates(*, owner_type, owner, role_code):
    """Step 2 of Candidate Comparison: candidates with a scored evaluation
    under this exact role_code, scored under that role's CURRENT
    ScoringRuleSet - the only ones eligible to be selected for comparison
    once a role is chosen (see _current_rule_set_ids for why this matters:
    a candidate's only matching evaluation might have used a since-
    superseded, incompatible version of the rules). A candidate
    re-assessed since the rules changed is still eligible, via their newer,
    current-version attempt - only the stale attempt itself is excluded."""
    current_rule_set_ids = _current_rule_set_ids(owner_type, owner, role_code)
    summaries = (
        _scored_summaries_for_owner(owner_type, owner)
        .filter(session__role_code=role_code, rule_set_id__in=current_rule_set_ids)
        .order_by("-created_at")
    )
    seen = {}
    for summary in summaries:
        seen.setdefault(summary.candidate_id, summary.candidate)
    return [
        {
            "candidate_id": str(c.public_id),
            "candidate_name": c.get_full_name(),
            "job_role": c.get_job_role_display(),
        }
        for c in seen.values()
    ]


READINESS_LABELS = {
    "READY": ("Ready", "جاهز"),
    "NOT_READY": ("Not Ready", "غير جاهز"),
    "PARTIALLY_READY": ("Partially Ready", "جاهز جزئيًا"),
    "INCOMPLETE": ("Insufficient Evidence", "أدلة غير كافية"),
    "PENDING": ("Pending", "قيد المراجعة"),
}


def _readiness_display(readiness_status, language):
    idx = 1 if language == "ar" else 0
    return READINESS_LABELS.get(readiness_status, READINESS_LABELS["PENDING"])[idx]


# Fixed order _build_critical_competency_status always returns its 5
# canonical dimensions in (api/reports/services.py) - zipping positionally
# against this is safe and avoids re-deriving the risk-key matching logic
# that function already owns.
DIMENSION_KEYS_IN_ORDER = ("SAFETY", "HYGIENE", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL")


def _dimension_label(index, language):
    """The approved name of a report dimension, in the viewer's language -
    never the label stored in the report, which is in the language the
    candidate was assessed in."""
    from api.reports.services import EvaluationReportService

    names = (
        EvaluationReportService.CANONICAL_COMPETENCY_DIMENSIONS_AR
        if language == "ar" else EvaluationReportService.CANONICAL_COMPETENCY_DIMENSIONS
    )
    return names[index]


EVALUATOR_STATUS_BY_RISK = {
    # The report's own wording for each recorded risk level
    # (EvaluationReportService's critical competency status).
    "Low": ("Meets Standard", "يستوفي المعيار", "good"),
    "Medium": ("Review Needed", "مراجعة مطلوبة", "warn"),
    "High": ("Attention Required", "يتطلب اهتمامًا", "danger"),
}


def _evaluator_status_items(payload, language="en"):
    """An evaluator-rated (scheduled) report stores its ratings in
    competency_breakdown and their risk levels in risk_indicators, and has
    no critical_competency_status. Restate those recorded values in the
    critical_competency_status shape, in dimension order, so a scheduled
    assessment shows its competency results in a comparison - including as
    the original assessment of a Before & After. Nothing is re-scored."""
    from api.reports.services import EvaluationReportService

    breakdown = {
        row.get("competency_code"): row
        for row in payload.get("competency_breakdown") or []
        if row.get("source") == "EVALUATOR_ASSESSMENT"
    }
    if not breakdown:
        return []
    risks = payload.get("risk_indicators") or {}
    items = []
    for dim_key in DIMENSION_KEYS_IN_ORDER:
        row = breakdown.get(dim_key) or {}
        value = row.get("percentage")
        if value is None:
            label = "غير مقيَّم" if language == "ar" else "Not Assessed"
            items.append({"percentage": 0, "status_label": label, "tone": "neutral"})
            continue
        level = (risks.get(EvaluationReportService.EVALUATOR_RISK_KEYS[dim_key]) or {}).get("level")
        en_label, ar_label, tone = EVALUATOR_STATUS_BY_RISK.get(level, ("", "", "good"))
        status_label = ar_label if language == "ar" else en_label
        items.append({"percentage": value, "status_label": status_label, "tone": tone})
    return items


def _competency_rows(report, role_code, language="en"):
    """Role-scoped competency rows for the comparison table/radar chart -
    reads ONLY report.report_payload (already computed, stored, immutable
    once ACTIVE), never recalculates a score or re-decides a classification.

    Classification is Critical/Non-Critical where certificate_services'
    ROLE_COMPETENCY_CONFIG has been authored for this role (driver only,
    today); every other role shows "REQUIRED" instead of fabricating a
    Critical/Non-Critical split that was never actually decided for it.
    A dimension not required for this role is excluded (treated as N/A)
    the same way either path - via role_config's own not_applicable flag
    where it exists, or via required_dimensions_for_role as a fallback for
    roles role_config doesn't cover yet."""
    from api.evaluations.certificate_services import required_dimensions_for_role, role_competency_config

    session = getattr(report, "session", None)
    role_config = role_competency_config(
        role_code, getattr(session, "question_set_version", ""), getattr(session, "evaluation_tier", "")
    )
    required = set(required_dimensions_for_role(role_code))
    payload = report.report_payload or {}
    items = payload.get("critical_competency_status") or _evaluator_status_items(payload, language)

    rows = []
    for index, (dim_key, item) in enumerate(zip(DIMENSION_KEYS_IN_ORDER, items)):
        if item.get("not_applicable"):
            continue
        if role_config is None and dim_key not in required:
            continue
        classification = role_config.get(dim_key) if role_config is not None else "REQUIRED"
        rows.append({
            "dimension_key": dim_key,
            "label": _dimension_label(index, language),
            "classification": classification,
            "percentage": float(item.get("percentage") or 0),
            "status_label": item.get("status_label"),
            "tone": item.get("tone"),
            # Neutral tone is how the report marks Not Assessed /
            # Insufficient Evidence (N/A rows are skipped above).
            "assessed": item.get("tone") != "neutral",
        })
    return rows


def _gap_dimensions(payload):
    """The dimensions a stored report already records as competency gaps:
    a competency BELOW_THRESHOLD, a critical failure, or (evaluator-rated
    reports) a rating under 60 - the existing rule that report's own
    Improvement Plan uses. Read from the report; nothing is re-scored."""
    from api.reports.services import EvaluationReportService
    from api.reports.training_recommendations import RISK_KEY_TO_DIMENSION

    def dimension(code, name):
        return RISK_KEY_TO_DIMENSION.get(EvaluationReportService._risk_key_for_competency(code, name))

    dims = set()
    for row in payload.get("competency_breakdown") or []:
        dim = dimension(row.get("competency_code"), row.get("competency_name"))
        if not dim:
            continue
        if "BELOW_THRESHOLD" in {row.get("status"), row.get("assessment_status")}:
            dims.add(dim)
        elif row.get("source") == "EVALUATOR_ASSESSMENT" and row.get("percentage") is not None:
            if float(row["percentage"]) < 60:
                dims.add(dim)
    for failure in payload.get("critical_failures") or []:
        dim = dimension(failure.get("competency_code"), failure.get("competency_name"))
        if dim:
            dims.add(dim)
    return dims


def _gap_priorities(payload, gap_dimensions):
    """Training Priority (High / Medium / Low) for each recorded gap: the
    priority the report's own Improvement Plan card gave it, else the same
    rule that card uses (critical failure = High, otherwise the existing
    Risk Indicator level, Medium when none was recorded)."""
    from api.reports.services import EvaluationReportService
    from api.reports.training_recommendations import RISK_KEY_TO_DIMENSION, training_priority

    key_for_dim = {dim: key for key, dim in RISK_KEY_TO_DIMENSION.items()}
    from_plan = {
        item["dimension"]: item.get("priority")
        for item in payload.get("improvement_plan") or []
        if isinstance(item, dict) and item.get("dimension")
    }
    critical = {
        RISK_KEY_TO_DIMENSION.get(
            EvaluationReportService._risk_key_for_competency(f.get("competency_code"), f.get("competency_name"))
        )
        for f in payload.get("critical_failures") or []
    }
    risks = payload.get("risk_indicators") or {}
    priorities = {}
    for dim in gap_dimensions:
        level = (risks.get(key_for_dim.get(dim)) or {}).get("level")
        priorities[dim] = training_priority(critical=dim in critical, risk_level=from_plan.get(dim) or level)
    return priorities



# Why a human review is required and what the reviewer should look at,
# per human-review flag type the report records. (English, Arabic).
REVIEW_REASONS = {
    "translation_issue": (
        ("The translation of {n} answer(s) failed.",
         "تعذّرت ترجمة {n} من الإجابات."),
        ("Review those answers in the language they were given in.",
         "مراجعة هذه الإجابات باللغة التي قُدّمت بها."),
    ),
    "incomplete_response": (
        ("No usable response was captured for {n} assessment item(s).",
         "لم تُسجَّل إجابة صالحة لـ{n} من بنود التقييم."),
        ("Decide whether those items need to be assessed again.",
         "تحديد ما إذا كانت هذه البنود تحتاج إلى إعادة تقييم."),
    ),
}
REVIEW_REASON_OTHER = (
    ("The assessment recorded {n} item(s) for human review.",
     "سجّل التقييم {n} من البنود للمراجعة البشرية."),
    ("Review the flagged items in the full assessment report.",
     "مراجعة البنود المحددة في تقرير التقييم الكامل."),
)
REVIEW_REASON_HELD = (
    ("The result is held for human review before it is released.",
     "النتيجة محجوزة للمراجعة البشرية قبل اعتمادها."),
    ("A reviewer must complete the review before the result is released.",
     "يجب أن يُكمل المراجع المراجعة قبل اعتماد النتيجة."),
)
REVIEW_REASON_ENGINE = (
    ("The scoring engine marked this assessment for human review.",
     "حدّد محرك التقييم هذا التقييم للمراجعة البشرية."),
    ("Review the full assessment report before relying on this result.",
     "مراجعة تقرير التقييم الكامل قبل الاعتماد على هذه النتيجة."),
)


# AI-Led Assessment (Option B): a technical issue reported with the result -
# what happened and what it means - with no Human Review wording.
AI_TECHNICAL_REASONS = {
    "translation_issue": (
        ("The translation of {n} answer(s) failed; those answers were not scored.",
         "تعذّرت ترجمة {n} من الإجابات، ولم تُحتسب درجة هذه الإجابات."),
        ("Read the full report; consider reassessing the items concerned.",
         "اقرأ التقرير الكامل، ويمكن إعادة تقييم البنود المعنية."),
    ),
    "incomplete_response": (
        ("No usable answer was captured for {n} assessment item(s); those items were not scored.",
         "لم تُسجَّل إجابة صالحة لـ{n} من بنود التقييم، ولم تُحتسب درجة هذه البنود."),
        ("Read the full report; consider reassessing the items concerned.",
         "اقرأ التقرير الكامل، ويمكن إعادة تقييم البنود المعنية."),
    ),
}
AI_TECHNICAL_OTHER = (
    ("The assessment recorded {n} technical issue(s).",
     "سجّل التقييم {n} من المشكلات التقنية."),
    ("Read the full report for the items concerned.",
     "اقرأ التقرير الكامل للاطلاع على البنود المعنية."),
)
AI_TECHNICAL_ENGINE = (
    ("The scoring record of this assessment was marked incomplete when it was written.",
     "سُجّل محضر احتساب هذا التقييم على أنه غير مكتمل عند إعداده."),
    ("Read the full report before relying on this result.",
     "اقرأ التقرير الكامل قبل الاعتماد على هذه النتيجة."),
)
AI_ON_HOLD = (
    ("An administrator has put this result on hold.",
     "علّق أحد المسؤولين هذه النتيجة."),
    ("The result is shown once the administrator releases it.",
     "تُعرض النتيجة بعد أن يعتمدها المسؤول."),
)


def _review_reason(pair, language, n=None):
    (why, what) = pair
    pick = 1 if language == "ar" else 0
    text = why[pick]
    return {"reason": text.format(n=n) if n is not None else text, "review": what[pick]}


WORKFLOW_DISPLAY = {
    "SCHEDULED": ("Scheduled evaluation, evaluator-rated", "تقييم مجدول يقيّمه المقيّم"),
    "AI": ("AI-Led Assessment, fully automatic", "تقييم يقوده الذكاء الاصطناعي، آلي بالكامل"),
}
REVIEW_STATUS_DISPLAY = {
    "REQUIRED": ("Human review required", "المراجعة البشرية مطلوبة"),
    "TECHNICAL_ISSUE": ("Technical issue recorded", "سُجّلت مشكلة تقنية"),
    "ON_HOLD": ("On hold", "معلّقة"),
}
# The rule each workflow applies, stated once under Result Processing and
# Review (HR-01/HR-02, 15 Dec 2026; Option B, 16 Dec 2026).
REVIEW_RULES_NOTE = (
    "Rules applied: in a scheduled evaluation a human evaluator rates every competency, and that rating is "
    "the human review the workflow requires. An AI-Led Assessment is fully automatic: its result is shown as "
    "soon as it is scored and no person reviews it. A technical issue (an answer whose translation failed or "
    "an answer that was not captured) is reported with the result, and the items concerned are not scored. "
    "A competency gap, a required point not found or a critical failure is a scoring outcome reported with "
    "the result.",
    "القواعد المطبّقة: في التقييم المجدول يقيّم مقيّمٌ بشري كل كفاءة، ويُعد هذا التقييم هو المراجعة البشرية "
    "التي يتطلبها هذا المسار. أما التقييم الذي يقوده الذكاء الاصطناعي فهو آلي بالكامل: تُعرض نتيجته فور "
    "احتسابها ولا يراجعها شخص. وتُعرض أي مشكلة تقنية (تعذّر ترجمة إجابة أو عدم تسجيل إجابة) مع النتيجة، ولا "
    "تُحتسب درجة البنود المعنية. ولا تُعد الفجوة في الكفاءة أو عدم وجود نقطة مطلوبة أو الإخفاق الحرج سببًا "
    "للمراجعة، بل هي نتائج تقييم تُعرض مع النتيجة.",
)


def review_rules_note(language="en"):
    return REVIEW_RULES_NOTE[1 if language == "ar" else 0]


def _scheduled_review_summary(*, payload, evaluation, language):
    """A scheduled evaluation's review as its workflow records it: who rated
    it and when, a critical safety failure the evaluator confirmed, and any
    authorised correction of the rating."""
    ar = language == "ar"
    rating = payload.get("evaluator_rating") or {}
    name = (rating.get("rated_by_name") or "").strip()
    rated_on = (rating.get("rated_at") or "")[:10]
    who = f" ({name})" if name else ""
    when = (f" بتاريخ {rated_on}" if ar else f" on {rated_on}") if rated_on else ""
    summary = (
        f"قيّم المقيّم{who} هذا التقييم المجدول{when}، وهذا التقييم هو المراجعة البشرية التي يتطلبها هذا المسار. "
        "لا تلزم مراجعة إضافية." if ar else
        f"The evaluator{who} rated this scheduled evaluation{when}. That rating is the human review this "
        "workflow requires; no further review is needed."
    )
    details = []
    if rating.get("critical_safety_failure"):
        note = (rating.get("critical_safety_failure_note") or "").strip()
        details.append(
            f"أكد المقيّم إخفاقًا حرجًا في السلامة: {note}" if ar
            else f"The evaluator confirmed a critical safety failure: {note}"
        )
    corrections = evaluation.evaluator_rating_corrections.order_by("-created_at")
    latest = corrections.first()
    if latest is not None:
        on = latest.created_at.date().isoformat()
        details.append(
            f"صُحّح التقييم من خلال مسار التصحيح المعتمد (آخر تصحيح بتاريخ {on})." if ar
            else f"The rating was corrected through the authorised correction workflow (latest correction {on})."
        )
    return summary, details


def _human_review_status(*, payload, report, summary, evaluation, language):
    """Whether a person must review this result, whether one actually did,
    and why, under the workflow that produced it (manager decisions HR-01
    and HR-02, 15 Dec 2026):

    - Scheduled evaluation: the evaluator's rating is the human review the
      workflow requires: "Reviewed by [evaluator] on [date]." Only a result
      held for review is still Required.
    - AI-assisted assessment: the result is shown at once. Required only for
      a genuine technical or data problem (a failed translation, an answer
      not captured), a held result, or the scoring engine's own review
      status. A competency gap, a required point not found or a critical
      failure is a scoring outcome, never a trigger. Otherwise it reads
      "Automatic result – not reviewed by a person.", or "Reviewed by
      [name] on [date]." once an admin reviewer has released it."""
    from api.evaluations.human_review_services import review_record, review_record_for

    pick = 1 if language == "ar" else 0
    scheduled = (payload.get("executive_summary") or {}).get("score_source") == "EVALUATOR_ASSESSMENT"
    workflow = "SCHEDULED" if scheduled else "AI"

    def result(status, reasons, record, summary_text="", details=()):
        return {
            "required": status == "REQUIRED",
            # Something the reader should look at (a review a scheduled
            # evaluation still needs, a technical issue, a result on hold).
            "attention": status in REVIEW_STATUS_DISPLAY,
            "status": status,
            "status_display": REVIEW_STATUS_DISPLAY[status][pick] if status in REVIEW_STATUS_DISPLAY else record["display"],
            "review_record": record,
            "workflow": workflow,
            "workflow_display": WORKFLOW_DISPLAY[workflow][pick],
            "summary": summary_text,
            "details": list(details),
            "reasons": reasons,
        }

    if scheduled:
        rating = payload.get("evaluator_rating") or {}
        record = review_record_for(rating.get("rated_by_name"), rating.get("rated_at") or None, language)
        if evaluation.is_held_for_review:
            return result("REQUIRED", [{**_review_reason(REVIEW_REASON_HELD, language), "details": []}], record)
        text, details = _scheduled_review_summary(payload=payload, evaluation=evaluation, language=language)
        return result(record["code"], [], record, text, details)

    # AI-Led Assessment (Option B, 16 Dec 2026; wording per the manager's
    # review of the AI-Led sample reports, 17 Dec 2026): fully automatic. No
    # result waits for a person and no Human Review wording is shown. A
    # genuine technical problem (a failed translation, an answer not
    # captured) is reported as a technical issue with the result; an
    # individually held result is shown as on hold.
    record = review_record(evaluation, language)
    if record["code"] == "REVIEWED" and not evaluation.is_held_for_review:
        return result("REVIEWED", [], record)

    raw_flags = review_flags(payload.get("human_review_flags") or report.human_review_flags)
    reasons = []
    by_type = {}
    for flag in technical_flags(raw_flags):
        by_type.setdefault(flag.get("flag_type") or "", []).append(flag)
    for flag_type, items in by_type.items():
        reason = _review_reason(AI_TECHNICAL_REASONS.get(flag_type, AI_TECHNICAL_OTHER), language, n=len(items))
        details = []
        for item in items:
            message = (item.get("message") or "").strip()
            if message and message not in details:
                details.append(message)
        reason["details"] = details[:3]
        reasons.append(reason)
    if not reasons and (
        summary.status == summary.STATUS_REQUIRES_HUMAN_REVIEW
        # Marked with no recorded flag: the engine's own status at the time
        # it was written (no longer set since Option B).
        or (report.requires_human_review and not raw_flags)
    ):
        reasons.append({**_review_reason(AI_TECHNICAL_ENGINE, language), "details": []})
    if evaluation.is_held_for_review:
        return result("ON_HOLD", [{**_review_reason(AI_ON_HOLD, language), "details": []}] + reasons, record)
    if reasons:
        return result("TECHNICAL_ISSUE", reasons, record)
    text = (
        "نتيجة آلية بالكامل. لم يسجّل التقييم أي مشكلة تقنية أو مشكلة في البيانات. الفجوات في الكفاءات والنقاط "
        "المطلوبة غير الموجودة والإخفاقات الحرجة نتائج تقييم تُعرض مع النتيجة." if language == "ar" else
        "Fully automatic result. The assessment recorded no technical or data problem. Competency gaps, required "
        "points not found and critical failures are scoring outcomes, reported with the result."
    )
    return result(record["code"], [], record, text)


def _viewer_payload(report, language):
    """The report as the viewer reads it: its rendition in the viewer's
    language when it was written in another one (same stored results,
    re-worded), otherwise the report as written."""
    from api.reports.services import EvaluationReportService

    try:
        rendition = EvaluationReportService.rendition_for(report, language)
    except Exception:  # never let a wording problem block the comparison
        rendition = None
    return (rendition.report_payload if rendition is not None else report.report_payload) or {}


def _plan_cards(report, payload, role_code, language):
    """The report's Improvement Plan cards. A report written before the
    full plan (30 Nov 2026) stored only a one-line item per gap; for an
    AI-scored report its cards are built again here from the same stored
    results and evidence, by the same function that writes the plan -
    nothing is re-scored."""
    from api.reports.services import EvaluationReportService

    plan = [item for item in payload.get("improvement_plan") or [] if isinstance(item, dict)]
    if not plan or all(item.get("training_area") for item in plan):
        return plan
    executive = payload.get("executive_summary") or {}
    if executive.get("score_source") == "EVALUATOR_ASSESSMENT":
        return plan
    readiness = executive.get("readiness_indicator") or {"code": report.readiness_status}
    try:
        return EvaluationReportService._build_improvement_plan(
            readiness_indicator=readiness,
            competency_breakdown=payload.get("competency_breakdown") or report.competency_breakdown or [],
            risk_indicators=payload.get("risk_indicators") or {},
            critical_failures=payload.get("critical_failures") or report.critical_failures or [],
            language=language,
            role_code=role_code,
            response_evidence_summary=report.response_evidence_summary or [],
            session=report.session,
        )
    except Exception:
        return plan


def _development_items(*, report, payload, role_code, language, gaps, priorities):
    """Identified Gaps & Recommended Development for one candidate: for each
    gap the report records, what was not demonstrated (the assessment
    evidence), the approved role-specific training, its focus, the
    Training Priority and the reassessment step - taken from the report's
    Improvement Plan. Recommendations only; nothing says training was done."""
    from api.reports import training_recommendations as training

    cards = {item.get("dimension"): item for item in _plan_cards(report, payload, role_code, language) if item.get("dimension")}
    pick = 1 if language == "ar" else 0
    items = []
    for dim_key in DIMENSION_KEYS_IN_ORDER:
        if dim_key not in gaps:
            continue
        card = cards.get(dim_key) or {}
        area = card.get("training_area") or training.training_area(dim_key, role_code, language)
        if not area:
            continue
        index = DIMENSION_KEYS_IN_ORDER.index(dim_key)
        competency = _dimension_label(index, language)
        priority = card.get("priority") or priorities.get(dim_key) or "Medium"
        items.append({
            "dimension_key": dim_key,
            "competency": competency,
            "critical": bool(card.get("critical")),
            "gap": card.get("gap") or training.gap_statement(competency, language=language),
            "not_demonstrated": list(card.get("evidence") or ([card["finding"]] if card.get("finding") else [])),
            "training": area,
            "training_focus": card.get("training_focus") or training.training_focus_display(dim_key, role_code, language),
            "priority": priority,
            "priority_display": training.priority_display(priority, language),
            "next_step": card.get("reassessment") or training.reassessment_text(competency, language),
            "status_display": card.get("status_display") or training.STATUS_DISPLAY[pick],
        })
    order = {"High": 0, "Medium": 1, "Low": 2}
    items.sort(key=lambda item: order.get(item["priority"], 3))
    return items


def _competency_evidence(*, report, viewer_payload, language):
    """What each competency's result rests on, per dimension - read from the
    stored report only. AI-scored: each answer's question, its recorded
    score, and the expected points it did and did not include (the scoring
    record's matched / missing indicators). Evaluator-rated: the evaluator's
    rating and evidence note for that competency."""
    from api.reports.services import EvaluationReportService as reports
    from api.reports.training_recommendations import RISK_KEY_TO_DIMENSION

    executive = viewer_payload.get("executive_summary") or {}
    evidence = {}
    if executive.get("score_source") == "EVALUATOR_ASSESSMENT":
        notes = {
            row.get("category"): (row.get("finding") or "").strip()
            for row in viewer_payload.get("evidence_summary") or [] if isinstance(row, dict)
        }
        ratings = {
            row.get("competency_code"): row.get("percentage")
            for row in viewer_payload.get("competency_breakdown") or [] if isinstance(row, dict)
        }
        for index, dim_key in enumerate(DIMENSION_KEYS_IN_ORDER):
            evidence[dim_key] = {
                "source": "EVALUATOR",
                "rating": ratings.get(dim_key),
                "note": notes.get(_dimension_label(index, language), ""),
                "questions": [],
            }
        return evidence

    rendition_rows = None
    try:
        rendition = reports.rendition_for(report, language)
        rendition_rows = rendition.response_evidence_summary if rendition is not None else None
    except Exception:  # never let a wording problem block the comparison
        rendition_rows = None
    rows = rendition_rows or report.response_evidence_summary or []
    # Question wording is stored in the language the assessment was taken
    # in; it is shown only to a viewer reading that language.
    show_text = reports.report_language_of(report) == language
    for row in sorted(rows, key=lambda item: item.get("question_order") or 0):
        dim = RISK_KEY_TO_DIMENSION.get(
            reports._risk_key_for_competency(row.get("competency_code"), row.get("competency_name"))
        )
        if not dim:
            continue
        percentage = row.get("percentage")
        evidence.setdefault(dim, {"source": "AI", "rating": None, "note": "", "questions": []})["questions"].append({
            "number": row.get("question_order"),
            "text": (row.get("question_text") or "").strip().rstrip(".") if show_text else "",
            "percentage": round(float(percentage)) if percentage is not None else None,
            "matched": list(row.get("matched_indicators") or row.get("observed_indicators") or []),
            "missing": list(row.get("missing_indicators") or []),
            "critical_failure": bool(row.get("critical_failure")),
        })
    return evidence


def _quoted(phrases, language, limit=6):
    from api.reports.services import EvaluationReportService

    return EvaluationReportService._quoted_points(phrases, language, limit=limit)


def _question_heading(question, language):
    ar = language == "ar"
    number = question.get("number")
    head = f"السؤال {number}" if ar else f"Question {number}"
    if question.get("text"):
        head = f"{head} – {question['text']}"
    if question.get("percentage") is not None:
        head = f"{head} (النتيجة {question['percentage']}%)" if ar else f"{head} (scored {question['percentage']}%)"
    return head


def _evidence_lines(side, language, *, demonstrated):
    """One line per answer (AI-scored) or the evaluator's rating and note.
    `demonstrated` False lists only what the answers left out (the original
    assessment); True lists what each answer included, and anything it still
    left out (the reassessment)."""
    ar = language == "ar"
    if not side:
        return []
    if side["source"] == "EVALUATOR":
        rating = side.get("rating")
        line = (
            (f"تقييم المقيّم {rating}/100." if ar else f"Evaluator rating {rating}/100.")
            if rating is not None else ("لم يُقيَّم." if ar else "Not rated.")
        )
        if side.get("note"):
            line = f"{line} {'ملاحظة المقيّم' if ar else 'Evaluator note'}: {side['note']}"
        return [line]
    lines = []
    for question in side["questions"]:
        head = _question_heading(question, language)
        missing = _quoted(question["missing"], language) if question["missing"] else ""
        if not demonstrated:
            if question["critical_failure"]:
                lines.append(
                    f"{head}: لم يُستوفَ متطلب أساسي في هذه الإجابة." if ar
                    else f"{head}: a critical requirement was not met in this answer."
                )
            elif question["missing"]:
                lines.append(
                    f"{head}: لم تتضمن الإجابة {missing or 'بعض النقاط المتوقعة'}." if ar
                    else f"{head}: the answer did not include {missing}."
                )
            continue
        matched = _quoted(question["matched"], language) if question["matched"] else ""
        if demonstrated == "points":
            # Every answer was complete (said once in the summary): the points only.
            lines.append(f"{head}: {matched}." if matched else f"{head}.")
            continue
        if question["matched"] and not question["missing"] and not question["critical_failure"]:
            if ar:
                lines.append(f"{head}: تضمّنت الإجابة جميع النقاط المتوقعة" + (f": {matched}." if matched else "."))
            else:
                lines.append(f"{head}: the answer included every expected point: {matched}.")
        elif question["matched"]:
            text = (
                f"{head}: تضمّنت الإجابة {matched or 'بعض النقاط المتوقعة'}" if ar
                else f"{head}: the answer included {matched}"
            )
            if question["missing"]:
                text += (f"، ولم تتضمن {missing or 'نقاطًا أخرى'}" if ar else f", but not {missing}")
            lines.append(text + ".")
        elif question["missing"]:
            lines.append(
                f"{head}: لم تتضمن الإجابة {missing or 'بعض النقاط المتوقعة'}." if ar
                else f"{head}: the answer did not include {missing}."
            )
    return lines


CANDIDATE_LETTERS = (("A", "أ"), ("B", "ب"), ("C", "ج"), ("D", "د"))


def candidate_label(index, language="en"):
    """The fixed label each compared candidate carries throughout the
    summary, table, findings, gaps and chart."""
    letter = CANDIDATE_LETTERS[index][1 if language == "ar" else 0]
    return f"المرشح {letter}" if language == "ar" else f"Candidate {letter}"


def _ensure_active_report(evaluation, actor):
    """Reads the existing ACTIVE EvaluationReport if one exists; otherwise
    generates one via the exact same on-demand path the Score Management
    page already uses (EvaluationReportService.generate_for_evaluation).
    That call FORMATS already-computed CompetencyEvaluationResult/
    ResponseEvaluationResult rows into report shape - it does not
    recompute any score, threshold, or readiness decision - so calling it
    here is reading authoritative data, not creating new analysis. Never
    regenerates an already-active report (that would mark it superseded
    for no reason every time the comparison page loads)."""
    from api.reports.models import EvaluationReport
    from api.reports.services import EvaluationReportError, EvaluationReportService

    existing = (
        EvaluationReport.objects
        .filter(evaluation=evaluation, report_status=EvaluationReport.STATUS_ACTIVE)
        .order_by("-generated_at")
        .first()
    )
    if existing is not None:
        return existing
    try:
        return EvaluationReportService.generate_for_evaluation(evaluation=evaluation, actor=actor)
    except EvaluationReportError:
        return None


def _failure_topic(failure, language):
    """A critical failure's question topic as recorded (question-bank
    content); without one, its competency named in the viewer's language."""
    from api.reports.services import EvaluationReportService

    if failure.get("topic"):
        return failure["topic"]
    code = failure.get("competency_code")
    if code:
        return EvaluationReportService._friendly_competency_name(code, failure.get("competency_name"), language=language)
    return ""


class ComparisonError(ValueError):
    """The selection can't be compared as asked (e.g. it mixes Screening
    and Full Assessment results). The message is shown to the user."""


TIER_LABELS = {
    "FULL": ("Full Assessment", "تقييم كامل"),
    "SCREENING": ("Screening", "فحص أولي"),
}


def _tier_display(tier, language):
    return TIER_LABELS.get(tier, (tier, tier))[1 if language == "ar" else 0]


def _summary_tier(summary):
    return summary.rule_set.evaluation_tier if summary.rule_set_id else ""


def _assessment_date(summary):
    session = summary.session
    moment = (session.ended_at if session is not None else None) or summary.created_at
    return moment.date().isoformat()


def _current_readiness(evaluation):
    correction = getattr(evaluation, "readiness_correction", None)
    if correction is not None:
        return correction.corrected_readiness_status
    return evaluation.readiness_status


def get_comparable_assessments(*, owner_type, owner, role_code, evaluation_tier=None, date_from=None, date_to=None):
    """Step 2 of Candidate Comparison, assessment by assessment: every
    scored assessment under this exact role and that role's CURRENT rule
    set (see _current_rule_set_ids), so a candidate assessed more than once
    can be compared on a specific attempt. Optional filters: assessment
    type (FULL / SCREENING) and an inclusive assessment-date range
    (date objects). Newest first.

    The overall score is withheld while the evaluation is held for human
    review (release safeguard), exactly as on the other dashboards."""
    from django.db.models.functions import Coalesce, TruncDate

    current_rule_set_ids = _current_rule_set_ids(owner_type, owner, role_code)
    summaries = (
        _scored_summaries_for_owner(owner_type, owner)
        .filter(session__role_code=role_code, rule_set_id__in=current_rule_set_ids)
        .select_related("rule_set", "evaluation__readiness_correction")
        .annotate(assessed_on=TruncDate(Coalesce("session__ended_at", "created_at")))
    )
    if evaluation_tier:
        summaries = summaries.filter(rule_set__evaluation_tier=evaluation_tier)
    if date_from:
        summaries = summaries.filter(assessed_on__gte=date_from)
    if date_to:
        summaries = summaries.filter(assessed_on__lte=date_to)

    rows = []
    for summary in summaries.order_by("-assessed_on", "-created_at"):
        evaluation = summary.evaluation
        if evaluation is None:
            continue
        held = evaluation.is_held_for_review
        needs_review = held or summary.status == summary.STATUS_REQUIRES_HUMAN_REVIEW
        rows.append({
            "evaluation_id": str(evaluation.public_id),
            "candidate_id": str(summary.candidate.public_id),
            "candidate_name": summary.candidate.get_full_name(),
            "assessment_date": _assessment_date(summary),
            "evaluation_tier": _summary_tier(summary),
            "review_status": "HUMAN_REVIEW" if needs_review else "COMPLETE",
            "readiness_status": _current_readiness(evaluation),
            "overall_score": (
                float(summary.overall_percentage)
                if summary.overall_percentage is not None and not held else None
            ),
        })
    return rows


def _select_summaries_by_evaluation(owner_type, owner, role_code, evaluation_ids):
    """The exact assessments the user picked, re-checked against the same
    rules get_comparable_assessments applies - never trusting the ids."""
    current_rule_set_ids = _current_rule_set_ids(owner_type, owner, role_code)
    summaries = (
        _scored_summaries_for_owner(owner_type, owner)
        .filter(
            session__role_code=role_code,
            rule_set_id__in=current_rule_set_ids,
            evaluation__public_id__in=evaluation_ids,
        )
        .select_related("rule_set")
    )
    by_id = {str(s.evaluation.public_id): s for s in summaries if s.evaluation is not None}
    selected = [by_id[e] for e in evaluation_ids if e in by_id]
    candidate_ids = [s.candidate_id for s in selected]
    if len(selected) == 2 and len(set(candidate_ids)) == 1:
        # Before & After: two assessments of the same candidate, original
        # first - ordered by the actual assessment records' dates.
        return sorted(selected, key=lambda s: (_assessment_date(s), s.created_at))
    if len(set(candidate_ids)) != len(candidate_ids):
        raise ComparisonError("Select one assessment per candidate.")
    return selected


def _select_summaries_by_candidate(owner_type, owner, role_code, candidate_ids):
    """Candidate-level selection (older callers, e.g. the dashboard
    widget): each candidate's latest assessment of ONE shared type - Full
    Assessment if every candidate has one, otherwise Screening if every
    candidate has one. Never mixes the two."""
    from api.core.constants import InterviewEvaluationTier

    current_rule_set_ids = _current_rule_set_ids(owner_type, owner, role_code)
    candidates = _candidate_queryset_for_owner(owner_type, owner).filter(public_id__in=candidate_ids)
    by_id = {str(c.public_id): c for c in candidates}
    per_candidate = []
    for candidate_id in candidate_ids:
        candidate = by_id.get(candidate_id)
        if candidate is None:
            continue
        summaries = (
            _scored_summaries_for_owner(owner_type, owner)
            .filter(candidate=candidate, session__role_code=role_code, rule_set_id__in=current_rule_set_ids)
            .select_related("rule_set")
        )
        if summaries.exists():
            per_candidate.append(summaries)
    if len(per_candidate) < 2:
        return [_latest_current_summary(s) for s in per_candidate]

    for tier in (InterviewEvaluationTier.FULL, InterviewEvaluationTier.SCREENING):
        if all(s.filter(rule_set__evaluation_tier=tier).exists() for s in per_candidate):
            return [s.filter(rule_set__evaluation_tier=tier).order_by("-created_at").first() for s in per_candidate]
    raise ComparisonError(
        "These candidates have no assessment type in common. "
        "Screening and Full Assessment results can't be compared."
    )


def _high_risk_topics(payload, failed_topics, language):
    """Competency labels at High risk without a recorded critical failure,
    in the viewer's language (the stored payload carries English labels)."""
    from api.reports.services import EvaluationReportService as reports

    to_ar = dict(zip(reports.CANONICAL_COMPETENCY_DIMENSIONS, reports.CANONICAL_COMPETENCY_DIMENSIONS_AR))
    topics = []
    for item in payload.get("critical_competency_status") or []:
        if item.get("tone") != "danger":
            continue
        label = item.get("label") or ""
        if language == "ar":
            label = to_ar.get(label, label)
        if label and label not in failed_topics and label not in topics:
            topics.append(label)
    return topics


def build_full_comparison(*, owner_type, owner, role_code, language, actor, candidate_ids=None, evaluation_ids=None):
    """Steps 3+4 of Candidate Comparison: Candidate Summary + role-scoped
    Competency Comparison, for 2-4 already-eligible assessments - built
    entirely from each assessment's existing (or on-demand-formatted, never
    recalculated) authoritative EvaluationReport. See this module's other
    docstrings for the "never recalculate" guardrail this serves.

    Pass `evaluation_ids` (the specific assessments the user picked) or
    `candidate_ids` (each candidate's latest assessment of a shared type).
    Either way the selection is re-checked against the role's current
    ScoringRuleSet here - this is the actual comparison output, so it's
    the last line of defense against ever placing two results scored under
    incompatible rule versions, or a Screening next to a Full Assessment,
    in one table. Raises ComparisonError for a selection that mixes
    assessment types or repeats a candidate."""
    if evaluation_ids:
        summaries = _select_summaries_by_evaluation(owner_type, owner, role_code, evaluation_ids)
    else:
        summaries = _select_summaries_by_candidate(owner_type, owner, role_code, candidate_ids or [])
    if len({_summary_tier(s) for s in summaries}) > 1:
        raise ComparisonError("Screening and Full Assessment results can't be compared. Select one assessment type.")

    entries = []
    for summary in summaries:
        candidate = summary.candidate
        evaluation = summary.evaluation
        report = _ensure_active_report(evaluation, actor)
        if report is None:
            continue

        payload = report.report_payload or {}
        gaps = _gap_dimensions(payload)
        assessment_context = payload.get("assessment_context") or {}
        executive = payload.get("executive_summary") or {}
        assessed = assessment_context.get("competencies_assessed_count") or 0
        required = assessment_context.get("competencies_required_count") or 0
        coverage_pct = round((assessed / required) * 100) if required else 0

        # Withheld while awaiting human review (release safeguard).
        held = evaluation.is_held_for_review
        score = executive.get("overall_score") if executive.get("overall_score_available", True) else None
        critical_failures = payload.get("critical_failures") or []
        failed_topics = []
        for failure in critical_failures:
            topic = _failure_topic(failure, language)
            if topic and topic not in failed_topics:
                failed_topics.append(topic)
        tier = _summary_tier(summary)
        viewer_payload = _viewer_payload(report, language)
        human_review = _human_review_status(
            payload=viewer_payload, report=report, summary=summary, evaluation=evaluation, language=language,
        )
        priorities = _gap_priorities(payload, gaps)
        competency_rows = _competency_rows(report, role_code, language)
        # A gap is reported only for a competency the table shows for this
        # role (never one the role profile marks Not Applicable).
        table_gaps = gaps & {row["dimension_key"] for row in competency_rows}

        entries.append({
            "candidate_id": str(candidate.public_id),
            "candidate_name": candidate.get_full_name(),
            "candidate_reference": assessment_context.get("candidate_reference") or "",
            "report_number": report.report_number,
            "evaluation_id": str(evaluation.public_id),
            "evaluation_tier": tier,
            "evaluation_tier_display": _tier_display(tier, language),
            "assessment_version": summary.rule_set.version if summary.rule_set_id else "",
            "role_profile_version": (
                payload.get("role_profile_version") or assessment_context.get("role_profile_version") or ""
            ),
            "assessment_date": _assessment_date(summary),
            "overall_score": float(score) if score is not None and not held else None,
            "score_withheld": held,
            "readiness_status": report.readiness_status,
            "readiness_display": _readiness_display(report.readiness_status, language),
            "assessment_coverage": coverage_pct,
            # Only a genuine trigger, with its reasons - never a gap alone.
            "requires_human_review": human_review["required"],
            # Anything to look at: a review a scheduled evaluation still
            # needs, an AI-Led technical issue or a result on hold.
            "result_attention": human_review["attention"],
            "human_review": human_review,
            "development": _development_items(
                report=report, payload=viewer_payload, role_code=role_code, language=language,
                gaps=table_gaps, priorities=priorities,
            ),
            "critical_indicators": {
                "failed_count": len(critical_failures),
                "failed_topics": failed_topics,
                # Competencies at High risk without a recorded critical
                # failure (e.g. an evaluator's Safety rating below 40), so
                # the card never reads "All met" beside a High-risk result.
                "high_risk_topics": _high_risk_topics(payload, failed_topics, language),
                "override_triggered": bool(executive.get("override_triggered")),
            },
            # How the result was produced: an evaluator's ratings or the AI
            # assessment's scoring (Before & After says when they differ).
            "evaluator_rated": executive.get("score_source") == "EVALUATOR_ASSESSMENT",
            # Per-competency assessment evidence (Before & After's
            # Improvement Evidence); not sent to the screen.
            "_evidence": _competency_evidence(report=report, viewer_payload=viewer_payload, language=language),
            "competencies": [{**row, "gap": row["dimension_key"] in gaps} for row in competency_rows],
            "gap_dimensions": sorted(gaps),
            "gap_priorities": priorities,
        })
    before_after = is_before_after(entries)
    for index, entry in enumerate(entries):
        if before_after:
            entry["label"] = (
                ("التقييم الأصلي", "إعادة التقييم") if language == "ar" else ("Original assessment", "Reassessment")
            )[index]
        else:
            entry["label"] = candidate_label(index, language)
    return entries


def comparison_header(entries, *, generated_at):
    """Report header facts shared by the screen and the PDF: the role
    profile and assessment versions the compared results were scored
    under (one value when they agree) and the generation time."""
    def distinct(key):
        values = []
        for entry in entries:
            value = entry.get(key) or ""
            if value and value not in values:
                values.append(value)
        return ", ".join(values)

    return {
        "role_profile_version": distinct("role_profile_version"),
        "assessment_version": distinct("assessment_version"),
        "evaluation_tier_display": distinct("evaluation_tier_display"),
        "generated_at": generated_at.strftime("%Y-%m-%d %H:%M UTC"),
    }


def competency_comparison_rows(entries, language="en"):
    """The side-by-side competency table, shared by the screen and the PDF:
    one row per competency in the report's dimension order (the radar
    chart's order too), each candidate's recorded result and whether it is
    a confirmed gap, and the difference between the results as displayed
    (whole percentages). Two candidates: the stronger one's label and the
    points between them; three or four: the range between the highest and
    lowest result. Restates recorded results only."""
    ar = language == "ar"
    by_key = {}
    for entry in entries:
        for row in entry["competencies"]:
            by_key.setdefault(row["dimension_key"], row)
    rows = []
    for key in DIMENSION_KEYS_IN_ORDER:
        base = by_key.get(key)
        if base is None:
            continue
        cells = []
        for entry in entries:
            row = next((r for r in entry["competencies"] if r["dimension_key"] == key), None)
            assessed = row is not None and row.get("assessed", True)
            cells.append({
                "value": round(row["percentage"]) if assessed else None,
                "gap": bool(row and row.get("gap")),
            })
        values = [(i, c["value"]) for i, c in enumerate(cells) if c["value"] is not None]
        difference = None
        difference_display = "—"
        stronger = ""
        if len(values) >= 2:
            high = max(v for _, v in values)
            low = min(v for _, v in values)
            difference = high - low
            if difference == 0:
                difference_display = "لا يوجد فرق" if ar else "No difference"
            elif len(entries) == 2:
                stronger = entries[values[0][0] if values[0][1] == high else values[1][0]]["label"]
                difference_display = f"{stronger} +{difference} نقطة" if ar else f"{stronger} +{difference} pts"
            else:
                difference_display = f"الفارق {difference} نقطة" if ar else f"Range {difference} pts"
        rows.append({
            "dimension_key": key,
            "label": base["label"],
            "classification": base["classification"],
            "cells": cells,
            "difference": difference,
            "difference_display": difference_display,
            # Parts of the display, for right-to-left layouts.
            "stronger_label": stronger,
        })
    return rows


def is_before_after(entries):
    """Two assessments of the same candidate (see _select_summaries_by_evaluation)."""
    return len(entries) == 2 and entries[0]["candidate_id"] == entries[1]["candidate_id"]


# The Arabic title names the two assessments, not training: a comparison
# reports measured change only and never attributes it to training.
BEFORE_AFTER_TITLE = ("Before & After Assessment Comparison", "مقارنة التقييم الأصلي وإعادة التقييم")
BEFORE_AFTER_NOTE = (
    "Improvement is reported only when supported by actual reassessment results. A training recommendation "
    "alone does not indicate that improvement has occurred.",
    "لا يتم الإبلاغ عن التحسّن إلا إذا أكدته نتائج إعادة تقييم فعلية. ولا تعني التوصية بالتدريب بحد ذاتها حدوث أي تحسّن.",
)
BEFORE_AFTER_METHOD_NOTE = (
    "The two assessments used different methods: one was rated by an evaluator and the other was scored by "
    "the AI assessment. Each change is the difference between the two recorded results.",
    "استخدم التقييمان طريقتين مختلفتين: أحدهما قيّمه مقيّم والآخر قيّمه تقييم الذكاء الاصطناعي. "
    "ويمثل كل تغيّر الفرق بين النتيجتين المسجلتين.",
)
CHANGE_DISPLAY = {
    "IMPROVED": ("Improved", "تحسّن"),
    "DECLINED": ("Declined", "تراجع"),
    "NO_CHANGE": ("No change", "دون تغيير"),
    "NOT_COMPARABLE": ("Not comparable", "غير قابل للمقارنة"),
}
# Existing readiness outcomes in their existing order - used only to say
# whether the recorded outcome moved up or down, never to decide one.
READINESS_ORDER = {"NOT_READY": 0, "PARTIALLY_READY": 1, "READY": 2}


def _change_direction(before, after):
    if before is None or after is None:
        return "NOT_COMPARABLE"
    if after > before:
        return "IMPROVED"
    if after < before:
        return "DECLINED"
    return "NO_CHANGE"


GAP_TRAINING_NOTE = (
    "Training is recommended for each gap the original assessment recorded. The reassessment result is shown "
    "beside it; this comparison does not record whether the training was completed.",
    "يُوصى بتدريب لكل فجوة سجّلها التقييم الأصلي، وتظهر بجانبها نتيجة إعادة التقييم. ولا تسجّل هذه المقارنة "
    "ما إذا كان التدريب قد أُنجز.",
)
SAME_QUESTIONS_NOTE = (
    "Each assessment draws its own questions for this competency, so the questions answered may differ. "
    "Each line is the scoring record of that answer.",
    "يختار كل تقييم أسئلته الخاصة لهذه الكفاءة، لذا قد تختلف الأسئلة. وكل سطر هو سجل تقييم تلك الإجابة.",
)


def _signed(value):
    return f"{'+' if value > 0 else ''}{round(value)}"



def _gap_outcome(row, outcome, language):
    ar = language == "ar"
    before, after = row.get("before"), row.get("after")
    if outcome == "NOT_REASSESSED":
        return "لم تُقيَّم في إعادة التقييم." if ar else "Not assessed in the reassessment."
    # Arabic reads right to left, so its arrow points left (as the table's
    # readiness line does).
    arrow = "←" if ar else "→"
    moved = f"{round(before)}% {arrow} {round(after)}%" if before is not None else f"{round(after)}%"
    if before is not None and row.get("change") is not None:
        moved += f" ({_signed(row['change'])} نقطة)" if ar else f" ({_signed(row['change'])} pts)"
    return {
        "CLOSED": ("لم تُسجَّل فجوة في إعادة التقييم: " if ar else "No gap recorded in the reassessment: "),
        "REMAINS": ("ما زالت الفجوة مسجّلة في إعادة التقييم: " if ar else "Gap still recorded in the reassessment: "),
        "NEW": ("فجوة جديدة سجّلتها إعادة التقييم: " if ar else "New gap recorded in the reassessment: "),
    }[outcome] + moved + "."


def _improvement_evidence(row, original, reassessment, language):
    """What improved in one competency, from the two assessments' own
    records: the original answers' missing points (or the evaluator's
    note), and what the reassessment's answers included. Shown only where
    the recorded result actually went up."""
    if row["direction"] != "IMPROVED":
        return None
    ar = language == "ar"
    key = row["dimension_key"]
    before_side = (original.get("_evidence") or {}).get(key)
    after_side = (reassessment.get("_evidence") or {}).get(key)
    questions = (after_side or {}).get("questions") or []
    all_complete = bool(questions) and all(
        q["matched"] and not q["missing"] and not q["critical_failure"] for q in questions
    )
    after_lines = _evidence_lines(after_side, language, demonstrated="points" if all_complete else True)
    if not after_lines:
        return None
    both_ai = bool(before_side and after_side) and before_side["source"] == after_side["source"] == "AI"
    summary = (
        f"تحسّنت {row['label']} من {round(row['before'])}% إلى {round(row['after'])}% "
        f"({_signed(row['change'])} نقطة)." if ar else
        f"{row['label']} improved from {round(row['before'])}% to {round(row['after'])}% "
        f"({_signed(row['change'])} pts)."
    )
    if all_complete:
        n = len(questions)
        summary += (
            f" في إعادة التقييم تضمّنت جميع الإجابات ({n}) لهذه الكفاءة كل النقاط المتوقعة، وهي:" if ar else
            f" In the reassessment, {'the answer' if n == 1 else f'all {n} answers'} for this competency "
            f"included every expected point:"
        )
    return {
        "summary": summary,
        "before_label": (
            f"التقييم الأصلي ({original['assessment_date']})" if ar
            else f"Original assessment ({original['assessment_date']})"
        ),
        "before": _evidence_lines(before_side, language, demonstrated=False),
        "after_label": (
            f"إعادة التقييم ({reassessment['assessment_date']})" if ar
            else f"Reassessment ({reassessment['assessment_date']})"
        ),
        "after": after_lines,
        "note": SAME_QUESTIONS_NOTE[1 if ar else 0] if both_ai else "",
    }


def _before_after_gap_training(original, reassessment, competencies, language):
    """Before & After's gap cards: every gap the original assessment
    recorded, with the recommended training programme, focus and Training
    Priority its report gave it, what the reassessment recorded for that
    competency, and the improvement evidence; then any gap only the
    reassessment recorded, with its own training. Nothing is re-scored."""
    rows = {row["dimension_key"]: row for row in competencies}

    def card(item, outcome, source, row):
        return {
            "dimension_key": item["dimension_key"],
            "competency": item["competency"],
            "critical": item["critical"],
            "gap": item["gap"],
            "not_demonstrated": item["not_demonstrated"],
            "training": item["training"],
            "training_focus": item["training_focus"],
            "priority": item["priority"],
            "priority_display": item["priority_display"],
            "source": source,
            "outcome": outcome,
            "outcome_display": _gap_outcome(row, outcome, language),
            "improvement": _improvement_evidence(row, original, reassessment, language) if row else None,
        }

    cards = []
    original_dims = set()
    for item in original.get("development") or []:
        row = rows.get(item["dimension_key"])
        if row is None:
            continue
        original_dims.add(item["dimension_key"])
        if row["after"] is None:
            outcome = "NOT_REASSESSED"
        elif row["gap_after"]:
            outcome = "REMAINS"
        else:
            outcome = "CLOSED"
        cards.append(card(item, outcome, "ORIGINAL", row))
    for item in reassessment.get("development") or []:
        row = rows.get(item["dimension_key"])
        if row is None or item["dimension_key"] in original_dims:
            continue
        new_card = card(item, "NEW", "REASSESSMENT", row)
        new_card["improvement"] = None
        cards.append(new_card)
    return cards


def build_before_after(entries, language="en"):
    """Before & After Assessment Comparison (Improvement Plan spec, section
    11): the same candidate's original assessment and reassessment, both
    under the role's current assessment version and of the same type,
    compared purely on their recorded results - dates, competency results
    before and after with the actual change, the gaps the reassessment
    still records, and the recorded readiness outcomes. It never assumes
    that training took place between the two."""
    if not is_before_after(entries):
        return None
    ar = language == "ar"
    pick = (lambda pair: pair[1]) if ar else (lambda pair: pair[0])
    original, reassessment = entries

    def side(entry):
        return {
            "evaluation_id": entry["evaluation_id"],
            "assessment_date": entry["assessment_date"],
            "readiness_status": entry["readiness_status"],
            "readiness_display": entry["readiness_display"],
            "overall_score": entry["overall_score"],
            "score_withheld": entry["score_withheld"],
        }

    before_rows = {row["dimension_key"]: row for row in original["competencies"]}
    after_rows = {row["dimension_key"]: row for row in reassessment["competencies"]}
    gaps_before = set(original.get("gap_dimensions") or [])
    gaps_after = set(reassessment.get("gap_dimensions") or [])
    priorities_after = reassessment.get("gap_priorities") or {}
    from api.reports.training_recommendations import priority_display, training_priority

    competencies = []
    for key in DIMENSION_KEYS_IN_ORDER:
        before_row, after_row = before_rows.get(key), after_rows.get(key)
        if before_row is None and after_row is None:
            continue
        row = after_row or before_row
        before = round(before_row["percentage"], 1) if before_row and before_row["assessed"] else None
        after = round(after_row["percentage"], 1) if after_row and after_row["assessed"] else None
        direction = _change_direction(before, after)
        gap_after = key in gaps_after and after is not None
        priority = (
            training_priority(critical=False, risk_level=priorities_after.get(key)) if gap_after else None
        )
        competencies.append({
            "dimension_key": key,
            "label": row["label"],
            "classification": row["classification"],
            "before": before,
            "after": after,
            "change": round(after - before, 1) if direction != "NOT_COMPARABLE" else None,
            "direction": direction,
            "direction_display": pick(CHANGE_DISPLAY[direction]),
            "gap_before": key in gaps_before,
            "gap_after": gap_after,
            # Training Priority of the gap the reassessment still records.
            "gap_priority": priority,
            "gap_priority_display": priority_display(priority, language) if priority else "",
        })

    before_rank = READINESS_ORDER.get(original["readiness_status"])
    after_rank = READINESS_ORDER.get(reassessment["readiness_status"])
    readiness_direction = _change_direction(before_rank, after_rank)
    from datetime import date

    days = (date.fromisoformat(reassessment["assessment_date"]) - date.fromisoformat(original["assessment_date"])).days
    gap_training = _before_after_gap_training(original, reassessment, competencies, language)
    return {
        # Each competency gap of the original assessment with its recommended
        # training and priority, what the reassessment recorded, and - where
        # the result improved - the answers that show what improved.
        "gap_training": gap_training,
        "gap_training_note": pick(GAP_TRAINING_NOTE),
        "title": pick(BEFORE_AFTER_TITLE),
        "note": pick(BEFORE_AFTER_NOTE),
        "method_note": (
            pick(BEFORE_AFTER_METHOD_NOTE)
            if bool(original.get("evaluator_rated")) != bool(reassessment.get("evaluator_rated")) else ""
        ),
        "candidate_id": original["candidate_id"],
        "candidate_name": original["candidate_name"],
        "evaluation_tier_display": original["evaluation_tier_display"],
        "original": side(original),
        "reassessment": side(reassessment),
        "days_between": days,
        "competencies": competencies,
        "remaining_gaps": [row["label"] for row in competencies if row["gap_after"]],
        "remaining_gap_details": [
            {"label": row["label"], "priority": row["gap_priority"], "priority_display": row["gap_priority_display"]}
            for row in competencies if row["gap_after"]
        ],
        "readiness_change": {
            "before_display": original["readiness_display"],
            "after_display": reassessment["readiness_display"],
            "direction": readiness_direction,
            "direction_display": pick(CHANGE_DISPLAY[readiness_direction]),
        },
    }


def comparison_limitations(entries, language="en"):
    """Plain statements of what the comparison does and doesn't show -
    displayed on screen and printed in the PDF."""
    ar = language == "ar"
    tier = entries[0]["evaluation_tier_display"] if entries else ""
    if is_before_after(entries):
        items = [
            (f"يُقارَن تقييمان من نوع «{tier}» للمرشح نفسه، وكلاهما وفق نسخة التقييم الحالية لهذه الوظيفة." if ar else
             f"Two {tier} assessments of the same candidate are compared, both scored under this role's current "
             "assessment version."),
            ("لا يعني وجود إعادة تقييم بحد ذاته أنه تم إتمام أي تدريب، ولا تُنسب أي تغييرات إلى التدريب." if ar else
             "A reassessment does not by itself mean that any training was completed, and no change is "
             "attributed to training."),
            ("تعرض هذه المقارنة نتائج التقييم المسجلة كما هي، ولا تُصدر قرار جاهزية جديدًا." if ar else
             "This comparison restates recorded assessment results. It does not make a new readiness decision."),
        ]
        if any(e["requires_human_review"] for e in entries):
            items.append("بعض النتائج تتطلب مراجعة بشرية؛ راجع التقرير الكامل قبل اتخاذ أي قرار." if ar else
                         "Some results require human review. Read the full report before making any decision.")
        if any(e.get("result_attention") and not e["requires_human_review"] for e in entries):
            items.append("سُجّلت مشكلة تقنية أو تعليق لبعض النتائج؛ راجع التقرير الكامل قبل اتخاذ أي قرار." if ar else
                         "A technical issue or hold is recorded for some results. Read the full report before making "
                         "any decision.")
        items.append("الكفاءات غير المقيّمة في أحد التقييمين تظهر بالرمز «—» ولا تُحسب لها نسبة تغيير." if ar else
                     "Competencies not assessed in either assessment are shown as — and have no change figure.")
        return items
    items = [
        (f"تُقارَن نتائج «{tier}» المسجلة وفق نسخة التقييم الحالية لهذه الوظيفة فقط." if ar else
         f"Only {tier} results scored under this role's current assessment version are compared."),
        ("تعرض هذه المقارنة نتائج التقييم المسجلة كما هي، ولا تُصدر قرار جاهزية جديدًا ولا تُرتّب المرشحين." if ar else
         "This comparison restates recorded assessment results. It does not make a new readiness decision or rank candidates."),
    ]
    if any(e["score_withheld"] for e in entries):
        items.append("تُحجب الدرجة الإجمالية للنتائج المعلّقة حتى يتم اعتمادها." if ar else
                     "Overall scores of results on hold are withheld until they are released.")
    if any(e["requires_human_review"] for e in entries):
        items.append("بعض النتائج تتطلب مراجعة بشرية للأسباب المذكورة في قسم معالجة النتائج والمراجعة." if ar else
                     "Some results require human review, for the reasons given under Result Processing and Review.")
    if any(e.get("result_attention") and not e["requires_human_review"] for e in entries):
        items.append("سُجّلت مشكلة تقنية أو تعليق لبعض النتائج، كما هو موضح في قسم معالجة النتائج والمراجعة." if ar else
                     "A technical issue or hold is recorded for some results, as stated under Result Processing "
                     "and Review.")
    items.append("الكفاءات غير المقيّمة لمرشح ما تظهر بالرمز «—»." if ar else
                 "Competencies not assessed for a candidate are shown as —.")
    items.append("صاحب العمل هو صاحب القرار النهائي. ويجب مراجعة تقارير التقييم الفردية الكاملة قبل اتخاذ أي قرار توظيف." if ar else
                 "The employer remains the final decision-maker. Review the full individual assessment reports "
                 "before making an employment decision.")
    return items


def compute_key_differences(entries, language="en", max_items=3):
    """Factual, descriptive differences only - the highest/lowest scorer
    per competency and the point spread between them. Never ranks
    candidates overall, never picks a "winner" - purely restates the same
    numbers already in the comparison table, prioritizing Critical/
    Required competencies and the largest spreads, per spec item 5."""
    if len(entries) < 2 or is_before_after(entries):
        # Before & After has its own per-competency change rows instead.
        return []

    ar = language == "ar"
    scored = []
    for row in competency_comparison_rows(entries, language):
        values = [(entries[i]["label"], cell["value"]) for i, cell in enumerate(row["cells"]) if cell["value"] is not None]
        if len(values) < 2 or not row["difference"]:
            continue
        high = max(v for _, v in values)
        low = min(v for _, v in values)
        # Every candidate sharing the highest (or lowest) result is named,
        # so no single candidate is called strongest on a tie.
        best = [name for name, v in values if v == high]
        worst = [name for name, v in values if v == low]
        is_priority = row["classification"] in ("CRITICAL", "REQUIRED")
        scored.append((is_priority, row["difference"], row["label"], best, high, worst, low))

    # Critical/Required competencies first, then by widest difference.
    scored.sort(key=lambda item: (not item[0], -item[1]))

    join = (lambda names: " و".join(names)) if ar else (lambda names: " and ".join(names))
    differences = []
    for _, _, label, best, high, worst, low in scored[:max_items]:
        if len(entries) == 2:
            text = (
                f"أظهر {best[0]} مستوى أعلى في {label} ({high}%) مقارنةً ب{worst[0]} ({low}%)."
                if ar else
                f"{best[0]} demonstrated stronger {label} ({high}%) than {worst[0]} ({low}%)."
            )
        else:
            text = (
                f"في {label}، سجّل {join(best)} أعلى نتيجة ({high}%) وسجّل {join(worst)} أدنى نتيجة ({low}%) بين المرشحين المختارين."
                if ar else
                f"In {label}, {join(best)} recorded the highest result ({high}%) and {join(worst)} the lowest "
                f"({low}%) of the candidates compared."
            )
        differences.append({"label": label, "text": text})
    return differences


def build_candidate_comparison_entry(candidate, language="en"):
    """One candidate's row for the multi-candidate comparison view.

    Reads api.evaluations.models.SessionEvaluationSummary - the real,
    currently-populated scoring pipeline output - not the legacy
    api.scores ScoreSet/CandidateScore models, which nothing in the actual
    scoring pipeline writes to. Competency labels are humanized via
    EvaluationReportService._friendly_competency_name, the same mapping
    already used for the internal evaluation report, so a candidate's
    "unmapped" competency reads as "Overall Workforce Readiness" here too
    rather than as a raw internal code.

    `language` is the viewer's own dashboard locale (this compares
    candidates who may have taken their interview in different languages,
    so there's no single "the candidate's language" to fall back to here
    the way the certificate/report generators do) - passed through by the
    view from the frontend's current next-intl locale.
    """
    from api.evaluations.models import SessionEvaluationSummary
    from api.reports.services import EvaluationReportService

    latest_summary = (
        SessionEvaluationSummary.objects.filter(candidate=candidate)
        .order_by('-created_at')
        .first()
    )

    if latest_summary is not None and latest_summary.overall_percentage is not None:
        scores_by_area = {}
        for item in latest_summary.competencies_summary or []:
            label = EvaluationReportService._friendly_competency_name(
                item.get('competency_code'), item.get('competency_name'), language=language
            )
            percentage = item.get('percentage')
            if label and percentage is not None:
                scores_by_area[label] = float(percentage)

        return {
            'candidate_id': str(candidate.public_id),
            'candidate_name': candidate.get_full_name(),
            'job_role': candidate.get_job_role_display(),
            'average_score': float(latest_summary.overall_percentage),
            'scores_by_area': scores_by_area,
        }

    return {
        'candidate_id': str(candidate.public_id),
        'candidate_name': candidate.get_full_name(),
        'job_role': candidate.get_job_role_display(),
        'average_score': 0,
        'scores_by_area': {},
    }
