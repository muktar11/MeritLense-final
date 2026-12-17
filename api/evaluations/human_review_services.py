"""Audited human review for exceptional cases and individually held results.

Routine scoring and quality flags do not delay release. Existing held results
remain held until a reviewer records an audited decision; certificate
eligibility continues to apply its independent evidence and safety checks.
"""
from django.db import transaction
from django.utils import timezone

from api.audit.services import AuditLogService
from api.core.constants import AuditLogAction, AuditLogCategory, ReadinessStatus, Roles

REVIEWER_ROLES = (Roles.ADMIN, Roles.SUPERADMIN)
REVIEW_DECISIONS = (
    ReadinessStatus.READY,
    ReadinessStatus.PARTIALLY_READY,
    ReadinessStatus.NOT_READY,
    ReadinessStatus.INCOMPLETE,
)


class HumanReviewError(Exception):
    pass


def can_see_held_results(user):
    return bool(user and getattr(user, "is_authenticated", False) and getattr(user, "role", None) in REVIEWER_ROLES)


def is_hidden_from(evaluation, user):
    return bool(evaluation is not None and evaluation.is_held_for_review and not can_see_held_results(user))


REVIEW_APPROVED = "APPROVED"  # Evaluation.REVIEW_APPROVED; this module imports models lazily
REVIEW_RECORD_NOT_REVIEWED = "NOT_REVIEWED"
REVIEW_RECORD_REVIEWED = "REVIEWED"


def review_record(evaluation, language="en"):
    """Whether a person actually reviewed this result, in the wording the
    manager approved under HR-02 (15 Dec 2026):

    - "Reviewed by [name] on [date]." when somebody did: the admin reviewer
      who released a held result, or, in a scheduled evaluation, the
      evaluator who rated it (that rating is the human review).

    Manager review of the AI-Led sample reports, 17 Dec 2026 (Option B): an
    AI-Led Assessment result carries no Human Review wording. Its row is
    labelled "Result Processing" and reads "Fully automatic AI-Led
    Assessment result."; only a scheduled evaluation keeps the Human Review
    label.

    Only an actual human act counts; an AI or scoring note never does."""
    ar = language == "ar"
    name, when, fallback = "", None, ("مراجع" if ar else "a reviewer")
    scheduled = bool(
        evaluation is not None and getattr(evaluation, "session_id", None) and evaluation.session.is_scheduled_interview
    )
    if (
        evaluation is not None
        and getattr(evaluation, "review_status", None) == REVIEW_APPROVED
        and getattr(evaluation, "reviewed_at", None)
    ):
        reviewer = evaluation.reviewed_by
        name = reviewer.get_full_name().strip() if reviewer else ""
        when = evaluation.reviewed_at
    elif scheduled:
        rating = getattr(evaluation, "evaluator_rating", None)
        fallback = "المقيّم" if ar else "the evaluator"
        if rating is not None and rating.rated_at:
            name = rating.rated_by.get_full_name().strip() if rating.rated_by else ""
            when = rating.rated_at
    return review_record_for(name or (fallback if when else ""), when, language, automatic=not scheduled)


def review_record_for(name, when, language="en", automatic=False):
    """The HR-02 review line for a reviewer name and a review date or
    datetime (None when nobody reviewed the result). `automatic`: the
    result comes from an AI-Led Assessment (Option B), whose row is labelled
    Result Processing, never Human Review."""
    ar = language == "ar"
    if automatic:
        label = "معالجة النتيجة" if ar else "Result Processing"
    else:
        label = "المراجعة البشرية" if ar else "Human Review"
    if not when:
        if automatic:
            display = (
                "نتيجة تقييم آلي بالكامل يقوده الذكاء الاصطناعي." if ar
                else "Fully automatic AI-Led Assessment result."
            )
        else:
            display = "بانتظار تقييم المقيّم." if ar else "Awaiting the evaluator's rating."
        return {
            "code": REVIEW_RECORD_NOT_REVIEWED,
            "label": label,
            "display": display,
            "reviewer_name": "",
            "reviewed_on": "",
        }
    if isinstance(when, str):
        on = when[:10]
    elif hasattr(when, "hour"):
        on = (timezone.localtime(when) if timezone.is_aware(when) else when).date().isoformat()
    else:
        on = when.isoformat()
    name = (name or "").strip() or ("المقيّم" if ar else "the evaluator")
    if automatic:
        # An administrator released an individually held AI-Led result.
        display = f"اعتمدها {name} بتاريخ {on}." if ar else f"Released by {name} on {on}."
    else:
        display = f"راجعها {name} بتاريخ {on}." if ar else f"Reviewed by {name} on {on}."
    return {
        "code": REVIEW_RECORD_REVIEWED,
        "label": label,
        "display": display,
        "reviewer_name": name,
        "reviewed_on": on,
    }


class HumanReviewService:
    @classmethod
    def review_reasons(cls, evaluation, summary):
        # A valid scored outcome (including Not Ready and safety failures) is
        # released under the approved scoring rules. Unreliable/missing
        # evidence is represented as incomplete by the scoring service.
        # Exceptional incidents must be held explicitly by their incident
        # workflow; these routine scoring flags do not create a hold.
        return []

    @classmethod
    def _critical_question_reasons(cls, evaluation):
        """Legacy explanation helper retained for review history tooling.

        A critical failure is scored and disclosed under its approved rule;
        it does not hold the overall result."""
        from api.interviews.models import QuestionBankVersion

        session = getattr(evaluation, "session", None)
        version = getattr(session, "question_set_version", "")
        if not version or not QuestionBankVersion.objects.filter(version=version).exists():
            return []
        if evaluation.readiness_status not in (ReadinessStatus.READY, ReadinessStatus.PARTIALLY_READY):
            return []
        failed = sorted(
            result.question.question_template.question_code
            for result in evaluation.response_results.select_related("question__question_template")
            if result.question.question_template_id
            and result.question.question_template.critical_question
            and result.score == 0
        )
        if not failed:
            return []
        return [f"Critical question scored 0 ({', '.join(failed)}); not released on the overall result alone."]

    @classmethod
    def flag_after_scoring(cls, evaluation, summary):
        """Routine QA never delays result release; existing holds are intact."""
        return evaluation

    # Kept for compatibility with callers that inspect policy categories.
    HOLDING_REPORT_FLAGS = {"critical_failure", "low_confidence_interpretation", "transcript_issue", "translation_issue"}

    @classmethod
    def flag_from_report(cls, evaluation, report):
        """Report findings remain visible with the report; only an explicit
        exceptional-delivery incident workflow may block delivery."""
        return evaluation

    @classmethod
    def _hold(cls, evaluation, reasons):
        from api.evaluations.models import Evaluation

        merged = list(dict.fromkeys(list(evaluation.review_reasons or []) + list(reasons)))
        newly_held = evaluation.review_status != Evaluation.REVIEW_REQUIRED
        evaluation.review_status = Evaluation.REVIEW_REQUIRED
        evaluation.review_reasons = merged
        evaluation.save(update_fields=["review_status", "review_reasons", "updated_at"])
        if newly_held:
            AuditLogService.log_system(
                action=AuditLogAction.AI_PROCESSING_REQUIRES_HUMAN_REVIEW,
                category=AuditLogCategory.EVALUATION,
                description=f"Evaluation {evaluation.public_id} held for human review before release.",
                resource=evaluation,
                data={"evaluation_id": str(evaluation.public_id), "reasons": merged},
            )

    @classmethod
    @transaction.atomic
    def approve(cls, *, evaluation, reviewer, decision, notes):
        """Record the reviewer's readiness decision and release the result.
        The reviewer cannot bypass the methodology: a certificate is still
        only issued if the normal eligibility rules (Full Assessment,
        thresholds, identity, consent...) pass on the actual scores.

        Conflicts with rulebook AUD-02 (no unrestricted manual readiness
        selection): reviewers should correct evidence and let the engine
        recalculate. Not changed yet."""
        from api.evaluations.certificate_services import generate_certificate
        from api.evaluations.models import Evaluation
        from api.evaluations.readiness_record_services import EvaluationReadinessRecordService
        from api.reports.services import EvaluationReportError, EvaluationReportService

        if not can_see_held_results(reviewer):
            raise HumanReviewError("Only an admin reviewer can approve a held result.")
        if evaluation.session_id and evaluation.session.is_scheduled_interview:
            raise HumanReviewError(
                "Scheduled evaluator-led readiness is derived from ratings. "
                "Use the authorized evaluator rating correction workflow."
            )
        if evaluation.review_status != Evaluation.REVIEW_REQUIRED:
            raise HumanReviewError("This evaluation is not awaiting human review.")
        if decision not in REVIEW_DECISIONS:
            raise HumanReviewError(f"Decision must be one of: {', '.join(REVIEW_DECISIONS)}.")
        if not (notes or "").strip():
            raise HumanReviewError("Review notes are required.")

        EvaluationReadinessRecordService.apply_correction(
            evaluation=evaluation,
            corrected_status=decision,
            reason=f"Human review decision: {notes.strip()}",
            actor=reviewer,
            metadata={"source": "human_review", "review_reasons": evaluation.review_reasons},
        )
        evaluation.review_status = Evaluation.REVIEW_APPROVED
        evaluation.reviewed_by = reviewer
        evaluation.reviewed_at = timezone.now()
        evaluation.review_decision = decision
        evaluation.review_notes = notes.strip()
        evaluation.readiness_status = decision
        evaluation.save(update_fields=["review_status", "reviewed_by", "reviewed_at", "review_decision",
                                       "review_notes", "readiness_status", "updated_at"])
        AuditLogService.log(
            user=reviewer,
            action=AuditLogAction.EVALUATION_READINESS_CORRECTED,
            category=AuditLogCategory.EVALUATION,
            description=f"Human review completed for evaluation {evaluation.public_id}: {decision}.",
            resource=evaluation,
            data={"evaluation_id": str(evaluation.public_id), "decision": decision, "notes": notes.strip(),
                  "reasons": evaluation.review_reasons},
        )

        summary = evaluation.session_summaries.order_by("-generated_at").first()
        report = None
        if summary is not None:
            # The decision is recorded and the result released even when no
            # report can be produced - e.g. a staff-started session never
            # captured the candidate's consent, which reports require. That
            # used to raise here, roll the release back and leave the
            # result held forever.
            try:
                report = EvaluationReportService.generate_for_evaluation(evaluation=evaluation, actor=reviewer)
            except EvaluationReportError as exc:
                evaluation.review_notes = f"{evaluation.review_notes} [Report not generated: {exc}]"
                evaluation.save(update_fields=["review_notes", "updated_at"])
            if evaluation.certificate_enabled:
                generate_certificate(evaluation, summary)
        return evaluation, report
