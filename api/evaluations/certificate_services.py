import base64
import hashlib
import io
import uuid
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from api.core.constants import ReadinessStatus
from api.core.pdf_fonts import arabic_font_context
from .models import Certificate
from .readiness_record_services import EvaluationReadinessRecordService

READINESS_FRAMEWORK_VERSION = "v1.0"
MINIMUM_CERTIFICATE_QUALITY = "Good"
# Report notes that never hold a certificate (A4/A7, 9 Dec 2026): notes
# about the transcript or its translation, not about what was answered.
# "low_confidence_interpretation" is NOT here: despite its name it also
# carries safety concerns and negative-indicator evidence for a response.
INFORMATIONAL_REVIEW_FLAG_TYPES = frozenset({
    "transcript_issue",
    "translation_issue",
})
MINIMUM_REQUIRED_DIMENSIONS = 4
REQUIRED_DIMENSIONS = (
    "SAFETY",
    "HYGIENE",
    "COMMUNICATION",
    "PRACTICAL_TASKS",
    "BEHAVIORAL",
)

# Which of the 5 canonical dimensions each role's OWN question bank
# actually contains questions for, audited directly against production
# QuestionTemplate data (active, English rows; see the role/dimension
# coverage query this was generated from). A fixed global "4 of 5"
# requirement is wrong for most roles: e.g. driver's question bank has
# no HYGIENE or COMMUNICATION questions at all, so a driver candidate
# could never reach 4 covered dimensions no matter how well they
# performed. A role missing here (not yet audited, or newly added)
# falls back to the global REQUIRED_DIMENSIONS above - never silently
# assumed to cover all 5.
REQUIRED_DIMENSIONS_BY_ROLE = {
    "basic_patient_support": ("SAFETY", "HYGIENE", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "elderly_medical_support": ("SAFETY", "HYGIENE", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "home_care_assistant": ("SAFETY", "HYGIENE", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "livestock_support": ("SAFETY", "HYGIENE", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "restaurant_staff": ("SAFETY", "HYGIENE", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL"),
    # Cooking (Household), COOK1.0 - inactive until approved; its pooled
    # profile governs readiness, this is the legacy fallback only.
    "domestic_worker_cooking": ("SAFETY", "HYGIENE", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "child_caregiver": ("SAFETY", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "security_guard": ("SAFETY", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "commercial_cleaner": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "domestic_worker": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "driver": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "elderly_caregiver": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "event_security": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "farm_worker": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "front_desk_agent": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "general_labor": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "hotel_housekeeper": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "industrial_cleaner": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "nursing_assistant": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "skilled_trades": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "special_needs_caregiver": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
    "warehouse_staff": ("SAFETY", "PRACTICAL_TASKS", "BEHAVIORAL"),
}


def required_dimensions_for_role(role_code):
    return REQUIRED_DIMENSIONS_BY_ROLE.get(role_code, REQUIRED_DIMENSIONS)


def minimum_required_dimensions_for_role(role_code):
    """Same "allow one miss" slack the original global 4-of-5 threshold
    used, scaled to however many dimensions this role's own question bank
    can ever cover - a role with only 3 possible dimensions needs 2, not
    the global 4 (which it could never reach), and a role with just 1
    needs that 1 (there's no dimension to spare)."""
    dims = required_dimensions_for_role(role_code)
    if len(dims) <= 1:
        return len(dims)
    return max(1, len(dims) - 1)


QUALITY_RANK = {
    "Limited": 1,
    "Good": 2,
    "Excellent": 3,
}

_ICON_PATH = Path(__file__).resolve().parent / "assets" / "meritlense-logo.png"
_icon_data_uri_cache = None


def _icon_data_uri():
    """The MeritLense icon mark only (no wordmark baked in) - the
    certificate renders "MeritLense" as live text next to it (see
    .brand-row / .wordmark in certificate.html) rather than a wordmark
    flattened into the image, so the icon and text line up cleanly side by
    side. Same icon-only asset api/reports/services.py already uses. Read
    once per process and cached - it's a fixed asset, not per-certificate
    data."""
    global _icon_data_uri_cache
    if _icon_data_uri_cache is None:
        encoded = base64.b64encode(_ICON_PATH.read_bytes()).decode()
        _icon_data_uri_cache = f"data:image/png;base64,{encoded}"
    return _icon_data_uri_cache

# certificate_id (ML-YYYY-NNNNNN) and assessment_id (ASM-YYYY-NNNNNN) are
# deliberately two separate counters on two separate fields - the
# certificate identifies the issued document, the assessment ID identifies
# the underlying completed assessment record, and neither is derived from
# the other. A get_or_create-style retry loop handles the (currently
# negligible, single-digit-per-day volume) race between the count() read
# and the unique constraint on save.
_MAX_ID_ATTEMPTS = 5

# Mirrors three of EvaluationReportService._resolve_readiness_indicator's
# four levels - the same real, already-computed readiness classification
# used in the internal evaluation report, not a second judgment re-derived
# from the raw score. "position" drives the readiness badge's color
# (1 = red, 3 = green). No INCOMPLETE entry: certificate_eligibility()'s
# own coverage check (MINIMUM_REQUIRED_DIMENSIONS, same check that sets
# INCOMPLETE in the first place) always blocks certificate generation
# before this gauge is ever looked up for that state - the .get() fallback
# below is just defensive, not an expected path.
# Rating labels: rulebook OUT-06 (docs/ASSESSMENT_RULES.md).
READINESS_GAUGE = {
    "NOT_READY": {"label": "Not Ready", "label_ar": "غير جاهز", "position": 1},
    "PARTIALLY_READY": {"label": "Partially Ready", "label_ar": "جاهز جزئيًا", "position": 2},
    "READY": {"label": "Ready", "label_ar": "جاهز", "position": 3},
}

# Mirrors MeritLense-ui/messages/ar/common.json's
# shared.startSessionModal.roles - kept in sync manually since the
# certificate PDF is rendered server-side with no access to those i18n
# files. A role_code missing here (not yet translated) falls back to the
# English role_name rather than failing certificate generation.
ROLE_NAME_AR = {
    "domestic_worker": "عاملة منزلية",  # approved Arabic term (29 Nov 2026)
    "domestic_worker_cooking": "الطبخ المنزلي",  # Cooking (Household); pending bilingual review
    "child_caregiver": "مربية أطفال",
    "elderly_caregiver": "مرافق كبار السن",
    "special_needs_caregiver": "مرافق ذوي الاحتياجات الخاصة",
    "nursing_assistant": "مساعد تمريض",
    "home_care_assistant": "مساعد رعاية منزلية",
    "elderly_medical_support": "الدعم الطبي لكبار السن",
    "basic_patient_support": "الدعم الأساسي للمرضى",
    "hotel_housekeeper": "عاملة نظافة فندقية",
    "front_desk_agent": "موظف استقبال وخدمة الضيوف",
    "restaurant_staff": "طاقم مطعم",
    "security_guard": "حارس أمن",
    "event_security": "أمن الفعاليات",
    "commercial_cleaner": "عامل نظافة تجارية",
    "industrial_cleaner": "عامل نظافة صناعية",
    "warehouse_staff": "طاقم المستودع",
    "driver": "سائق",
    "general_labor": "عامل عام",
    "skilled_trades": "الحرف المهنية والصيانة",
    "farm_worker": "عامل مزرعة",
    "livestock_support": "دعم تربية الماشية",
}

# Mirrors the frontend's shared.evaluatorRatingCard.riskLevel translations
# (same file as above) - behavioral_risk_level() itself must keep returning
# the raw English enum value (the frontend's EvaluatorRatingCard translates
# it client-side), so this only applies at the point a document is actually
# rendered in Arabic.
BEHAVIORAL_RISK_LEVEL_AR = {
    "Low": "منخفض",
    "Medium": "متوسط",
    "High": "مرتفع",
    "Not Assessed": "لم يُقيَّم",
}


def _localized_role_name(session, candidate, language):
    role_name = session.role_name if session else candidate.job_role
    if language == "ar" and session and session.role_code in ROLE_NAME_AR:
        return ROLE_NAME_AR[session.role_code]
    return role_name


class CertificateGenerationError(Exception):
    pass


def _revoke_existing_certificate(evaluation, reason):
    from api.core.constants import CertificateStatus

    if not hasattr(evaluation, "certificate"):
        evaluation.certificate_status = CertificateStatus.NOT_ISSUED
        evaluation.certificate_issued_at = None
        evaluation.save(update_fields=["certificate_status", "certificate_issued_at"])
        return

    evaluation.certificate_status = CertificateStatus.REVOKED
    evaluation.save(update_fields=["certificate_status"])

    from api.audit.services import AuditLogService
    from api.core.constants import AuditLogAction, AuditLogCategory

    AuditLogService.log_system(
        action=AuditLogAction.CERTIFICATE_REVOKED,
        category=AuditLogCategory.EVALUATION,
        description=f"Certificate revoked for evaluation {evaluation.id}: {reason}",
        resource=evaluation.certificate,
        data={"reason": reason},
    )


def _canonical_dimension(*values):
    haystack = " ".join(str(value or "").lower() for value in values)
    if any(token in haystack for token in ("safety", "hazard", "patient safety")):
        return "SAFETY"
    if any(token in haystack for token in ("hygiene", "clean", "sanitation")):
        return "HYGIENE"
    if any(token in haystack for token in ("communication", "language")):
        return "COMMUNICATION"
    if any(token in haystack for token in ("practical", "task execution", "task")):
        return "PRACTICAL_TASKS"
    # "psych"/"professional" is the legacy skill_tags.py "Psych &
    # Professional" category, not one of the 5 approved
    # CANONICAL_COMPETENCY_DIMENSIONS - its evidence counts toward
    # BEHAVIORAL, same governance-approved dimension as integrity/behavior.
    if any(token in haystack for token in ("behavior", "integrity", "reliability", "psych", "professional")):
        return "BEHAVIORAL"
    return None


def assessed_dimensions(summary):
    """A competency counts toward coverage only once ITS OWN configured
    minimum evidence requirement is satisfied - STATUS_INCOMPLETE means
    some but not all of that competency's expected responses were
    completed (see Week6ScoringService._aggregate_competencies), which is
    partial evidence, not sufficient coverage. Previously this only
    excluded INCOMPLETE competencies that also had zero completed
    responses, so a competency with SOME (but not all) responses done
    still silently counted as "covered"."""
    dimensions = set()
    for item in summary.competencies_summary or []:
        response_count = int(item.get("completed_response_count") or 0)
        percentage = item.get("percentage")
        status = str(item.get("status") or "").upper()
        if response_count <= 0 and percentage in (None, ""):
            continue
        if status in {"NOT_STARTED", "INCOMPLETE"}:
            continue
        dimension = _canonical_dimension(item.get("competency_code"), item.get("competency_name"))
        if dimension:
            dimensions.add(dimension)
    return dimensions


# Per-role competency configuration for roles migrated onto the full
# Required/Critical readiness framework - a finer-grained model than the
# plain REQUIRED_DIMENSIONS_BY_ROLE + "allow one miss" slack every other
# (not-yet-migrated) role still uses via minimum_required_dimensions_for_role.
# A dimension listed here is one of:
#   "CRITICAL"     - required; below its own 60% threshold -> NOT_READY
#   "NON_CRITICAL" - required; below its own 60% threshold -> PARTIALLY_READY
#                    (only reached once every Critical dimension has passed)
# A dimension the role doesn't list at all is Not Applicable: excluded from
# both the coverage requirement and the below-threshold check entirely -
# never silently treated as "required but always failing".
ROLE_COMPETENCY_CONFIG = {
    # Driver-v1.2, per the approved specification. Communication Ability is
    # Required/Non-Critical here by explicit direction, even though the
    # driver question bank has zero questions for it today (confirmed
    # against production QuestionTemplate/ScoringRule data) - every driver
    # assessment will correctly land on INCOMPLETE (Insufficient Evidence)
    # rather than READY/PARTIALLY_READY until real Communication Ability
    # questions exist for this role. That's the intended, accepted
    # consequence of marking it Required rather than Not Applicable - see
    # evaluate_role_competency_readiness's "missing" branch below, which is
    # exactly the rule this configuration is relying on to surface the gap
    # instead of silently hiding it.
    "driver": {
        "SAFETY": "CRITICAL",
        "PRACTICAL_TASKS": "CRITICAL",
        "BEHAVIORAL": "NON_CRITICAL",
        "COMMUNICATION": "NON_CRITICAL",
    },
}


COMPETENCY_DIMENSIONS = {
    "safety_awareness": "SAFETY",
    "task_execution": "PRACTICAL_TASKS",
    "hygiene_standards": "HYGIENE",
    "communication_ability": "COMMUNICATION",
    "behavior_integrity": "BEHAVIORAL",
}


def _bank_version_config(role_code, question_set_version, evaluation_tier):
    """A pooled question bank (GOV2.0+) carries the approved role profile -
    Critical / Non-Critical / N/A per competency - with the version itself,
    so readiness for its sessions follows that profile for every role, not
    just the roles hard-coded above. A tier only requires the competencies
    its allocation actually asks about (Screening's 7 questions don't cover
    every Non-Critical competency by design). Sessions on an unpooled
    version (GOV1.2 and history) never reach this."""
    if not question_set_version:
        return None
    from api.interviews.models import QuestionBankVersion

    bank = QuestionBankVersion.objects.filter(version=question_set_version).first()
    profile = bank.profile_for(role_code) if bank else None
    if not profile:
        return None
    allocation = (profile.get("allocation") or {}).get(str(evaluation_tier or "").upper()) or {}
    return {
        COMPETENCY_DIMENSIONS[code]: "CRITICAL" if level == "Critical" else "NON_CRITICAL"
        for code, level in profile["criticality"].items()
        if level in ("Critical", "Non-Critical") and code in COMPETENCY_DIMENSIONS
        and (not allocation or allocation.get(code, 0) > 0)
    }


def role_dimension_criticality(role_code, question_set_version=""):
    """The role profile's own marking of every competency, whatever the
    tier: {dimension: "CRITICAL" | "NON_CRITICAL" | "NOT_APPLICABLE"}, or
    None for a session not on a pooled bank. Used to tell a competency the
    role excludes (Not Applicable) from one the role has but this tier's
    questions don't cover (Not Assessed) - management decision A1, 9 Dec
    2026. Readiness keeps using role_competency_config."""
    if not question_set_version:
        return None
    from api.interviews.models import QuestionBankVersion

    bank = QuestionBankVersion.objects.filter(version=question_set_version).first()
    profile = bank.profile_for(role_code) if bank else None
    if not profile:
        return None
    marking = {"Critical": "CRITICAL", "Non-Critical": "NON_CRITICAL"}
    return {
        COMPETENCY_DIMENSIONS[code]: marking.get(level, "NOT_APPLICABLE")
        for code, level in (profile.get("criticality") or {}).items()
        if code in COMPETENCY_DIMENSIONS
    }


def role_competency_config(role_code, question_set_version="", evaluation_tier=""):
    return (
        _bank_version_config(role_code, question_set_version, evaluation_tier)
        or ROLE_COMPETENCY_CONFIG.get(role_code)
    )


def _has_safety_concern(result):
    artifact = getattr(result.response, "evaluation_input_artifact", None)
    if artifact is None:
        return False
    if (artifact.metadata or {}).get("safety_concern"):
        return True
    # Evidence prepared before the flag existed records it in its reason
    # (an ungraded unsafe action too - manager decision, 16 Dec 2026).
    reason = artifact.review_reason or ""
    return "Possible safety or compliance concern" in reason or "Negative indicator evidence recorded" in reason


def safety_concern_answers(response_results):
    """HR-01 safety net (15 Dec 2026): answers on which the interpreter
    raised a safety or compliance concern that is not itself a critical
    failure. They no longer leave the result incomplete or held, but such a
    result can never be Ready: readiness is at most Partially Ready and the
    concern is named in the readiness reason."""
    answers = []
    for result in response_results:
        if result.critical_failure or not _has_safety_concern(result):
            continue
        answers.append({
            "response_id": str(result.response.public_id),
            "question_order": result.question.question_order,
            "question_code": (result.metadata or {}).get("question_code", ""),
            "competency_code": result.competency_code,
            "competency_name": result.competency_name,
        })
    return answers


def zero_scored_critical_answers(session, response_results):
    """OUT-07 (manager decision, 8 Dec 2026): answers in a Critical
    competency of the role that scored 0. Such an answer shows the candidate
    could not give any of the expected actions for a Critical situation, even
    when the competency as a whole still meets its pass mark.

    Not counted here: an answer with a critical failure (unsafe action -
    OUT-03 already gives Not Ready) and one whose question carries no
    points. An answer with an AI note is counted like any other (HR-01). Only sessions on a role profile with
    Critical competencies (pooled GOV2.0+ banks, migrated roles) take part;
    legacy sessions have no Critical marking to apply it to."""
    if session is None:
        return []
    config = role_competency_config(
        getattr(session, "role_code", ""),
        getattr(session, "question_set_version", ""),
        getattr(session, "evaluation_tier", ""),
    ) or {}
    critical = {dim for dim, level in config.items() if level == "CRITICAL"}
    if not critical:
        return []
    answers = []
    for result in response_results:
        if result.critical_failure:
            continue
        if result.max_score <= 0 or result.score > 0:
            continue
        dimension = _canonical_dimension(result.competency_code, result.competency_name)
        if dimension not in critical:
            continue
        answers.append({
            "response_id": str(result.response.public_id),
            "question_id": str(result.question.public_id),
            "question_order": result.question.question_order,
            "question_code": (result.metadata or {}).get("question_code", ""),
            "competency_code": result.competency_code,
            "competency_name": result.competency_name,
            "dimension": dimension,
        })
    return answers


def evaluate_role_competency_readiness(summary, role_code):
    """Required/Critical readiness decision for a role in
    ROLE_COMPETENCY_CONFIG. Returns (status, reason) using ReadinessStatus
    values, or None if this role hasn't been migrated onto the new model -
    callers fall back to the legacy REQUIRED_DIMENSIONS_BY_ROLE +
    minimum_required_dimensions_for_role path in that case, unchanged.

    Rulebook OUT-02 / OUT-03.

    Rules (matching the approved Driver-v1.2 specification):
    - Required Competency Coverage must be 100% - every Required dimension
      (Critical or Non-Critical) must have sufficient evidence, no slack.
    - A Critical dimension below its threshold -> NOT_READY.
    - A Non-Critical dimension below its threshold (with every Critical one
      passing) -> PARTIALLY_READY.
    - An answer in a Critical dimension that scored 0 (no critical failure)
      -> at most PARTIALLY_READY (OUT-07, 8 Dec 2026).
    - Everything passing -> READY.
    """
    session = getattr(summary, "session", None)
    config = role_competency_config(
        role_code,
        getattr(session, "question_set_version", ""),
        getattr(session, "evaluation_tier", ""),
    )
    if config is None:
        return None

    covered = assessed_dimensions(summary)
    failed = below_threshold_dimensions(summary)
    required_dims = set(config.keys())
    critical_dims = {dim for dim, level in config.items() if level == "CRITICAL"}
    non_critical_dims = required_dims - critical_dims

    missing = required_dims - covered
    if missing:
        return (
            ReadinessStatus.INCOMPLETE,
            f"Required competency coverage incomplete: {', '.join(sorted(missing))} not yet sufficiently assessed.",
        )

    failed_critical = failed & critical_dims
    if failed_critical:
        return (
            ReadinessStatus.NOT_READY,
            f"Critical competency below threshold: {', '.join(sorted(failed_critical))}.",
        )

    reasons = []
    failed_non_critical = failed & non_critical_dims
    if failed_non_critical:
        reasons.append(f"Non-critical competency below threshold: {', '.join(sorted(failed_non_critical))}.")
    # OUT-07: a zero-scored answer in a Critical competency caps the result
    # at Partially Ready, even when that competency meets its pass mark.
    zero_critical = [
        item for item in ((summary.metadata or {}).get("zero_scored_critical_answers") or [])
        if item.get("dimension") in critical_dims
    ]
    if zero_critical:
        codes = ", ".join(item.get("question_code") or f"Q{item.get('question_order')}" for item in zero_critical)
        reasons.append(f"Critical question scored 0: {codes}.")
    # HR-01 safety net: a possible safety concern on an answer caps the
    # result at Partially Ready.
    concerns = (summary.metadata or {}).get("safety_concern_answers") or []
    if concerns:
        codes = ", ".join(item.get("question_code") or f"Q{item.get('question_order')}" for item in concerns)
        reasons.append(f"Possible safety concern in an answer: {codes}.")
    if reasons:
        return ReadinessStatus.PARTIALLY_READY, " ".join(reasons)

    return (
        ReadinessStatus.READY,
        "All required competencies meet or exceed threshold; all critical requirements met.",
    )


def below_threshold_dimensions(summary):
    """Canonical dimensions with at least one BELOW_THRESHOLD competency -
    distinct from assessed_dimensions(), which only tells us a dimension
    was touched at all, not whether the candidate actually passed it."""
    dimensions = set()
    for item in summary.below_threshold_competencies or []:
        dimension = _canonical_dimension(item.get("competency_code"), item.get("competency_name"))
        if dimension:
            dimensions.add(dimension)
    return dimensions


def _human_review_pending(summary):
    return summary.status == summary.STATUS_REQUIRES_HUMAN_REVIEW


def _minimum_quality_met(assessment_quality):
    actual_rank = QUALITY_RANK.get(str(assessment_quality or ""), 0)
    required_rank = QUALITY_RANK.get(MINIMUM_CERTIFICATE_QUALITY, 0)
    return actual_rank >= required_rank


def _generate_sequential_id(field_name, prefix):
    year = timezone.now().year
    full_prefix = f"{prefix}-{year}-"
    existing = Certificate.objects.filter(**{f"{field_name}__startswith": full_prefix}).count()
    return f"{full_prefix}{existing + 1:06d}"


def _assign_unique_id(certificate, field_name, prefix):
    if getattr(certificate, field_name):
        return
    for _ in range(_MAX_ID_ATTEMPTS):
        value = _generate_sequential_id(field_name, prefix)
        if not Certificate.objects.filter(**{field_name: value}).exclude(pk=certificate.pk).exists():
            setattr(certificate, field_name, value)
            return
    raise CertificateGenerationError(f"Could not allocate a unique {field_name}")


def _build_qr_data_uri(verification_url):
    import qrcode

    img = qrcode.make(verification_url)
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode()
    return f"data:image/png;base64,{encoded}"


def _candidate_photo_context(candidate, session=None):
    """The certificate photo, preferring verification_photo (the AI-cropped,
    candidate/staff-confirmed face used as the identity verification
    reference - see its docstring in api/candidates/models.py) and falling
    back to profile_photo when absent, exactly as verification_photo's own
    fallback semantics describe. Returns (data_uri, verified).

    "Verified" requires BOTH that the image shown is the verification_photo
    (the field actually used as the matching reference - a profile_photo
    never earns the badge, whatever session state) AND that
    session.identity_verified is actually True. verification_photo alone
    is not enough: it's documented as the REFERENCE image used for
    matching, not proof that a match occurred - a candidate can have one
    on file (e.g. captured at onboarding) with no session ever having
    passed real identity verification against it. The "Verified ID Photo"
    label must reflect that a verification event actually completed for
    THIS photo, not just that a photo is on file."""
    identity_actually_verified = bool(session and session.identity_verified)
    for field, is_reference_photo in (("verification_photo", True), ("profile_photo", False)):
        image_field = getattr(candidate, field)
        if not image_field:
            continue
        try:
            image_field.open("rb")
            content = image_field.read()
        finally:
            image_field.close()
        encoded = base64.b64encode(content).decode()
        verified = is_reference_photo and identity_actually_verified
        return f"data:image/jpeg;base64,{encoded}", verified
    return None, False


def _readiness_gauge_context(evaluation, language):
    """Reuses EvaluationReportService's own readiness classification (the
    same READY/PARTIALLY_READY/NOT_READY judgment already computed for the
    internal evaluation report - see api/reports/services.py) rather than
    re-deriving a second, possibly-inconsistent judgment from the score."""
    from api.reports.services import EvaluationReportService

    if evaluation.session_id and evaluation.session.is_scheduled_interview and getattr(evaluation, 'evaluator_rating', None):
        from .evaluator_rating_services import evaluator_outcome
        _, status = evaluator_outcome(evaluation)
        indicator = {'code': status}
    else:
        readiness_record = EvaluationReadinessRecordService.get_existing(evaluation)
        indicator = EvaluationReportService._resolve_readiness_indicator(evaluation, readiness_record)
    code = indicator["code"] if indicator["code"] in READINESS_GAUGE else "PARTIALLY_READY"
    gauge = READINESS_GAUGE[code]
    label = gauge["label_ar"] if language == "ar" else gauge["label"]
    return {"code": code, "label": label, "position": gauge["position"]}


EVALUATOR_FIELD_LABELS = {
    "safety_awareness": ("Safety Awareness", "الوعي بالسلامة"),
    "hygiene": ("Hygiene & Standards", "النظافة والمعايير"),
    "communication": ("Communication Ability", "مهارات التواصل"),
    "task_execution": ("Practical Task Execution", "تنفيذ المهام العملية"),
}


def _readiness_gaps(evaluation, summary, language):
    """CER-03 / manager decision 4 (20 Oct 2026): a Partially Ready
    certificate states the gaps that need training or supervision. These
    are the same below-pass-mark areas that made the result Partially
    Ready: the evaluator's ratings below 60 on the scheduled path, the
    below-threshold competencies on the AI path."""
    from api.reports.services import EvaluationReportService

    session = evaluation.session
    rating = getattr(evaluation, "evaluator_rating", None)
    if session and session.is_scheduled_interview and rating is not None:
        from .evaluator_rating_services import applicable_score_fields
        index = 1 if language == "ar" else 0
        # SCH-02: a competency the role marks Not Applicable is never a gap.
        return [
            EVALUATOR_FIELD_LABELS[field][index]
            for field in applicable_score_fields(session)
            if getattr(rating, field) is not None and getattr(rating, field) < 60
        ]
    gaps = []
    items = list((summary.below_threshold_competencies if summary else None) or [])
    # OUT-07: a Critical competency with a zero-scored answer is a gap too.
    items += list(((summary.metadata or {}).get("zero_scored_critical_answers") if summary else None) or [])
    # Manager decision, 16 Dec 2026 (Option B): a possible safety concern in
    # an answer is one of the gaps the certificate states.
    items += list(((summary.metadata or {}).get("safety_concern_answers") if summary else None) or [])
    for item in items:
        label = EvaluationReportService._friendly_competency_name(
            item.get("competency_code"), item.get("competency_name"), language=language,
        )
        if label and label not in gaps:
            gaps.append(label)
    return gaps


def _certificate_language(session):
    """The language the candidate actually took the interview in
    (InterviewSession.candidate_language, the same field that drove their
    question narration/STT), not their account's UI language preference -
    the certificate should match what they experienced. Only Arabic has a
    translated template today; every other language falls back to
    English."""
    candidate_language = (session.candidate_language if session else None) or "EN"
    return "ar" if candidate_language.upper() == "AR" else "en"


def _language_context(language):
    if language != "ar":
        return {"language": "en"}
    return {"language": "ar", **arabic_font_context()}


def _evaluator_rating_context(evaluation, language="en"):
    """The evaluator's manual 0-100 ratings on the 5 approved report
    dimensions, if any have been submitted (see EvaluatorRating in
    models.py). Scheduled eligibility separately requires complete final
    ratings; this helper only controls display. Behavioral Indicators is surfaced only as a
    Risk Level (High/Medium/Low), per Report Specification Section 4 - see
    behavioral_risk_level(). psych_professional is deliberately omitted -
    see EvaluatorRating's docstring."""
    rating = getattr(evaluation, "evaluator_rating", None)
    if rating is None:
        return None
    from .evaluator_rating_services import (
        behavioral_risk_level, calculate_response_consistency, not_applicable_score_fields,
    )

    risk_level = behavioral_risk_level(rating.behavior_integrity)
    if language == "ar":
        risk_level = BEHAVIORAL_RISK_LEVEL_AR.get(risk_level, risk_level)
    # SCH-02: a Not Applicable competency shows as N/A, even on an older
    # rating that stored a value for it.
    excluded = not_applicable_score_fields(evaluation.session if evaluation.session_id else None)

    def shown(field):
        return None if field in excluded else getattr(rating, field)

    return {
        "safety_awareness": shown("safety_awareness"),
        "hygiene": shown("hygiene"),
        "communication": shown("communication"),
        "task_execution": shown("task_execution"),
        "behavioral_risk_level": risk_level,
        "consistency": calculate_response_consistency(evaluation, fallback_rating=rating),
    }


def _role_profile_version(session, language="en"):
    """Same version string the internal evaluation report uses (role code
    + question set version) - see EvaluationReportService._derive_role_profile_version.
    On an Arabic certificate, the role_code segment (e.g. "RESTAURANT_STAFF")
    is swapped for its Arabic name via ROLE_NAME_AR, same as role_name
    elsewhere on this document - the version suffix stays as-is, it's a
    plain number, not English text."""
    from api.reports.services import EvaluationReportService

    if session is None:
        return "N/A"
    version_string = EvaluationReportService._derive_role_profile_version(session)
    if language == "ar" and session.role_code in ROLE_NAME_AR:
        version = session.question_set_version or "1.0"
        return f"{ROLE_NAME_AR[session.role_code]} - {version}"
    return version_string


def certificate_eligibility(evaluation, summary):
    """Certificate issuance decision (rulebook CER-01 to CER-03), per the
    MeritLense flow:
    Assessment -> Verification/Completion Checks -> Assessment Logic ->
    Readiness Level -> Report -> Certificate Decision.

    Readiness labels and AI readiness/role-threshold rules do not decide
    certificate eligibility. The existing non-readiness safeguards remain.
    Incomplete assessment or failed/missing identity verification ->
    not eligible regardless of readiness (Preliminary/Incomplete Report
    only) - a certificate must never be issued on data that isn't both
    real and complete.

    Returns (eligible: bool, reason: str) - reason is one of "READY",
    "PARTIALLY_READY" (both eligible), or "NOT_READY", "INCOMPLETE",
    "VERIFICATION_FAILED" (not eligible), for audit logging.
    """
    from api.core.constants import InterviewEvaluationTier
    from api.reports.services import EvaluationReportService

    # Governance: certificates are restricted to Full Assessments (21
    # questions). A Screening (7 questions) never issues one, whatever the
    # account type or package - checked here so no caller can bypass it.
    if evaluation.evaluation_tier != InterviewEvaluationTier.FULL:
        return False, "SCREENING_NO_CERTIFICATE"
    if not evaluation.certificate_enabled:
        return False, "CERTIFICATE_DISABLED"
    # Release safeguard: nothing is certified while awaiting human review.
    if evaluation.is_held_for_review:
        return False, "HUMAN_REVIEW_PENDING"
    session = evaluation.session
    if session and session.is_scheduled_interview:
        # Final evaluator inputs are this method's evidence. Requiring an
        # AI scoring summary would prevent every ratings-only assessment
        # from issuing a certificate.
        rating = getattr(evaluation, 'evaluator_rating', None)
        if rating is None:
            return False, 'EVALUATOR_RATING_PENDING'
        if not session.identity_verified:
            return False, 'VERIFICATION_FAILED'
        if evaluation.status != 'COMPLETED' or session.status != 'COMPLETED':
            return False, 'COMPLETION_UNVERIFIED'
        consent = session.candidate_consent_agreement
        if not consent or consent.status != 'SIGNED':
            return False, 'CONSENT_REQUIRED'
        from .evaluator_rating_services import _rating_values, applicable_score_fields, evaluator_outcome
        values = _rating_values(rating)
        # SCH-02: only the role's applicable competencies must be rated.
        required_fields = (*applicable_score_fields(session), 'behavior_integrity')
        if any(values[field] is None for field in required_fields):
            return False, 'INCOMPLETE'
        if any(not 0 <= values[field] <= 100 for field in required_fields):
            return False, 'INCOMPLETE'
        outcome = evaluator_outcome(evaluation, rating)[1]
        # CER-02: Not Ready never receives a certificate that represents readiness.
        if outcome == 'NOT_READY':
            return False, 'NOT_READY'
        return True, outcome
    # AI completeness and quality remain summary-derived safeguards. If no
    # summary exists, an AI assessment cannot pass those existing checks.
    if summary is None:
        return False, "SUMMARY_REQUIRED"
    review_approved = evaluation.review_status == evaluation.REVIEW_APPROVED
    readiness_record = EvaluationReadinessRecordService.get_existing(evaluation)
    indicator = EvaluationReportService._resolve_readiness_indicator(evaluation, readiness_record)

    assessment_completeness = EvaluationReportService._derive_assessment_completeness(summary)
    response_results = list(
        evaluation.response_results.select_related("response").only(
            "requires_human_review",
            "response__stt_confidence",
        )
    )
    human_review_flags = EvaluationReportService._build_human_review_flags(
        evaluation=evaluation,
        summary=summary,
        response_results=response_results,
        competency_results=[],
    )
    assessment_quality = EvaluationReportService._derive_assessment_quality(
        session=evaluation.session,
        summary=summary,
        human_review_flags=human_review_flags,
        response_evidence_summary=EvaluationReportService._build_response_evidence(response_results),
    )
    covered_dimensions = assessed_dimensions(summary)
    session = evaluation.session
    identity_verified = bool(session and session.identity_verified)
    completion_verified = bool(evaluation.status == "COMPLETED" and session and session.status == "COMPLETED")

    consent_agreement = session.candidate_consent_agreement if session else None

    if not identity_verified:
        return False, "VERIFICATION_FAILED"
    if not completion_verified:
        return False, "COMPLETION_UNVERIFIED"
    if not (consent_agreement and consent_agreement.status == "SIGNED"):
        return False, "CONSENT_REQUIRED"
    if assessment_completeness < 100:
        return False, "INCOMPLETE"
    if not _minimum_quality_met(assessment_quality):
        return False, "QUALITY_BELOW_THRESHOLD"
    scheduled_evaluator_path = bool(session and session.is_scheduled_interview)
    if not scheduled_evaluator_path:
        role_code = session.role_code if session else None
        role_competency_result = evaluate_role_competency_readiness(summary, role_code)
        if role_competency_result is not None:
            readiness, _reason = role_competency_result
            if readiness == ReadinessStatus.INCOMPLETE:
                return False, "INCOMPLETE"
            if readiness == ReadinessStatus.NOT_READY:
                return False, "REQUIRED_COMPETENCY_BELOW_THRESHOLD"
        else:
            if len(covered_dimensions) < minimum_required_dimensions_for_role(role_code):
                return False, "INSUFFICIENT_COMPETENCY_COVERAGE"
            failed_required_dimensions = below_threshold_dimensions(summary) & set(required_dimensions_for_role(role_code))
            if failed_required_dimensions:
                return False, "REQUIRED_COMPETENCY_BELOW_THRESHOLD"
    # Manager decision, 16 Dec 2026 (Option B): AI-Assisted Assessment is
    # fully automatic. Its result and certificate are decided by the Rule
    # Engine and the certificate rules alone - an AI note (an unsure
    # reading, a possible safety concern) or a missed required point never
    # waits for a person. A safety concern caps the result at Partially
    # Ready and is stated as a gap; a critical failure is Not Ready. An
    # item with no usable answer leaves the evidence incomplete, as an
    # unanswered question does. (Scheduled evaluations return above and are
    # unchanged.)
    if any(f.get("flag_type") == "incomplete_response" for f in human_review_flags):
        return False, "INCOMPLETE"
    # A Not Ready result is never certified, so that is the reason given -
    # not a pending review that cannot change it (sample-report review,
    # 15 Dec 2026: an unsafe answer read "awaiting human review").
    if not scheduled_evaluator_path and indicator["code"] == "NOT_READY":
        return False, "NOT_READY"
    if not review_approved and _human_review_pending(summary):
        # Only a summary scored before this decision can still carry the
        # engine's old review status.
        return False, "HUMAN_REVIEW_PENDING"
    if session and session.is_scheduled_interview and getattr(evaluation, "evaluator_rating", None) is None:
        return False, "EVALUATOR_RATING_PENDING"
    # CER-01 / OUT-05: Insufficient Evidence never receives a certificate
    # (full-system review, 14 Dec 2026: a session ended with questions
    # unanswered was certified "Partially Ready").
    if summary.status == summary.STATUS_PARTIALLY_EVALUATED or indicator["code"] == "INCOMPLETE":
        return False, "INCOMPLETE"
    return True, indicator["code"]


def generate_certificate(evaluation, summary, test_document=False, keep_verification_id=False):
    """Builds (or regenerates) the Certificate + PDF for `evaluation`,
    given its just-computed SessionEvaluationSummary. This is a
    presentable completion certificate, not the internal evaluation
    report - it states a real readiness classification (from the same
    rule engine as the internal report), but none of the raw score,
    per-competency/per-layer breakdown, or identity-check data that
    belongs in that separate, more detailed report instead.

    Returns None (and marks the evaluation NOT_ISSUED) without producing
    a PDF when the candidate isn't eligible per certificate_eligibility -
    the internal report is generated independently of this and is not
    gated the same way, since a Not Ready/incomplete candidate still gets
    a report (with a training/re-assessment recommendation), just no
    certificate."""
    from api.core.constants import CertificateStatus

    eligible, reason = certificate_eligibility(evaluation, summary)
    if not eligible:
        _revoke_existing_certificate(evaluation, reason)
        return None

    from weasyprint import HTML

    certificate, created = Certificate.objects.get_or_create(
        evaluation=evaluation,
        defaults={"candidate": evaluation.candidate},
    )
    # A previously issued PDF is kept in storage (a new file name is used)
    # and its reference is preserved by any re-scoring snapshot.
    certificate.is_test_document = certificate.is_test_document or bool(test_document)
    # CER-04: a re-issued certificate gets a new QR verification id. The
    # earlier one is retired (recorded once the new PDF is saved), so a copy
    # of the earlier PDF verifies as Superseded, with that PDF's own hash,
    # instead of Valid.
    # keep_verification_id: a template-only re-issue (regenerate_certificate
    # command - same result, refreshed layout) keeps the QR code, so copies
    # already given to the candidate still verify as Valid.
    retired = None
    if not created and certificate.pdf_file and not keep_verification_id:
        retired = {
            "verification_id": certificate.verification_id,
            "pdf_hash": certificate.pdf_hash, "issued_at": certificate.issued_at,
        }
        certificate.verification_id = uuid.uuid4()
    _assign_unique_id(certificate, "certificate_id", "ML")
    _assign_unique_id(certificate, "assessment_id", "ASM")

    now = timezone.now()
    certificate.issued_at = certificate.issued_at or now
    # This certificate does not expire - cleared explicitly so regenerating
    # an older certificate (created before this policy) drops any
    # previously-set expiry rather than leaving it stale.
    certificate.expires_at = None

    session = evaluation.session
    language = _certificate_language(session)
    verification_url = f"{settings.FRONTEND_URL}/{language}/verify-certificate?id={certificate.verification_id}"
    readiness = _readiness_gauge_context(evaluation, language)
    candidate_photo_data_uri, candidate_photo_verified = _candidate_photo_context(evaluation.candidate, session)

    context = {
        "logo_icon_data_uri": _icon_data_uri(),
        "certificate_id": certificate.certificate_id,
        "candidate_name": evaluation.candidate.get_full_name().title(),
        "role_name": _localized_role_name(session, evaluation.candidate, language),
        "role_profile_version": _role_profile_version(session, language),
        "candidate_photo_data_uri": candidate_photo_data_uri,
        "candidate_photo_verified": candidate_photo_verified,
        "readiness_label": readiness["label"],
        "readiness_position": readiness["position"],
        "partially_ready": readiness["code"] == "PARTIALLY_READY",
        "readiness_gaps": (
            _readiness_gaps(evaluation, summary, language) if readiness["code"] == "PARTIALLY_READY" else []
        ),
        "issue_date": certificate.issued_at.strftime("%Y-%m-%d"),
        "assessment_date": (evaluation.completed_at or now).strftime("%Y-%m-%d"),
        "assessment_id": certificate.assessment_id,
        "system_version": READINESS_FRAMEWORK_VERSION,
        "verification_url": verification_url,
        "qr_data_uri": _build_qr_data_uri(verification_url),
        "generated_at": now.strftime("%Y-%m-%d %H:%M UTC"),
        "evaluator_rating": _evaluator_rating_context(evaluation, language),
        "test_document": certificate.is_test_document,
        **_language_context(language),
    }

    template_name = "evaluations/certificate_ar.html" if language == "ar" else "evaluations/certificate.html"
    html_string = render_to_string(template_name, context)
    pdf_bytes = HTML(string=html_string).write_pdf()

    filename = f"{certificate.certificate_id}.pdf"
    certificate.pdf_file.save(filename, ContentFile(pdf_bytes), save=False)
    certificate.pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
    with transaction.atomic():
        certificate.save()
        if retired is not None:
            from api.evaluations.models import RetiredCertificateVerification

            RetiredCertificateVerification.objects.create(certificate=certificate, **retired)

    evaluation.certificate_status = CertificateStatus.ISSUED
    evaluation.certificate_issued_at = certificate.issued_at
    evaluation.save(update_fields=["certificate_status", "certificate_issued_at"])

    _supersede_previous_certificates(evaluation)

    if created:
        from api.audit.services import AuditLogService
        from api.core.constants import AuditLogAction, AuditLogCategory

        AuditLogService.log_system(
            action=AuditLogAction.CERTIFICATE_ISSUED,
            category=AuditLogCategory.EVALUATION,
            description=f"Certificate {certificate.certificate_id} issued for evaluation {evaluation.id}",
            resource=certificate,
            data={"certificate_id": certificate.certificate_id, "candidate_id": str(evaluation.candidate_id)},
        )

    return certificate


def _supersede_previous_certificates(evaluation):
    """A retake of the same role produces a new Evaluation (and its own
    Certificate, since Certificate is one-to-one with Evaluation) rather
    than reusing the old one. The older certificate wasn't invalidated for
    cause - that's REVOKED - it was simply replaced by a newer credential
    for the same candidate+role, so it must read as SUPERSEDED instead of
    staying (incorrectly) VALID forever. Mirrors
    EvaluationReportService._mark_previous_reports_stale's pattern, just
    across sibling evaluations instead of across regenerations of one."""
    from api.core.constants import CertificateStatus
    from api.evaluations.models import Evaluation

    siblings = Evaluation.objects.filter(
        candidate_id=evaluation.candidate_id,
        candidate_job_role=evaluation.candidate_job_role,
        certificate_status=CertificateStatus.ISSUED,
    ).exclude(pk=evaluation.pk).select_related("certificate")

    for sibling in siblings:
        sibling.certificate_status = CertificateStatus.SUPERSEDED
        sibling.save(update_fields=["certificate_status"])

        certificate = getattr(sibling, "certificate", None)
        if certificate is None:
            continue

        from api.audit.services import AuditLogService
        from api.core.constants import AuditLogAction, AuditLogCategory

        AuditLogService.log_system(
            action=AuditLogAction.CERTIFICATE_SUPERSEDED,
            category=AuditLogCategory.EVALUATION,
            description=(
                f"Certificate {certificate.certificate_id} superseded by a newer certificate "
                f"for the same candidate/role (evaluation {evaluation.id})"
            ),
            resource=certificate,
            data={
                "superseded_certificate_id": certificate.certificate_id,
                "superseding_evaluation_id": evaluation.id,
                "candidate_id": str(evaluation.candidate_id),
            },
        )
