"""Multi-Role Suitability Assessment services (Option D, 8 Dec 2026).

Creation:   2-4 distinct active roles, any sector. One standard Screening
            session per role, in the order chosen, through
            InterviewSessionService.create_session - so each role reserves one
            Assessment Slot through the existing ledger and audit (2-4 Slots),
            and the whole assessment is created or nothing is.
Selection:  each role's own approved Screening allocation (7 questions). The
            cross-role overlap register only steers a later role away from
            questions that genuinely overlap one already drawn for an earlier
            role, within the same competency (never fewer questions).
Results:    per role, exactly what that role's Screening produced: readiness,
            competency results, gaps and training plan from its own report.
            "Insufficient Evidence" when a Critical competency of the role has
            no completed scored answer; "Incomplete" when the role's session
            did not complete. No ranking, no certificate.
"""
import datetime
import json
import logging
from functools import lru_cache
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from api.audit.services import AuditLogService
from api.core.constants import AuditLogCategory, InterviewEvaluationTier, InterviewSessionStatus
from api.interviews.models import InterviewConfiguration, QuestionBankVersion

from .models import MultiRoleAssessment, MultiRoleAssessmentRole

logger = logging.getLogger(__name__)

OVERLAP_REGISTER = Path(__file__).resolve().parents[1] / "interviews/fixtures/question_bank/cross_role_overlap_v1.json"

# Per-role states shown side by side.
NOT_STARTED = "NOT_STARTED"
IN_PROGRESS = "IN_PROGRESS"
INCOMPLETE = "INCOMPLETE"
PROCESSING = "PROCESSING"
UNDER_REVIEW = "UNDER_REVIEW"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
RESULT = "RESULT"
CANCELLED = "CANCELLED"

_NOT_STARTED = {InterviewSessionStatus.CREATED, InterviewSessionStatus.VERIFICATION_PENDING, InterviewSessionStatus.READY}
_RUNNING = {InterviewSessionStatus.IN_PROGRESS, InterviewSessionStatus.PAUSED}
_ENDED_INCOMPLETE = {InterviewSessionStatus.FAILED, InterviewSessionStatus.EXPIRED, InterviewSessionStatus.CANCELLED}


class MultiRoleError(ValueError):
    pass


@lru_cache(maxsize=1)
def overlap_register():
    """{"version": str, "neighbours": {code: frozenset(codes)}}."""
    data = json.loads(OVERLAP_REGISTER.read_text(encoding="utf-8"))
    neighbours = {}
    for pair in data["pairs"]:
        neighbours.setdefault(pair["a"], set()).add(pair["b"])
        neighbours.setdefault(pair["b"], set()).add(pair["a"])
    return {
        "version": data.get("register_version", ""),
        "neighbours": {code: frozenset(codes) for code, codes in neighbours.items()},
    }


ROLE_NAME_CACHE_SECONDS = 30 * 24 * 3600
ROLE_NAMES_TABLE = Path(__file__).resolve().parent / "role_names_v1.json"


@lru_cache(maxsize=1)
def role_name_table():
    """{"AM": {role_code: name}, ...}: the reviewed role names for the
    candidate languages (MR-ROLENAMES-1.0, validated 9 Dec 2026)."""
    data = json.loads(ROLE_NAMES_TABLE.read_text(encoding="utf-8"))
    return {lang.upper(): names for lang, names in data["names"].items()}


def candidate_role_name(role_code, english_name, language):
    """A role's name in the candidate's interface language, for the
    between-roles screen: the approved Arabic name for Arabic, the reviewed
    role-name table for the other candidate languages, a cached display
    translation for a role the table doesn't cover yet, and the English
    name when no translation is available (never blank)."""
    from django.core.cache import cache

    from api.evaluations.certificate_services import ROLE_NAME_AR
    from api.interviews.question_language import TranslationUnavailable, display_translate, language_key

    key = language_key(language or "")
    if not key or key == "EN" or not english_name:
        return english_name
    if key == "AR":
        return ROLE_NAME_AR.get(role_code, english_name)
    reviewed = role_name_table().get(key, {}).get(role_code)
    if reviewed:
        return reviewed
    cache_key = f"multi-role:role-name:{role_code}:{key}"
    cached = cache.get(cache_key)
    if cached:
        return cached
    try:
        text, _provider = display_translate(english_name, "EN", key)
    except TranslationUnavailable:
        return english_name
    except Exception:  # noqa: BLE001 - a translation outage must not block the candidate
        logger.exception("Role name translation failed for %s/%s", role_code, key)
        return english_name
    text = (text or "").strip() or english_name
    cache.set(cache_key, text, ROLE_NAME_CACHE_SECONDS)
    return text


def overlapping_codes(asked_codes):
    """Codes that genuinely overlap any of `asked_codes` (other roles only -
    the register pairs questions of different roles)."""
    neighbours = overlap_register()["neighbours"]
    out = set()
    for code in asked_codes:
        out |= neighbours.get(code, frozenset())
    return out


def screening_config(role_code, language):
    """The role's active Screening configuration in `language`, on an active
    pooled question bank - None when the role can't be offered."""
    config = (
        InterviewConfiguration.objects.filter(
            role_code=role_code, language=language,
            evaluation_tier=InterviewEvaluationTier.SCREENING, is_active=True,
        ).order_by("-id").first()
    )
    if config is None or not config.question_set_version:
        return None
    bank = QuestionBankVersion.objects.filter(version=config.question_set_version).first()
    if bank is None or bank.status != QuestionBankVersion.STATUS_ACTIVE or bank.profile_for(role_code) is None:
        return None
    return config


def available_roles(language):
    """Roles that can be selected: an active Screening configuration on an
    active pooled bank, in the requested language. Sector is informational
    only - any combination is allowed."""
    roles = {}
    for config in InterviewConfiguration.objects.filter(
        language=language, evaluation_tier=InterviewEvaluationTier.SCREENING, is_active=True,
    ).exclude(role_code="").order_by("role_name", "-id"):
        if config.role_code in roles:
            continue
        if screening_config(config.role_code, language) is None:
            continue
        bank = QuestionBankVersion.objects.get(version=config.question_set_version)
        profile = bank.profile_for(config.role_code) or {}
        roles[config.role_code] = {
            "role_code": config.role_code,
            "role_name": config.role_name,
            "sector": profile.get("sector", ""),
            "questions": config.total_questions,
        }
    return sorted(roles.values(), key=lambda r: (r["sector"], r["role_name"]))


def _owner_for(candidate):
    """Same owner InterviewSession creation will charge (EntitlementService.resolve_owner)."""
    if candidate.company_id:
        return "COMPANY", candidate.company
    return "USER", candidate.created_by


def _check_slots(candidate, needed):
    from api.payments.entitlement_services import EntitlementService
    from api.payments.models import PackageBalance

    owner_type, owner = _owner_for(candidate)
    if owner is None:
        return
    remaining = EntitlementService.get_balance_summary(owner_type, owner)[PackageBalance.SLOTS]["remaining"]
    if remaining is not None and remaining < needed:
        raise MultiRoleError(
            f"This assessment needs {needed} Screening credits (one per role); {remaining} available."
        )


def create_assessment(*, candidate, role_codes, language, created_by, answer_language=""):
    # v1 is AI Assessment only: no scheduled start, which would turn the
    # sessions into employer-led (SCHEDULED_INTERVIEW) assessments.
    from api.sessions.services import InterviewSessionService

    role_codes = [str(code).strip() for code in role_codes if str(code).strip()]
    if len(set(role_codes)) != len(role_codes):
        raise MultiRoleError("Each role can be selected only once.")
    if not MultiRoleAssessment.MIN_ROLES <= len(role_codes) <= MultiRoleAssessment.MAX_ROLES:
        raise MultiRoleError(
            f"Select between {MultiRoleAssessment.MIN_ROLES} and {MultiRoleAssessment.MAX_ROLES} roles."
        )
    language = (language or "EN").upper()
    configs = []
    for code in role_codes:
        config = screening_config(code, language)
        if config is None:
            raise MultiRoleError(f"Role '{code}' is not available for a Screening assessment in {language}.")
        configs.append(config)
    _check_slots(candidate, len(configs))

    register = overlap_register()
    with transaction.atomic():
        assessment = MultiRoleAssessment.objects.create(
            candidate=candidate,
            organization=candidate.company,
            created_by=created_by,
            language=language,
            answer_language=(answer_language or "").upper(),
            overlap_register_version=register["version"],
        )
        asked = set()
        for position, config in enumerate(configs, start=1):
            avoid = overlapping_codes(asked)
            # create_session raises ValueError (e.g. no Slot left, package
            # coverage, question-selection gap): the atomic block rolls the
            # whole assessment back, Slot reservations included.
            session = InterviewSessionService.create_session(
                candidate=candidate, config=config, created_by=created_by,
                answer_language=answer_language,
                avoid_question_codes=avoid,
            )
            codes = set(
                session.questions.exclude(question_template=None)
                .values_list("question_template__question_code", flat=True)
            )
            MultiRoleAssessmentRole.objects.create(
                assessment=assessment, session=session, role_code=config.role_code,
                role_name=session.role_name, position=position,
                overlap_avoided_codes=sorted(avoid & _role_pool_codes(config)),
                overlap_kept_codes=sorted(codes & avoid),
            )
            asked |= codes
        AuditLogService.log(
            user=created_by,
            action="MULTI_ROLE_ASSESSMENT_CREATED",
            category=AuditLogCategory.SESSION,
            description=f"Multi-Role Suitability Assessment created for {candidate.get_full_name()} "
                        f"({len(configs)} roles, {len(configs)} Screening credits reserved)",
            resource=assessment,
            data={
                "assessment_id": str(assessment.public_id),
                "candidate_id": str(candidate.public_id),
                "roles": role_codes,
                "language": language,
                "overlap_register_version": register["version"],
                "sessions": [str(entry.session.public_id) for entry in assessment.roles.select_related("session")],
            },
        )
    return assessment


def _role_pool_codes(config):
    from api.questions.models import QuestionTemplate

    return set(
        QuestionTemplate.objects.filter(
            question_set_version=config.question_set_version, role_code=config.role_code,
            language=config.language, is_active=True,
        ).values_list("question_code", flat=True)
    )


def cancel_assessment(assessment, *, reason="", actor=None):
    """Cancel every role session that has not started (their Slots are
    released by the standard cancellation); started or finished roles are
    left as they are and keep their results."""
    from api.sessions.services import InterviewSessionService

    with transaction.atomic():
        cancelled = []
        for entry in assessment.roles.select_related("session"):
            if entry.session.status in _NOT_STARTED:
                InterviewSessionService.cancel_session(entry.session, reason=reason, actor=actor)
                cancelled.append(entry.role_code)
        assessment.status = MultiRoleAssessment.STATUS_CANCELLED
        assessment.cancelled_at = timezone.now()
        assessment.cancellation_reason = reason or ""
        assessment.save(update_fields=["status", "cancelled_at", "cancellation_reason", "updated_at"])
        if actor:
            AuditLogService.log(
                user=actor, action="MULTI_ROLE_ASSESSMENT_CANCELLED", category=AuditLogCategory.SESSION,
                description="Multi-Role Suitability Assessment cancelled", resource=assessment,
                data={"assessment_id": str(assessment.public_id), "cancelled_roles": cancelled, "reason": reason},
            )
    return assessment


def next_session(session):
    """The next role session of the same Multi-Role assessment that the
    candidate can still take, or None. Used by the candidate flow after a
    role finishes, so one link runs all roles in order."""
    entry = getattr(session, "multi_role_entry", None) if session is not None else None
    if entry is None:
        return None
    later = (
        entry.assessment.roles.select_related("session")
        .filter(position__gt=entry.position)
        .order_by("position")
    )
    for candidate_entry in later:
        nxt = candidate_entry.session
        if nxt.status in _NOT_STARTED | _RUNNING and not nxt.is_expired():
            return nxt
    return None


# ---------------------------------------------------------------- results

def _profile(session):
    bank = QuestionBankVersion.objects.filter(version=session.question_set_version).first()
    return (bank.profile_for(session.role_code) if bank else None) or {}


def _critical_competencies(session):
    return {code for code, level in _profile(session).get("criticality", {}).items() if level == "Critical"}


def _coverage(session):
    """Which of the role's competencies its Screening allocation assesses
    (the Critical ones) and which it does not (shown as "Not assessed";
    competencies outside the role profile, N/A, are omitted)."""
    profile = _profile(session)
    allocation = (profile.get("allocation") or {}).get(InterviewEvaluationTier.SCREENING, {})
    in_profile = [code for code, level in (profile.get("criticality") or {}).items() if level != "N/A"]
    return (
        [code for code in in_profile if allocation.get(code)],
        [code for code in in_profile if not allocation.get(code)],
    )


def _insufficient_critical(evaluation, critical):
    """Critical competencies with no completed scored answer - the report's
    own INSUFFICIENT_EVIDENCE / NOT_ASSESSED condition, applied to the
    competencies the role profile marks Critical."""
    from api.evaluations.models import CompetencyEvaluationResult

    evidenced = set(
        CompetencyEvaluationResult.objects.filter(
            evaluation=evaluation, competency_code__in=critical, completed_response_count__gt=0, max_score__gt=0,
        ).values_list("competency_code", flat=True)
    )
    return sorted(critical - evidenced)


def _verification_url(report_number):
    from api.reports.services import EvaluationReportService

    return EvaluationReportService._build_qr_verification_url(report_number=report_number) if report_number else ""


def assessment_reference(assessment):
    """Stable reference printed on the Multi-Role page and PDF, e.g.
    ML-MR-2026-5CACE33A. Identifies the grouping only; the verifiable
    documents are each role's own report."""
    return f"ML-MR-{assessment.created_at.year}-{assessment.public_id.hex[:8].upper()}"


def _report_view(evaluation, language):
    from api.reports.models import EvaluationReport
    from api.reports.services import EvaluationReportService

    report = evaluation.reports.filter(report_status=EvaluationReport.STATUS_ACTIVE).first()
    if report is None:
        return None, {}, []
    rendition = EvaluationReportService.rendition_for(report, language) if language else None
    payload = (rendition.report_payload if rendition else report.report_payload) or {}
    breakdown = (rendition.competency_breakdown if rendition else report.competency_breakdown) or []
    return report, payload, breakdown


# Consolidated employer report (management decision A1, 9 Dec 2026): every
# competency of every role in exactly one of four states.
MEETS_STANDARD = "MEETS_STANDARD"
GAP_CONFIRMED = "GAP_CONFIRMED"
NOT_ASSESSED = "NOT_ASSESSED"
NOT_APPLICABLE = "NOT_APPLICABLE"

# The report's five competencies, in its order.
COMPETENCY_ORDER = (
    ("safety_awareness", "SAFETY"),
    ("hygiene_standards", "HYGIENE"),
    ("communication_ability", "COMMUNICATION"),
    ("task_execution", "PRACTICAL_TASKS"),
    ("behavior_integrity", "BEHAVIORAL"),
)

# OUT-07 (Critical zero-score cap) went live on 8 Dec 2026 at 14:35 UTC.
# Results scored before then stay as scored (decision A1 point 4).
OUT07_LIVE_AT = datetime.datetime(2026, 12, 8, 14, 35, tzinfo=datetime.timezone.utc)

NEXT_STEP = {
    # A Ready result with a confirmed gap (scored before OUT-07) proceeds
    # with training for that gap: see role_result.
    "READY": "PROCEED",
    "PARTIALLY_READY": "TRAIN_THEN_REASSESS",
    "NOT_READY": "NOT_SUITABLE_NOW",
    # Not every answer could be scored: no readiness decision for this role.
    "INCOMPLETE": "COMPLETE_ASSESSMENT",
}


def _competency_matrix(session, breakdown, plan, language):
    """One row per report competency, in one of the four states."""
    from api.reports.services import EvaluationReportService

    labels = (EvaluationReportService.CANONICAL_COMPETENCY_DIMENSIONS_AR if language == "ar"
              else EvaluationReportService.CANONICAL_COMPETENCY_DIMENSIONS)
    profile = _profile(session)
    criticality = profile.get("criticality") or {}
    allocation = (profile.get("allocation") or {}).get(InterviewEvaluationTier.SCREENING, {})
    rows_by_code = {row.get("competency_code"): row for row in breakdown}
    cards = {card.get("dimension"): card for card in plan}
    matrix = []
    for (code, dimension), label in zip(COMPETENCY_ORDER, labels):
        level = criticality.get(code, "N/A")
        row = rows_by_code.get(code) or {}
        card = cards.get(dimension)
        item = {"competency_code": code, "label": label, "critical": level == "Critical", "assessed": False,
                "percentage": None, "score_display": "", "priority": "", "priority_display": "",
                "training_area": ""}
        if level not in ("Critical", "Non-Critical"):
            item["state"] = NOT_APPLICABLE
        elif not allocation.get(code) or row.get("assessment_status") in ("NOT_ASSESSED", "INSUFFICIENT_EVIDENCE") \
                or not row:
            item["state"] = NOT_ASSESSED
        else:
            below = "BELOW_THRESHOLD" in (row.get("status"), row.get("assessment_status"))
            item.update(
                assessed=True,
                training_area=(card or {}).get("training_area", ""),
                state=GAP_CONFIRMED if (card or below) else MEETS_STANDARD,
                percentage=row.get("percentage"),
                score_display=row.get("score_display", ""),
                priority=(card or {}).get("priority", ""),
                priority_display=(card or {}).get("priority_display", ""),
            )
        matrix.append(item)
    return matrix


def _earlier_rule_note(session, evaluation, summary, readiness):
    """Decision A1 point 4: a result scored before OUT-07 went live keeps its
    stored outcome. Where OUT-07 would now give a different one (a Critical
    answer scored 0 on a Ready result), say so - the result is not changed."""
    from api.evaluations.certificate_services import zero_scored_critical_answers

    if summary is None or summary.created_at >= OUT07_LIVE_AT or readiness != "READY":
        return None
    zero = zero_scored_critical_answers(
        session, list(evaluation.response_results.select_related("question", "response")),
    )
    if not zero:
        return None
    return {"rule": "OUT-07", "rule_live_at": OUT07_LIVE_AT.isoformat(), "zero_scored_critical_answers": len(zero),
            "current_rule_outcome": "PARTIALLY_READY"}


def role_result(entry, *, viewer=None, language="en"):
    from api.evaluations.human_review_services import is_hidden_from
    from api.evaluations.readiness_record_services import EvaluationReadinessRecordService

    session = entry.session
    assessed, not_assessed = _coverage(session)
    base = {
        "position": entry.position,
        "role_code": entry.role_code,
        "role_name": entry.role_name or session.role_name,
        "session_id": str(session.public_id),
        "session_status": session.status,
        "questions": session.total_questions,
        # Screening scope (agreed 8 Dec): Critical competencies only.
        "scope": "CRITICAL_COMPETENCIES_ONLY",
        "assessed_competencies": assessed,
        "not_assessed_competencies": not_assessed,
    }
    if session.status == InterviewSessionStatus.CANCELLED and entry.assessment.status == MultiRoleAssessment.STATUS_CANCELLED:
        return {**base, "state": CANCELLED}
    if session.status in _NOT_STARTED:
        return {**base, "state": INCOMPLETE if session.is_expired() else NOT_STARTED}
    if session.status in _RUNNING:
        return {**base, "state": IN_PROGRESS}
    if session.status in _ENDED_INCOMPLETE:
        return {**base, "state": INCOMPLETE}

    evaluation = getattr(session, "linked_evaluation", None)
    if evaluation is None or not evaluation.session_summaries.exists():
        return {**base, "state": PROCESSING}
    if is_hidden_from(evaluation, viewer):
        return {**base, "state": UNDER_REVIEW}

    answered = session.questions.filter(responses__isnull=False).distinct().count()
    insufficient = _insufficient_critical(evaluation, _critical_competencies(session))
    report, payload, breakdown = _report_view(evaluation, language)
    readiness = EvaluationReadinessRecordService.current_readiness_status(evaluation)
    common = {
        **base,
        "answered_questions": answered,
        "evaluation_id": str(evaluation.public_id),
        "report_id": str(report.public_id) if report else None,
        "report_number": report.report_number if report else "",
        # Each role's own report is the verifiable document: the combined
        # page and PDF link to it (QR) rather than issue a document of their own.
        "report_generated_at": report.created_at.isoformat() if report else None,
        "verification_url": _verification_url(report.report_number) if report else "",
    }
    if insufficient:
        return {**common, "state": INSUFFICIENT_EVIDENCE, "insufficient_competencies": insufficient}
    summary = evaluation.session_summaries.first()
    critical = _critical_competencies(session)
    competencies = [
        {
            "competency_code": row.get("competency_code"),
            "competency_name": row.get("display_name") or row.get("competency_name"),
            "critical": row.get("competency_code") in critical,
            "assessment_status": row.get("assessment_status") or row.get("status"),
            "score_display": row.get("score_display", ""),
            "percentage": row.get("percentage"),
        }
        for row in breakdown
    ]
    plan = payload.get("improvement_plan") or []
    matrix = _competency_matrix(session, breakdown, plan, language)
    next_step = NEXT_STEP.get(readiness, "")
    if next_step == "PROCEED" and plan:
        next_step = "PROCEED_WITH_TRAINING"
    return {
        **common,
        "state": RESULT,
        "readiness_status": readiness,
        "readiness_label": payload.get("readiness_label", ""),
        "overall_percentage": float(summary.overall_percentage) if summary else None,
        "competencies": competencies,
        "gaps": [
            {
                "competency": item.get("competency"),
                # Why it is a gap (e.g. OUT-07: a Critical answer scored 0),
                # in the viewer's language, as on the report's gap card.
                "gap": item.get("gap", ""),
                "zero_scored_critical": bool(item.get("zero_scored_critical")),
                "priority": item.get("priority"),
                "priority_display": item.get("priority_display") or item.get("priority"),
                "critical": bool(item.get("critical")),
                "training_area": item.get("training_area") or item.get("recommended_action", ""),
                "training_focus": item.get("training_focus", ""),
                # The exact question(s) behind the gap and their approved
                # procedure (management review, 12 Dec 2026).
                "targeted_training": item.get("targeted_training") or [],
            }
            for item in plan
        ],
        "evidence_limits": payload.get("improvement_evidence_limits") or [],
        "incomplete": answered < session.total_questions,
        # Consolidated report (decision A1, 9 Dec 2026).
        "competency_matrix": matrix,
        "strengths": [row["label"] for row in matrix if row["state"] == MEETS_STANDARD],
        "critical_met": sum(1 for row in matrix if row["critical"] and row["state"] == MEETS_STANDARD),
        "critical_total": sum(1 for row in matrix if row["critical"]),
        "next_step": next_step,
        # Management review, 10 Dec 2026: the three coverage states listed
        # per role, and identity verification kept apart from readiness.
        "assessed_labels": [row["label"] for row in matrix if row["assessed"]],
        "not_assessed_labels": [row["label"] for row in matrix if row["state"] == NOT_ASSESSED],
        "not_applicable_labels": [row["label"] for row in matrix if row["state"] == NOT_APPLICABLE],
        "identity_verified": bool(session.identity_verified),
        # The real review state, not the presence of AI notes (point 5).
        "held_for_human_review": bool(getattr(evaluation, "is_held_for_review", False)),
        "earlier_rule_note": _earlier_rule_note(session, evaluation, summary, readiness),
    }


def assessment_summary(assessment, *, viewer=None, language="en"):
    roles = [
        role_result(entry, viewer=viewer, language=language)
        for entry in assessment.roles.select_related("session").order_by("position")
    ]
    finished = {RESULT, INSUFFICIENT_EVIDENCE, INCOMPLETE, UNDER_REVIEW, CANCELLED}
    if assessment.status == MultiRoleAssessment.STATUS_CANCELLED:
        overall = "CANCELLED"
    elif all(r["state"] == NOT_STARTED for r in roles):
        overall = NOT_STARTED
    elif all(r["state"] in finished for r in roles):
        overall = "COMPLETED" if all(r["state"] != INCOMPLETE for r in roles) else "COMPLETED_WITH_INCOMPLETE_ROLES"
    else:
        overall = IN_PROGRESS
    results = [r for r in roles if r["state"] == RESULT]
    return {
        "status": overall,
        "roles": roles,
        # No overall verdict (decision A1 point 1): counts per role only.
        "counts": {
            "roles": len(roles),
            "with_result": len(results),
            "ready": sum(1 for r in results if r.get("readiness_status") == "READY"),
            "partially_ready": sum(1 for r in results if r.get("readiness_status") == "PARTIALLY_READY"),
            "not_ready": sum(1 for r in results if r.get("readiness_status") == "NOT_READY"),
        },
        "incomplete_roles": [r["role_code"] for r in roles if r["state"] == INCOMPLETE],
        "certificate": None,
        "ranking": None,
    }
