from decimal import Decimal, ROUND_HALF_UP

from django.utils import timezone
from django.db import transaction

from api.core.constants import CertificateStatus

from .certificate_services import generate_certificate
from .models import EvaluatorRating, EvaluatorRatingCorrection, EvaluatorRatingDraft


SCORE_FIELDS = ("safety_awareness", "hygiene", "communication", "task_execution")
# Every competency on the scheduled scorecard, in display order. Behavioral
# Indicators is rated but not averaged (SCH-06).
SCORECARD_FIELDS = ("safety_awareness", "hygiene", "communication", "task_execution", "behavior_integrity")
_DIMENSION_FIELDS = {
    "SAFETY": "safety_awareness",
    "HYGIENE": "hygiene",
    "COMMUNICATION": "communication",
    "PRACTICAL_TASKS": "task_execution",
    "BEHAVIORAL": "behavior_integrity",
}


def scorecard_field_for(*values):
    """The scorecard competency a question's skill or competency belongs to."""
    from .certificate_services import _canonical_dimension

    return _DIMENSION_FIELDS.get(_canonical_dimension(*values))


def not_applicable_score_fields(session):
    """The averaged scorecard fields the session's role profile marks Not
    Applicable (e.g. Hygiene for a Driver). The evaluator does not rate
    them and they never count towards the outcome, the report or the
    certificate gaps (full-system review SCH-02, Dec 2026). Sessions
    without a role profile (pre-GOV2.0 banks) rate every field."""
    if session is None:
        return frozenset()
    from .certificate_services import role_dimension_criticality

    marking = role_dimension_criticality(
        getattr(session, "role_code", "") or "", getattr(session, "question_set_version", "") or "",
    )
    if not marking:
        return frozenset()
    return frozenset(
        field for dimension, field in _DIMENSION_FIELDS.items()
        if field in SCORE_FIELDS and marking.get(dimension) == "NOT_APPLICABLE"
    )


def applicable_score_fields(session):
    """SCORE_FIELDS without the role's Not Applicable ones, in order."""
    excluded = not_applicable_score_fields(session)
    return tuple(field for field in SCORE_FIELDS if field not in excluded)


def calculate_evaluator_outcome(ratings, not_applicable=frozenset()):
    """Apply the evaluator-approved equal average and readiness bands over
    the role's applicable fields (SCH-02: a Not Applicable competency is
    left out of the average, not counted as a rating).

    Boundaries per rulebook OUT-01. A confirmed critical safety failure
    (OUT-04, management decision B of 20 Oct 2026) is Not Ready whatever the
    average. Open: behavior_integrity is excluded from the average (SCH-06)."""
    values = [Decimal(str(ratings[field])) for field in SCORE_FIELDS if field not in not_applicable]
    score = (sum(values, Decimal("0")) / Decimal(len(values))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    if ratings.get("critical_safety_failure"):
        readiness = "NOT_READY"
    elif score < Decimal("40"):
        readiness = "NOT_READY"
    elif score < Decimal("60"):
        readiness = "PARTIALLY_READY"
    else:
        readiness = "READY"
    return score, readiness


def _rating_values(rating):
    return {
        "safety_awareness": rating.safety_awareness,
        "hygiene": rating.hygiene,
        "communication": rating.communication,
        "task_execution": rating.task_execution,
        "behavior_integrity": rating.behavior_integrity,
        "comments": rating.comments,
        "critical_safety_failure": rating.critical_safety_failure,
        "critical_safety_failure_note": rating.critical_safety_failure_note,
        "competency_notes": rating.competency_notes or {},
        "competency_evidence": rating.competency_evidence or {},
    }


def evaluator_outcome(evaluation, rating=None):
    """(score, readiness) of a scheduled evaluation's rating, averaging only
    the role's applicable fields. A missing rating on an applicable field
    (only possible on ratings saved before Hygiene/Communication existed)
    counts as 0, as the report has always shown it."""
    rating = rating if rating is not None else evaluation.evaluator_rating
    excluded = not_applicable_score_fields(getattr(evaluation, "session", None))
    values = _rating_values(rating)
    for field in SCORE_FIELDS:
        if field not in excluded and values[field] is None:
            values[field] = 0
    return calculate_evaluator_outcome(values, not_applicable=excluded)


def clean_not_applicable_ratings(session, ratings):
    """Drop what an evaluator may not rate for this role: a Not Applicable
    field is stored empty, with no note or evidence."""
    excluded = not_applicable_score_fields(session)
    if not excluded:
        return ratings
    cleaned = dict(ratings)
    for field in excluded:
        cleaned[field] = None
        for key in ("competency_notes", "competency_evidence"):
            if isinstance(cleaned.get(key), dict):
                cleaned[key] = {name: value for name, value in cleaned[key].items() if name != field}
    return cleaned


def _apply_evaluator_outcome(evaluation, rating):
    score, readiness = evaluator_outcome(evaluation, rating)
    evaluation.score = score
    evaluation.readiness_status = readiness
    evaluation.readiness_override_applied = bool(rating.critical_safety_failure)
    evaluation.readiness_override_reason = (
        f"Evaluator confirmed a critical safety failure: {rating.critical_safety_failure_note}"
        if rating.critical_safety_failure else ""
    )
    evaluation.save(update_fields=[
        "score", "readiness_status", "readiness_override_applied",
        "readiness_override_reason", "updated_at",
    ])
    return score, readiness


def _consistency_from_percentages(percentages):
    mean = sum(percentages, Decimal("0")) / Decimal(len(percentages))
    variance = sum(((value - mean) ** 2 for value in percentages), Decimal("0")) / Decimal(len(percentages))
    score = max(Decimal("0"), Decimal("100") - variance.sqrt())
    return int(score.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def calculate_response_consistency(evaluation, *, fallback_rating=None):
    """Return a 0-100 consistency score calculated from rule-engine results.

    Consistency is deliberately not a question pool and is never supplied by
    an evaluator.  A candidate who performs at the same level from response
    to response scores 100; variation lowers the score by the population
    standard deviation of the effective response percentages.  When the rule
    engine has at least two usable response results those are authoritative.
    Historical live calls did not persist their transcripts, so for those
    records use dispersion across the five evaluator-assessed approved
    dimensions rather than presenting a fabricated zero.
    """
    percentages = []
    for result in evaluation.response_results.only("score", "max_score", "metadata"):
        max_score = Decimal(str(result.max_score))
        if max_score <= 0:
            continue
        effective_score = Decimal(str((result.metadata or {}).get("effective_score", result.score)))
        percentage = max(Decimal("0"), min(Decimal("100"), effective_score * Decimal("100") / max_score))
        percentages.append(percentage)

    if len(percentages) >= 2:
        return _consistency_from_percentages(percentages)

    if fallback_rating is not None:
        # hygiene/communication are None on any rating submitted before
        # those dimensions were added (see EvaluatorRating's docstring) -
        # skip rather than crash on Decimal(str(None)).
        # A Not Applicable field (SCH-02) is not part of the candidate's
        # performance, even on older ratings that stored a value for it.
        excluded = not_applicable_score_fields(getattr(evaluation, "session", None))
        fallback_values = [
            getattr(fallback_rating, field)
            for field in ("safety_awareness", "hygiene", "communication", "behavior_integrity", "task_execution")
            if field not in excluded
        ]
        fallback_percentages = [Decimal(str(value)) for value in fallback_values if value is not None]
        if len(fallback_percentages) >= 2:
            return _consistency_from_percentages(fallback_percentages)

    return 0


# Mirrors EvaluationReportService._risk_block's own thresholds (see
# api/reports/services.py) - a score below 40 is High risk, up to 70 is
# Medium, above that is Low - so the evaluator-entered Behavioral
# Indicators rating buckets the same way the AI-led competency risk
# indicators already do, rather than inventing a second scale.
def behavioral_risk_level(behavior_integrity_score):
    """Per Report Specification Section 4: Behavioral Indicators is shown
    as an evidence-based Risk Indicator (High/Medium/Low), never as a raw
    0-100 score, on any candidate/employer-facing surface (certificate,
    report). The raw score itself is still stored and used in scoring -
    this only controls how it's presented."""
    if behavior_integrity_score is None:
        return "Not Assessed"
    if behavior_integrity_score < 40:
        return "High"
    if behavior_integrity_score <= 70:
        return "Medium"
    return "Low"


def _complete_scheduled_assessment(evaluation, *, actor):
    session = evaluation.session
    if evaluation.status == 'CANCELLED' or session.status in ('CANCELLED', 'EXPIRED', 'FAILED'):
        raise ValueError('A cancelled, expired or failed assessment cannot be finalized with ratings.')
    was_completed = evaluation.status == 'COMPLETED' and session.status == 'COMPLETED'
    now = timezone.now()
    session.status = 'COMPLETED'
    session.ended_at = session.ended_at or now
    session.save(update_fields=['status', 'ended_at', 'updated_at'])
    if evaluation.status != 'COMPLETED':
        evaluation.complete()
    if not was_completed:
        from api.audit.services import AuditLogService
        from api.core.constants import AuditLogAction, AuditLogCategory
        AuditLogService.log(
            user=actor, action=AuditLogAction.EVALUATION_COMPLETED,
            category=AuditLogCategory.EVALUATION, resource=evaluation,
            description='Scheduled assessment completed from final evaluator submission.',
            data={'evaluation_id': str(evaluation.public_id), 'source': 'EVALUATOR_ASSESSMENT'},
        )


@transaction.atomic
def finalize_scheduled_assessment(evaluation, *, actor, regenerate=False):
    """Idempotent completion and eligibility-checked certificate recovery."""
    if not evaluation.session_id or not evaluation.session.is_scheduled_interview:
        raise ValueError('Only scheduled evaluator-led assessments can be finalized here.')
    rating = getattr(evaluation, 'evaluator_rating', None)
    if rating is None:
        raise ValueError('Final evaluator ratings are required.')
    excluded = not_applicable_score_fields(evaluation.session)
    if any(value is None for key, value in _rating_values(rating).items() if key != 'comments' and key not in excluded):
        raise ValueError('Complete evaluator ratings are required before finalizing the assessment.')
    _complete_scheduled_assessment(evaluation, actor=actor)
    _apply_evaluator_outcome(evaluation, rating)
    if not evaluation.reports.filter(report_status='ACTIVE').exists():
        from api.reports.services import EvaluationReportService
        EvaluationReportService.generate_evaluator_report(evaluation=evaluation, actor=actor)
    if regenerate or evaluation.certificate_status != CertificateStatus.ISSUED:
        summary = evaluation.session_summaries.select_related('rule_set').first()
        generate_certificate(evaluation, summary)
    return evaluation


def _check_evidence_belongs(evaluation, evidence):
    segment_ids = {item for items in evidence.values() for item in items}
    if not segment_ids:
        return
    from api.live_calls.models import LiveCallSegment

    known = set(
        str(value) for value in LiveCallSegment.objects.filter(
            call__interview_session_id=evaluation.session_id, segment_id__in=segment_ids,
        ).values_list("segment_id", flat=True)
    )
    if segment_ids - known:
        raise ValueError("Evidence must be conversation entries from this assessment's interview.")


def save_scorecard_draft(evaluation, *, data, actor):
    """SCH-07 draft editing. Refused once the rating is final."""
    if EvaluatorRating.objects.filter(evaluation=evaluation).exists():
        raise ValueError("The evaluator rating is final. An authorized correction is required to change it.")
    draft, _ = EvaluatorRatingDraft.objects.update_or_create(
        evaluation=evaluation, defaults={"data": data, "updated_by": actor},
    )
    return draft


@transaction.atomic
def submit_evaluator_rating(evaluation, *, ratings, actor):
    """Store a single final rating. Any later change must use correction flow.

    Rulebook SCH-07 (lock on submit; the draft is removed). Evidence links
    must be turns of this assessment's own live call (SCH-02). Not built
    yet: a check that the call took place."""
    if EvaluatorRating.objects.filter(evaluation=evaluation).exists():
        raise ValueError("The evaluator rating is final. An authorized correction is required to change it.")
    ratings = clean_not_applicable_ratings(evaluation.session if evaluation.session_id else None, ratings)
    _check_evidence_belongs(evaluation, ratings.get("competency_evidence") or {})
    EvaluatorRatingDraft.objects.filter(evaluation=evaluation).delete()
    rating = EvaluatorRating.objects.create(
        evaluation=evaluation,
        **ratings,
        rated_by=actor,
        rated_at=timezone.now(),
    )
    scheduled = bool(evaluation.session_id and evaluation.session.is_scheduled_interview)
    if scheduled:
        _complete_scheduled_assessment(evaluation, actor=actor)
        _apply_evaluator_outcome(evaluation, rating)
        from api.reports.services import EvaluationReportService
        EvaluationReportService.generate_evaluator_report(evaluation=evaluation, actor=actor)
        finalize_scheduled_assessment(evaluation, actor=actor, regenerate=True)
    elif evaluation.certificate_status == CertificateStatus.ISSUED:
        summary = evaluation.session_summaries.select_related("rule_set").first()
        if summary is not None:
            generate_certificate(evaluation, summary)
    return rating, True


@transaction.atomic
def correct_evaluator_rating(evaluation, *, ratings, reason, actor):
    """Authorized correction with immutable before/after audit data."""
    rating = EvaluatorRating.objects.get(evaluation=evaluation)
    ratings = clean_not_applicable_ratings(evaluation.session if evaluation.session_id else None, ratings)
    _check_evidence_belongs(evaluation, ratings.get("competency_evidence") or {})
    previous_values = _rating_values(rating)
    corrected_values = {**previous_values, **ratings}
    EvaluatorRatingCorrection.objects.create(
        evaluation=evaluation,
        rating=rating,
        previous_values=previous_values,
        corrected_values=corrected_values,
        reason=reason.strip(),
        corrected_by=actor,
    )
    EvaluatorRating.objects.filter(pk=rating.pk).update(
        **ratings,
        rated_by=actor,
        rated_at=timezone.now(),
        updated_at=timezone.now(),
    )
    rating.refresh_from_db()
    # The caller's evaluation may carry the pre-correction rating already
    # loaded (the API view selects it with the evaluation); the report and
    # finalize steps below read evaluation.evaluator_rating, so point it at
    # the corrected row. Without this the old values were re-applied and the
    # correction never took effect (full-system review SCH-01, 14 Dec 2026).
    evaluation.evaluator_rating = rating
    scheduled = bool(evaluation.session_id and evaluation.session.is_scheduled_interview)
    if scheduled:
        _complete_scheduled_assessment(evaluation, actor=actor)
        _apply_evaluator_outcome(evaluation, rating)
        from api.reports.services import EvaluationReportService
        EvaluationReportService.generate_evaluator_report(evaluation=evaluation, actor=actor)
        finalize_scheduled_assessment(evaluation, actor=actor, regenerate=True)

    elif evaluation.certificate_status == CertificateStatus.ISSUED:
        summary = evaluation.session_summaries.select_related("rule_set").first()
        if summary is not None:
            try:
                generate_certificate(evaluation, summary)
            except Exception:
                pass
    return rating
