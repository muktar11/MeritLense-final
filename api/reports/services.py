import base64
import copy
import datetime
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from api.audit.services import AuditLogService
from api.evaluations.human_review_services import review_record
from api.core.constants import AgreementStatus, AuditLogAction, AuditLogCategory, AuditLogSeverity
from api.evaluations.models import (
    Certificate,
    CompetencyEvaluationResult,
    ResponseEvaluationResult,
    SessionEvaluationSummary,
)
from api.evaluations.scoring_services import localize_scoring_explanation
from api.reports import training_recommendations as training
from api.reports.models import EvaluationReport
from api.sessions.models import CandidateResponse

logger = logging.getLogger(__name__)

try:
    import qrcode
except Exception:  # pragma: no cover - optional runtime dependency
    qrcode = None

try:
    from weasyprint import HTML
except Exception:  # pragma: no cover - optional runtime dependency
    HTML = None


class EvaluationReportError(Exception):
    pass


# Report dimension code -> EvaluatorRating field that keys its evidence note.
EVALUATOR_NOTE_FIELDS = {
    "SAFETY": "safety_awareness",
    "HYGIENE": "hygiene",
    "COMMUNICATION": "communication",
    "PRACTICAL_TASKS": "task_execution",
    "BEHAVIORAL": "behavior_integrity",
}


class EvaluationReportService:
    """Report content follows rulebook DOC-01 to DOC-05: only what was
    measured, risks under the right competency, labels per OUT-06."""

    REPORT_VERSION = "1.3"
    API_SCHEMA_VERSION = "1.3"
    ASSESSMENT_FRAMEWORK_VERSION = "ML-RI-1.0"
    LEGAL_DISCLAIMER = (
        "This report provides decision support only and does not constitute an employment decision. "
        "Final hiring decisions remain with the employer."
    )
    LEGAL_DISCLAIMER_AR = (
        "يقدم هذا التقرير دعمًا لاتخاذ القرار فقط ولا يشكل قرار توظيف. "
        "تبقى قرارات التوظيف النهائية من مسؤولية صاحب العمل."
    )
    EVALUATION_FLOW_REFERENCE = (
        "Interview Session -> Responses -> AI Processing -> Deterministic Scoring -> Rule Engine -> Evaluation Report"
    )
    CLASSIFICATION = "CONFIDENTIAL - Internal Use Only"
    CLASSIFICATION_AR = "سرّي - للاستخدام الداخلي فقط"
    REPORT_NAME = "MeritLense Workforce Readiness Assessment Report"
    REPORT_NAME_AR = "تقرير ميريت لينس لتقييم جاهزية القوى العاملة"
    GENERATED_BY = "MeritLense Platform"
    GENERATED_BY_AR = "منصة ميريت لينس"
    GENERIC_COMPETENCY_LABEL = "Overall Workforce Readiness"
    GENERIC_COMPETENCY_LABEL_AR = "الجاهزية العامة للقوى العاملة"
    @classmethod
    def _minimum_assessed_competencies(cls, role_code=None):
        """Of the 5 canonical dimensions in _build_critical_competency_status -
        the single source of truth is
        certificate_services.minimum_required_dimensions_for_role() (imported
        lazily to avoid a module-level import cycle - that module already
        imports from this one lazily, in its own _role_profile_version), so
        the two gates can no longer drift apart. A report whose evidence
        covers fewer than this can't produce a meaningful overall score even
        if every response that WAS submitted got scored (assessment_completeness=100%
        only measures the latter, not per-competency coverage). role_code is
        the assessed role, not the report language - different roles' own
        question banks cover different subsets of the 5 dimensions (e.g.
        driver has no HYGIENE or COMMUNICATION questions at all), so the
        minimum is role-specific, not one fixed number for every role."""
        from api.evaluations.certificate_services import minimum_required_dimensions_for_role

        return minimum_required_dimensions_for_role(role_code)
    CANONICAL_COMPETENCY_DIMENSIONS = (
        "Safety Awareness",
        "Hygiene & Standards",
        "Communication Ability",
        "Practical Task Execution",
        "Behavioral Indicators",
    )
    """The 5 approved report-facing competency dimensions - the single source
    every report-layer surface (methodology, coverage checklist, competency
    cards) should use for the 5th dimension's label, so it can't drift into
    an unapproved name (e.g. "Integrity") in one place while another says
    "Behavioral Indicators". Report-layer only - does not touch the separate
    skill_tags.py taxonomy the AI scoring pipeline itself normalizes into."""
    CANONICAL_COMPETENCY_DIMENSIONS_AR = (
        "الوعي بالسلامة",
        "النظافة والمعايير",
        "القدرة على التواصل",
        "تنفيذ المهام العملية",
        "المؤشرات السلوكية",
    )
    COMPETENCY_LABEL_TRANSLATIONS_AR = {
        "Patient Safety Awareness": "الوعي بسلامة المرضى",
        "Hygiene Standards": "معايير النظافة",
        "Communication Ability": "القدرة على التواصل",
        "Behavioral Indicators": "المؤشرات السلوكية",
        "Practical Task Execution": "تنفيذ المهام العملية",
        "Safety Awareness": "الوعي بالسلامة",
        "Knowledge & Comprehension": "المعرفة والاستيعاب",
    }
    """Only covers the fixed label set `_friendly_competency_name` can
    produce (see its `mappings`) - not a general-purpose glossary. A
    competency code/name that falls through to `_titleize_code` (no
    keyword match) has no enumerable Arabic form and stays in English in
    both languages, same as raw scoring-rule indicator phrases (see
    `_format_indicator_list`)."""
    PUBLIC_VERIFY_FRONTEND_URL = "https://www.meritlense.com"
    LOGO_PATH = Path(__file__).resolve().parents[1] / "evaluations" / "assets" / "meritlense-logo.png"
    _logo_data_uri_cache = None

    @classmethod
    def _report_language(cls, session):
        """Matches the certificate's language selection (see
        api.evaluations.certificate_services._certificate_language) - the
        language the candidate actually took the interview in, not their
        account UI preference. Only Arabic has a translated report template
        today; every other language falls back to English. The report's
        stored payload carries this under "language" so a later
        render_existing_pdf (which only has the saved payload, not the
        original session) can still pick the right template."""
        candidate_language = (session.candidate_language if session else None) or "EN"
        return "ar" if candidate_language.upper() == "AR" else "en"

    @classmethod
    def generate_for_evaluation(cls, *, evaluation, actor):
        if evaluation.session_id and evaluation.session.is_scheduled_interview:
            # GOV-02 / DOC-05: a scheduled assessment's report is the
            # evaluator's. Until the rating is submitted there is no result
            # to report; the AI transcript score is reference only.
            if getattr(evaluation, "evaluator_rating", None) is None:
                raise EvaluationReportError("This scheduled assessment is awaiting the evaluator's rating.")
            return cls.generate_evaluator_report(evaluation=evaluation, actor=actor)
        cls._log_started(evaluation=evaluation, actor=actor)
        try:
            with transaction.atomic():
                summary = cls._get_summary(evaluation)
                readiness_record = cls._get_readiness_record(evaluation)
                # Fail before marking anything stale when there is nothing to report.
                scoring_results = cls._scoring_results(evaluation, summary)

                stale_count = cls._mark_previous_reports_stale(evaluation=evaluation, actor=actor)
                report_number = cls._build_report_number(evaluation=evaluation)
                language = cls._report_language(evaluation.session)
                composed = cls._compose_ai_report(
                    evaluation=evaluation,
                    summary=summary,
                    report_number=report_number,
                    stale_previous_reports=stale_count,
                    language=language,
                    scoring_results=scoring_results,
                )
                competency_breakdown = composed["competency_breakdown"]
                response_evidence_summary = composed["response_evidence_summary"]
                human_review_flags = composed["human_review_flags"]
                report_payload = composed["report_payload"]
                requires_human_review = cls._actual_human_review_required(evaluation, summary, human_review_flags)
                pdf_bytes, pdf_hash = cls._render_employer_pdf(
                    report_payload=report_payload,
                    report_number=report_number,
                )
                report_payload["document_integrity"]["hash_value"] = pdf_hash
                report = EvaluationReport(
                    evaluation=evaluation,
                    session=evaluation.session,
                    candidate=evaluation.candidate,
                    report_number=report_number,
                    report_version=cls.REPORT_VERSION,
                    report_status=EvaluationReport.STATUS_ACTIVE,
                    overall_score=summary.total_score,
                    max_score=summary.max_score,
                    overall_percentage=summary.overall_percentage,
                    readiness_status=evaluation.readiness_status,
                    readiness_indicator=cls._report_readiness_indicator(evaluation, readiness_record)["value"],
                    readiness_reason=cls._get_readiness_reason(evaluation, readiness_record),
                    override_triggered=cls._get_override_triggered(evaluation, readiness_record),
                    rule_engine_version=cls._get_rule_engine_version(readiness_record),
                    requires_human_review=requires_human_review,
                    scoring_rule_set_name=summary.rule_set.name,
                    scoring_rule_version=summary.rule_set.version,
                    pdf_hash=pdf_hash,
                    report_payload=report_payload,
                    competency_breakdown=competency_breakdown,
                    response_evidence_summary=response_evidence_summary,
                    human_review_flags=human_review_flags,
                    critical_failures=summary.critical_failures,
                    readiness_legal_record=readiness_record,
                    generated_by=actor if getattr(actor, "is_authenticated", False) else None,
                    generated_at=timezone.now(),
                    last_regenerated_at=timezone.now() if stale_count else None,
                    metadata={
                        "summary_status": summary.status,
                        "evaluated_response_count": summary.evaluated_response_count,
                        "total_response_count": summary.total_response_count,
                        "incomplete_response_count": summary.incomplete_response_count,
                        "stale_previous_reports": stale_count,
                    },
                )
                report.employer_pdf.save(
                    f"{report_number}.pdf",
                    ContentFile(pdf_bytes),
                    save=False,
                )
                report.save()
            cls._log_completed(
                evaluation=evaluation,
                actor=actor,
                report=report,
                stale_previous_reports=stale_count,
            )
            from api.evaluations.human_review_services import HumanReviewService

            HumanReviewService.flag_from_report(evaluation, report)
            return report
        except EvaluationReportError:
            cls._log_failed(evaluation=evaluation, actor=actor)
            raise

    @classmethod
    def _scoring_results(cls, evaluation, summary):
        response_results = list(
            ResponseEvaluationResult.objects.filter(
                evaluation=evaluation,
                rule_set=summary.rule_set,
            )
            .select_related(
                "question",
                "response",
                "rule_set",
                "response__translation_artifact",
                "response__ai_interpretation",
                "response__evaluation_input_artifact",
            )
            .order_by("question__question_order", "created_at")
        )
        competency_results = list(
            CompetencyEvaluationResult.objects.filter(
                evaluation=evaluation,
                rule_set=summary.rule_set,
            ).order_by("competency_code", "created_at")
        )
        if not response_results:
            raise EvaluationReportError("Report generation requires response scoring results.")
        if not competency_results:
            raise EvaluationReportError("Report generation requires competency scoring results.")
        return response_results, competency_results

    @classmethod
    def _compose_ai_report(cls, *, evaluation, summary, report_number, stale_previous_reports, language,
                           scoring_results=None):
        """The AI report's content in one language, built only from the
        stored scoring results. Saves nothing, so it serves both a new
        report and a language rendition of an existing one."""
        response_results, competency_results = scoring_results or cls._scoring_results(evaluation, summary)
        competency_breakdown = cls._build_competency_breakdown(
            competency_results,
            language=language,
            critical_failure_codes={
                failure.get("competency_code") for failure in (summary.critical_failures or [])
            },
        )
        response_evidence_summary = cls._build_response_evidence(response_results, language=language)
        human_review_flags = cls._build_human_review_flags(
            evaluation=evaluation,
            summary=summary,
            response_results=response_results,
            competency_results=competency_results,
            language=language,
        )
        report_payload = cls._build_report_payload(
            evaluation=evaluation,
            summary=summary,
            report_number=report_number,
            competency_breakdown=competency_breakdown,
            response_evidence_summary=response_evidence_summary,
            human_review_flags=human_review_flags,
            stale_previous_reports=stale_previous_reports,
            language=language,
        )
        return {
            "competency_breakdown": competency_breakdown,
            "response_evidence_summary": response_evidence_summary,
            "human_review_flags": human_review_flags,
            "report_payload": report_payload,
        }

    @classmethod
    def generate_evaluator_report(cls, *, evaluation, actor):
        """Create an immutable, evaluator-rated report version for scheduled interviews."""
        from api.evaluations.evaluator_rating_services import (
            behavioral_risk_level, calculate_evaluator_outcome, calculate_response_consistency,
        )

        rating = getattr(evaluation, "evaluator_rating", None)
        if rating is None or evaluation.session_id is None:
            raise EvaluationReportError("A scheduled evaluator rating and interview session are required.")
        with transaction.atomic():
            stale_count = cls._mark_previous_reports_stale(evaluation=evaluation, actor=actor)
            report_number = cls._build_report_number(evaluation=evaluation)
            version_number = evaluation.reports.count() + 1
            report_version = f"1.{version_number - 1}"
            payload, score, readiness = cls._compose_evaluator_payload(
                evaluation=evaluation, actor=actor, report_number=report_number,
                report_version=report_version, language=cls._report_language(evaluation.session),
            )
            # Both assessment methods use the same document template,
            # privacy filtering and PDF-rendering fallback chain.
            pdf_bytes, pdf_hash = cls._render_employer_pdf(
                report_payload=payload, report_number=report_number,
            )
            payload["document_integrity"] = {"hash_value": pdf_hash}
            report = EvaluationReport(
                evaluation=evaluation, session=evaluation.session, candidate=evaluation.candidate,
                report_number=report_number, report_version=report_version, report_status=EvaluationReport.STATUS_ACTIVE,
                overall_score=score, max_score=100, overall_percentage=score,
                readiness_status=readiness, readiness_indicator=readiness,
                scoring_rule_set_name="Evaluator-rated four-field equal average",
                scoring_rule_version="40/60 readiness bands", pdf_hash=pdf_hash,
                report_payload=payload, competency_breakdown=payload["competency_breakdown"],
                response_evidence_summary=[], human_review_flags=[],
                critical_failures=payload.get("critical_failures", []),
                generated_by=actor if getattr(actor, "is_authenticated", False) else None,
                generated_at=timezone.now(), last_regenerated_at=timezone.now() if stale_count else None,
                metadata={"assessment_source": "EMPLOYER_EVALUATOR", "stale_previous_reports": stale_count},
            )
            report.employer_pdf.save(f"{report_number}.pdf", ContentFile(pdf_bytes), save=False)
            report.save()
        cls._log_completed(evaluation=evaluation, actor=actor, report=report, stale_previous_reports=stale_count)
        return report

    EVALUATOR_READINESS_LABELS = {
        "READY": ("Ready", "جاهز"),
        "PARTIALLY_READY": ("Partially Ready", "جاهز جزئيًا"),
        "NOT_READY": ("Not Ready", "غير جاهز"),
    }

    @classmethod
    def _compose_evaluator_payload(cls, *, evaluation, actor, report_number, report_version, language):
        """The evaluator-rated report's content in one language. Saves
        nothing; returns (payload, score, readiness)."""
        from api.evaluations.evaluator_rating_services import (
            behavioral_risk_level, calculate_response_consistency, evaluator_outcome,
            not_applicable_score_fields,
        )

        ar = language == "ar"
        rating = evaluation.evaluator_rating
        # SCH-02: the role's Not Applicable competencies are left out of the
        # average and shown empty (N/A), even on an older rating that
        # stored a value for them.
        excluded = not_applicable_score_fields(evaluation.session)

        def shown(field):
            return None if field in excluded else getattr(rating, field)

        score, readiness = evaluator_outcome(evaluation, rating)
        summary = evaluation.session_summaries.select_related("rule_set").first()
        secondary_score = None
        if summary is not None:
            ai_score = cls._rounded_whole(summary.overall_percentage)
            secondary_score = {
                "source": "AI_ASSESSMENT",
                "value": ai_score,
                "display": f"{ai_score}%",
                "label": "درجة تقييم الذكاء الاصطناعي (مرجعية)" if ar else "AI Assessment Score (Reference)",
            }
        readiness_label = cls.EVALUATOR_READINESS_LABELS[readiness][1 if ar else 0]
        payload = {
            "language": "en", "classification": "Employer-led / Evaluator-rated",
            "report_name": "Scheduled Assessment Summary", "report_version": report_version,
            "report_status": EvaluationReport.STATUS_ACTIVE,
            "assessment_mode": "Employer-led / Evaluator-rated",
            "candidate_name": evaluation.candidate.get_full_name(),
            "role": evaluation.session.role_code or evaluation.candidate.job_role or "",
            "report_number": report_number,
            "overall_score": float(score), "readiness_status": readiness,
            "readiness_label": readiness_label,
            "ratings": {
                "safety_awareness": shown("safety_awareness"), "hygiene": shown("hygiene"),
                "communication": shown("communication"), "task_execution": shown("task_execution"),
                "behavioral_indicators": behavioral_risk_level(rating.behavior_integrity),
                "consistency": calculate_response_consistency(evaluation, fallback_rating=rating),
            },
            "comments": rating.comments,
            "rated_by": rating.rated_by.get_full_name() if rating.rated_by else "",
            "rated_at": rating.rated_at.isoformat() if rating.rated_at else "",
            "transcript_included": False,
            "assessment_context": {
                "assessment_mode": "Employer-led / Evaluator-rated",
                "candidate_name": evaluation.candidate.get_full_name(),
                "target_role": evaluation.session.role_code or evaluation.candidate.job_role or "",
                "assessment_status": cls._derive_assessment_status(evaluation),
                "assessment_date": evaluation.completed_at.isoformat() if evaluation.completed_at else "",
            },
            "executive_summary": {
                "overall_score": float(score),
                "overall_score_available": True,
                "overall_score_display": f"{score}%",
                "score_source": "EVALUATOR_ASSESSMENT",
                "overall_score_unavailable_reason": None,
                "readiness_indicator": {"code": readiness, "label": readiness_label},
                "secondary_score": secondary_score,
            },
            "evaluator_rating": {
                "safety_awareness": shown("safety_awareness"),
                "hygiene": shown("hygiene"),
                "communication": shown("communication"),
                "task_execution": shown("task_execution"),
                "behavioral_risk_level": behavioral_risk_level(rating.behavior_integrity),
                "consistency": calculate_response_consistency(evaluation, fallback_rating=rating),
                "comments": rating.comments,
                "rated_by_name": rating.rated_by.get_full_name() if rating.rated_by else "",
                "rated_at": rating.rated_at.isoformat() if rating.rated_at else "",
                "critical_safety_failure": rating.critical_safety_failure,
                "critical_safety_failure_note": rating.critical_safety_failure_note,
            },
        }
        cls._prepare_evaluator_report_payload(payload, evaluation=evaluation, actor=actor, language=language)
        return payload, score, readiness

    @classmethod
    def _prepare_evaluator_report_payload(cls, payload, *, evaluation, actor, language):
        """Adapt actual evaluator inputs to the shared employer document schema.

        No question-bank results or dialogue are synthesized from ratings.
        The existing evaluator outcome remains authoritative.
        """
        from api.evaluations.evaluator_rating_services import not_applicable_score_fields

        session = evaluation.session
        rating = evaluation.evaluator_rating
        all_dimensions = (
            ('SAFETY', 'Safety Awareness', rating.safety_awareness),
            ('HYGIENE', 'Hygiene & Standards', rating.hygiene),
            ('COMMUNICATION', 'Communication Ability', rating.communication),
            ('PRACTICAL_TASKS', 'Practical Task Execution', rating.task_execution),
            ('BEHAVIORAL', 'Behavioral Indicators', rating.behavior_integrity),
        )
        if language == 'ar':
            all_dimensions = tuple(
                (code, cls.CANONICAL_COMPETENCY_DIMENSIONS_AR[index], value)
                for index, (code, _, value) in enumerate(all_dimensions)
            )
        # SCH-02: a competency the role profile marks Not Applicable (e.g.
        # Hygiene for a Driver) is listed as N/A only: no score, risk, gap,
        # strength or plan item, and not counted as required coverage.
        field_codes = {
            'safety_awareness': 'SAFETY', 'hygiene': 'HYGIENE',
            'communication': 'COMMUNICATION', 'task_execution': 'PRACTICAL_TASKS',
        }
        na_codes = {field_codes[field] for field in not_applicable_score_fields(session)}
        dimensions = tuple(item for item in all_dimensions if item[0] not in na_codes)
        na_label = 'غير منطبق' if language == 'ar' else 'N/A'
        na_summary = 'غير مطلوب لهذا الدور.' if language == 'ar' else 'Not required for this role.'
        breakdown = [{
            'competency_code': code, 'competency_name': name,
            'score': None, 'max_score': 0, 'percentage': None,
            'score_display': na_label, 'assessment_status': na_label,
            'source': 'EVALUATOR_ASSESSMENT', 'status': 'NOT_APPLICABLE', 'not_applicable': True,
            'explanation': na_summary,
        } if code in na_codes else {
            'competency_code': code, 'competency_name': name,
            'score': value, 'max_score': 100, 'percentage': value,
            'score_display': f'{value}/100' if value is not None else 'N/A',
            'assessment_status': ('تقييم المقيّم' if language == 'ar' else 'Evaluator rated') if value is not None else 'NOT_ASSESSED',
            'source': 'EVALUATOR_ASSESSMENT',
            'status': 'EVALUATOR_RATED' if value is not None else 'NOT_ASSESSED',
            'explanation': cls._evaluator_rating_explanation(code, value, language),
        } for code, name, value in all_dimensions]
        role_code = getattr(session, "role_code", "") or ""
        note_text = cls._evaluator_note_renderer(language)
        notes = {
            code: note_text((rating.competency_notes or {}).get(EVALUATOR_NOTE_FIELDS[code], ''))
            for code, _, _ in dimensions if code in EVALUATOR_NOTE_FIELDS
        }
        comments = note_text(rating.comments)
        failure_note = note_text(rating.critical_safety_failure_note)
        required = cls._role_dimensions(session)
        risk_indicators, improvement_plan = cls._evaluator_risks_and_plan(
            dimensions, language=language, role_code=role_code, notes=notes,
            required=cls._plan_dimensions(session),
        )
        evidence_limits = [
            training.build_evidence_limit_item(
                dimension=code, competency=name, status=training.NOT_ASSESSED, language=language,
            )
            for code, name, value in dimensions
            if value is None and code in required and not (code == 'SAFETY' and rating.critical_safety_failure)
        ]
        critical_failures = []
        if rating.critical_safety_failure:
            # Decision B (20 Oct 2026): the evaluator's confirmed critical
            # safety failure is reported under Safety with its evidence note.
            label = 'إخفاق حرج في السلامة أكده المقيّم' if language == 'ar' else 'Critical safety failure confirmed by the evaluator'
            critical_failures = [{
                'competency_code': 'safety_awareness', 'competency_name': breakdown[0]['competency_name'],
                'topic': breakdown[0]['competency_name'], 'source': 'EVALUATOR_ASSESSMENT',
                'reason': f"{label}: {failure_note}",
            }]
            safety = dict(risk_indicators.get('safety_risk') or {})
            safety.update({
                'level': 'High',
                'risk_score_display': 'مرتفع' if language == 'ar' else 'High',
                'evidence': [critical_failures[0]['reason'], *(safety.get('evidence') or [])],
            })
            risk_indicators['safety_risk'] = safety
            safety_name = breakdown[0]['competency_name']
            existing = next((item for item in improvement_plan if item.get('competency') == safety_name), None)
            # The confirmed critical failure is the Safety gap card: critical
            # wording, High priority, the evaluator's note as its evidence.
            if existing is not None:
                improvement_plan.remove(existing)
            critical_item = training.build_plan_item(
                dimension=training.SAFETY, competency=safety_name, priority='High', critical=True,
                result=(
                    (f'{rating.safety_awareness}/100 (تقييم المقيّم)' if language == 'ar'
                     else f'{rating.safety_awareness}/100 (evaluator rating)')
                    if rating.safety_awareness is not None else ''
                ),
                risk_score_display=(
                    f"{safety['risk_score']}/100" if isinstance(safety.get('risk_score'), int) else ''
                ),
                risk_level='High',
                evidence=[critical_failures[0]['reason'], *((existing or {}).get('evidence') or [])],
                gap_detail=(
                    f'أكد المقيّم إخفاقاً حرجاً في السلامة ({failure_note})'
                    if language == 'ar'
                    else f'the evaluator confirmed a critical safety failure ({failure_note})'
                ),
                role_code=role_code, language=language,
            )
            if critical_item is not None:
                # GC-02: the level is High because of the confirmed failure,
                # not the rating; say so beside it.
                rated = rating.safety_awareness
                if rated is not None:
                    score_level = 'High' if rated < 40 else 'Medium' if rated < 60 else 'Low'
                    training.explain_raised_risk_level(critical_item, score_level=score_level, language=language)
                improvement_plan.insert(0, critical_item)
        payload['critical_failures'] = critical_failures
        if language == 'ar':
            # The Arabic report's evaluator section shows the same rendering.
            payload['comments'] = comments
            if isinstance(payload.get('evaluator_rating'), dict):
                payload['evaluator_rating']['comments'] = comments
                payload['evaluator_rating']['critical_safety_failure_note'] = failure_note
        readiness = {
            'code': payload['readiness_status'], 'display': payload['readiness_label'],
            'value': payload['readiness_label'],
        }
        # The approved rating label (OUT-06), the same one the score panel and
        # certificate show - not the legacy readiness-record word ("متوسط").
        readiness['value'] = payload['readiness_label']
        action, action_display = cls._derive_suggested_action(
            readiness_indicator=readiness, override_triggered=False, language=language,
        )
        critical_status = cls._evaluator_competency_status(dimensions, risk_indicators, language=language)
        for position, (code, name, _) in enumerate(all_dimensions):
            if code in na_codes:
                critical_status.insert(position, {
                    'label': name, 'status_label': na_label, 'tone': 'neutral', 'not_applicable': True,
                    'risk_level': 'Low', 'risk_score': 0, 'score_display': na_label,
                    'percentage': 0, 'score': 0, 'max_score': 0, 'pass_threshold': 0,
                    'summary': na_summary,
                })
        top_strengths, top_risks = cls._evaluator_top_strengths_and_risks(
            dimensions, critical_failures=critical_failures, language=language,
        )
        rated_count = sum(value is not None for _, _, value in dimensions)
        # Session completeness is the share of the session's responses that
        # were scored, as on the AI path; without a scored summary it is the
        # share of competencies the evaluator rated.
        summary = evaluation.session_summaries.first()
        completeness = (
            cls._derive_assessment_completeness(summary)
            if summary is not None and summary.total_response_count
            else int(round(rated_count / len(dimensions) * 100))
        )
        generated_at = timezone.now()
        payload.update({
            'language': language,
            'classification': cls.CLASSIFICATION_AR if language == 'ar' else cls.CLASSIFICATION,
            'report_name': cls.REPORT_NAME_AR if language == 'ar' else cls.REPORT_NAME,
            'report_status': cls._display_report_status(EvaluationReport.STATUS_ACTIVE, language=language),
            'generated_at': generated_at.isoformat(),
            'generated_by': actor.get_full_name() if getattr(actor, 'is_authenticated', False) else payload['rated_by'],
            'legal_disclaimer': cls.LEGAL_DISCLAIMER_AR if language == 'ar' else cls.LEGAL_DISCLAIMER,
            'document_integrity': {},
            'candidate_snapshot': cls._build_candidate_snapshot(evaluation.candidate, session),
            'identity_verification': cls._build_identity_verification_summary(session, language=language),
            'data_processing_consent': cls._build_consent_summary(session, language=language),
            'competency_breakdown': breakdown,
            'assessment_methodology': [{
                'domain': name, 'evaluated': 'تقييمات المقيّم وتعليقاته' if language == 'ar' else 'Evaluator ratings and comments',
                'method': 'بقيادة صاحب العمل / تقييم المقيّم' if language == 'ar' else 'Employer-led / Evaluator-rated',
            } for _, name, _ in dimensions],
            'critical_competency_status': critical_status,
            'risk_indicators': risk_indicators,
            # SCH-04: the evaluator's evidence note for each rated competency,
            # with that competency's rating band as its severity. General
            # comments carry no severity of their own.
            'evidence_summary': [
                {
                    'category': name, 'finding': note, 'source': 'المقيّم' if language == 'ar' else 'Evaluator',
                    'severity': (risk_indicators.get(cls.EVALUATOR_RISK_KEYS[code]) or {}).get('level')
                    if value is not None else '',
                }
                for code, name, value in dimensions
                if (note := (notes.get(code) or '').strip())
            ] + ([{
                'category': 'تعليقات المقيّم' if language == 'ar' else 'Evaluator comments',
                'finding': comments,
                'source': 'المقيّم' if language == 'ar' else 'Evaluator',
                'severity': '',
            }] if rating.comments else []),
            'improvement_plan': improvement_plan,
            'improvement_plan_note': training.plan_note(language) if improvement_plan else '',
            'improvement_care_notice': training.care_notice(role_code, language) if improvement_plan else '',
            'improvement_evidence_limits': evidence_limits,
            'improvement_evidence_limits_note': training.evidence_limits_note(language) if evidence_limits else '',
            'verification_status': cls._derive_qr_verification_status(EvaluationReport.STATUS_ACTIVE, language=language),
            'qr_verification_url': cls._build_qr_verification_url(report_number=payload['report_number']),
        })
        payload['assessment_context'].update({
            'candidate_reference': str(evaluation.candidate.public_id),
            'assessment_mode': 'بقيادة صاحب العمل / تقييم المقيّم' if language == 'ar' else 'Employer-led / Evaluator-rated',
            'assessment_status': cls._localize_assessment_status(payload['assessment_context'].get('assessment_status'), language),
            'target_role': cls._localized_target_role(session, evaluation, language),
            'assessment_language': cls._display_language(session.candidate_language, language=language),
            'assessment_duration_minutes': cls._derive_assessment_duration_minutes(session),
            'assessment_coverage': [
                {'label': name, 'covered': code not in na_codes and value is not None, 'not_applicable': code in na_codes}
                for code, name, value in all_dimensions
            ],
            'competencies_assessed_count': rated_count,
            'competencies_required_count': len(dimensions),
            'human_review_record': review_record(evaluation, language),
            'assessment_type': 'تقييم ما قبل التوظيف' if language == 'ar' else 'Pre-Employment Readiness',
            'assessment_completeness': completeness,
            'assessment_date': (
                (session.ended_at or evaluation.completed_at).date().isoformat()
                if (session.ended_at or evaluation.completed_at) else ''
            ),
        })
        payload['executive_summary'].update({
            'readiness_indicator': readiness,
            'readiness_reason': {'employer_message': (
                critical_failures[0]['reason'] if critical_failures
                else 'مشتق من تقييمات المقيّم المقدمة.' if language == 'ar' else 'Derived from submitted evaluator ratings.'
            )},
            'suggested_action': action, 'suggested_action_display': action_display,
            'certificate_eligibility': cls._certificate_eligibility_block(evaluation, summary, language),
            'assessment_scope': 'بقيادة صاحب العمل / تقييم المقيّم' if language == 'ar' else 'Employer-led / Evaluator-rated',
            'evaluation_reliability': 'أدلة أدخلها المقيّم' if language == 'ar' else 'Evaluator-entered evidence',
            'reliability_factors': ['تقييمات وتعليقات قدمها المقيّم المسجل.' if language == 'ar' else 'Ratings and comments supplied by the recorded evaluator.'],
            'top_strengths': top_strengths,
            'top_risks': top_risks,
        })

    EVALUATOR_NOTE_TRANSLATED_AR = "(ترجمة آلية لملاحظة المقيّم؛ النص الأصلي في التقرير الإنجليزي)"
    EVALUATOR_NOTE_ORIGINAL_AR = "ملاحظة المقيّم كما كتبها:"

    @classmethod
    def _evaluator_note_renderer(cls, language):
        """How an evaluator's own note reads in this report language. English
        reports keep it exactly as written. An Arabic report shows an Arabic
        machine translation, labelled as one (the original stays in the
        English report); a note already in Arabic is shown as written; if no
        translation is available the original is shown with a label, never
        presented as Arabic text. Each distinct note is translated once."""
        if language != "ar":
            return lambda text: (text or "")
        arabic = re.compile(r"[؀-ۿ]")
        cache = {}

        def render(text):
            text = (text or "").strip()
            if not text or arabic.search(text):
                return text
            if text not in cache:
                translated = ""
                try:
                    from api.translation.services import TranslationService

                    result = TranslationService.translate(text=text, source_language="en", target_language="ar")
                    translated = (result or {}).get("translated_text") or ""
                except Exception:
                    translated = ""
                if arabic.search(translated):
                    cache[text] = f"{translated.strip()} {cls.EVALUATOR_NOTE_TRANSLATED_AR}"
                else:
                    cache[text] = f"{cls.EVALUATOR_NOTE_ORIGINAL_AR} {text}"
            return cache[text]

        return render

    @classmethod
    def _role_profile_dimensions(cls, session):
        """The competencies the session's own role profile assesses
        (Critical or Non-Critical), or None when its question bank carries
        no profile (GOV1.2 and older sessions)."""
        from api.evaluations.certificate_services import role_competency_config

        config = role_competency_config(
            getattr(session, "role_code", "") or "",
            getattr(session, "question_set_version", "") or "",
            getattr(session, "evaluation_tier", "") or "",
        )
        return set(config) if config else None

    @classmethod
    def _role_dimensions(cls, session):
        """Competencies the role is expected to cover, for "Not Assessed"
        evidence limits: the session's role profile, else the legacy list."""
        from api.evaluations.certificate_services import required_dimensions_for_role

        profile = cls._role_profile_dimensions(session)
        return profile if profile is not None else set(required_dimensions_for_role(getattr(session, "role_code", "")))

    @classmethod
    def _plan_dimensions(cls, session):
        """Competencies an Improvement Plan card may be given for. Every
        confirmed gap - a competency actually measured below the expected
        level - gets a card (manager's requirement, 30 Nov 2026), except a
        competency the role profile marks Not Applicable. Without a profile
        (older sessions) no measured gap is excluded: None means all."""
        return cls._role_profile_dimensions(session)

    @classmethod
    def _evaluator_competency_status(cls, dimensions, risk_indicators, *, language="en"):
        """Competency Overview cards from the evaluator's ratings, using the
        same rating bands as the risk blocks (below 40 High, below 60 Medium)."""
        ar = language == 'ar'
        labels = {
            'Low': ('يستوفي المعيار' if ar else 'Meets Standard', 'good'),
            'Medium': ('مراجعة مطلوبة' if ar else 'Review Needed', 'warn'),
            'High': ('يتطلب اهتمامًا' if ar else 'Attention Required', 'danger'),
        }
        items = []
        for code, name, value in dimensions:
            risk = risk_indicators.get(cls.EVALUATOR_RISK_KEYS[code]) or {}
            if value is None:
                status_label, tone = ('غير مقيَّم' if ar else 'Not Assessed'), 'neutral'
                score_display = status_label
            else:
                status_label, tone = labels.get(risk.get('level'), labels['Low'])
                score_display = f'{int(value)}/100'
            items.append({
                'label': name, 'status_label': status_label, 'tone': tone, 'not_applicable': False,
                'risk_level': risk.get('level', 'Low'), 'risk_score': risk.get('risk_score') or 0,
                'score_display': score_display,
                'percentage': value or 0, 'score': value or 0, 'max_score': 100, 'pass_threshold': 60,
                'summary': cls._join_evidence_sentences(risk.get('evidence') or []) or cls._evaluator_rating_explanation(
                    code, value, language,
                ),
            })
        return items

    @classmethod
    def _evaluator_top_strengths_and_risks(cls, dimensions, *, critical_failures, language="en"):
        """Top Strengths: the highest ratings of 60 or more. Top Risks: a
        confirmed critical failure first, then ratings below 60, lowest first."""
        rated = [(code, name, int(value)) for code, name, value in dimensions if value is not None]
        risks = []
        if critical_failures:
            risks.append(cls._risk_statement(critical_failures[0]['competency_name'], language=language))
        for _, name, value in sorted(rated, key=lambda item: item[2]):
            statement = cls._risk_statement(name, language=language)
            if value < 60 and statement not in risks:
                risks.append(statement)
        risk_names = {name for _, name, value in rated if value < 60}
        if critical_failures:
            risk_names.add(critical_failures[0]['competency_name'])
        strengths = [
            cls._strength_statement(name, language=language)
            for _, name, value in sorted(rated, key=lambda item: -item[2])
            if value >= 60 and name not in risk_names
        ]
        if not strengths:
            strengths = [
                'لم يتم تحديد نقاط قوة جوهرية في هذا التقييم.' if language == 'ar'
                else 'No significant strengths identified in this assessment.'
            ]
        # Every rating below 60 is listed (manager review, 15 Dec 2026).
        return strengths[:3], risks

    # Rating bands reuse the OUT-01 boundaries (below 40, below 60). They
    # describe each rating in the report only; the readiness outcome is
    # unchanged until a safety gate for this path is decided (OUT-04,
    # docs/governance/RULEBOOK_V1_ESCALATIONS.md item 3).
    EVALUATOR_RISK_KEYS = {
        'SAFETY': 'safety_risk', 'HYGIENE': 'hygiene_risk', 'COMMUNICATION': 'communication_risk',
        'PRACTICAL_TASKS': 'practical_tasks_risk', 'BEHAVIORAL': 'integrity_risk',
    }

    @classmethod
    def _evaluator_rating_explanation(cls, code, value, language):
        if value is None:
            return 'لم يُقيّم.' if language == 'ar' else 'Not assessed.'
        if code == 'BEHAVIORAL':
            # SCH-06: shown as rated; how it counts on this path is undecided.
            return (
                'تقييم أدخله المقيّم. غير مُدرج في الدرجة الإجمالية حاليًا.'
                if language == 'ar'
                else 'Evaluator-entered rating. Not currently included in the overall score.'
            )
        return 'تقييم أدخله المقيّم.' if language == 'ar' else 'Evaluator-entered rating.'

    @classmethod
    def _evaluator_risks_and_plan(cls, dimensions, *, language="en", role_code="", notes=None, required=None):
        """DOC-03 / DOC-04: each rated competency gets a risk block and, when
        rated below 60, an improvement item, so a weak rating is never shown
        as "no risk" whatever the overall average. `required` limits plan
        items to the role's required competencies."""
        risks = {
            'note': (
                'مستوى المخاطر مشتق من تقييم المقيّم لكل كفاءة: أقل من 40 مرتفع، وأقل من 60 متوسط.'
                if language == 'ar'
                else 'Risk levels come from each evaluator rating: below 40 is High, below 60 is Medium.'
            ),
        }
        plan = []
        for code, name, value in dimensions:
            key = cls.EVALUATOR_RISK_KEYS[code]
            if value is None:
                risks[key] = {
                    'level': 'Not Assessed', 'risk_score': None,
                    'risk_score_display': 'غير مقيَّم' if language == 'ar' else 'Not Assessed',
                    'evidence': ['لم يُقيّم المقيّم هذه الكفاءة.' if language == 'ar' else 'The evaluator did not rate this competency.'],
                }
                continue
            value = int(value)
            if value < 40:
                level, priority = 'High', 'High'
            elif value < 60:
                level, priority = 'Medium', 'Medium'
            else:
                level, priority = 'Low', None
            evidence = []
            if priority:
                evidence.append(
                    f'قيّم المقيّم {name} بدرجة {value}/100.' if language == 'ar' else f'The evaluator rated {name} {value}/100.'
                )
                # The evaluator's own evidence note is the recorded finding
                # when one was written; the rating itself always is.
                note = ((notes or {}).get(code) or '').strip()
                if required is None or code in required:
                    item = training.build_plan_item(
                        dimension=code, competency=name, priority=priority, critical=False,
                        result=f'{value}/100 (تقييم المقيّم)' if language == 'ar' else f'{value}/100 (evaluator rating)',
                        risk_score_display=f'{100 - value}/100', risk_level=level,
                        evidence=[evidence[0], *([note] if note else [])],
                        gap_detail=(
                            f'قيّم المقيّم {name} بدرجة {value}/100، وهي دون المستوى المتوقع لهذه الوظيفة'
                            if language == 'ar'
                            else f'the evaluator rated {name} {value}/100, below the level expected for this role'
                        ),
                        role_code=role_code, language=language,
                    )
                    if item is not None:
                        plan.append(item)
            risks[key] = {
                'level': level, 'risk_score': 100 - value, 'risk_score_display': str(100 - value), 'evidence': evidence,
            }
        return risks, plan

    @classmethod
    def export_payload(cls, report, language=None):
        return cls.localized_report_data(report, language)["report_payload"]

    @classmethod
    def export_employer_payload(cls, report, language=None):
        allowed_keys = [
            "language",
            "classification",
            "report_name",
            "report_version",
            "report_status",
            "generated_at",
            "generated_by",
            "legal_disclaimer",
            "document_integrity",
            "assessment_context",
            "executive_summary",
            "assessment_methodology",
            "critical_competency_status",
            "competency_breakdown",
            "risk_indicators",
            "evidence_summary",
            "improvement_plan",
            "improvement_plan_note",
            "improvement_care_notice",
            "improvement_evidence_limits",
            "improvement_evidence_limits_note",
            "data_processing_consent",
            "candidate_snapshot",
            "identity_verification",
            "verification_status",
            "qr_verification_url",
        ]
        source = cls.localized_report_data(report, language)["report_payload"] or {}
        payload = {
            key: copy.deepcopy(source.get(key))
            for key in allowed_keys
        }
        return cls._sanitize_employer_payload(payload)

    @classmethod
    def build_public_verification_payload(cls, report, language=None):
        """Public QR check. `language` is the verification page's language;
        the role is shown in it when the report has a rendition in it. Each
        language version's PDF hash is listed, so a downloaded rendition
        verifies as well as the original."""
        language = language if language in cls.VIEWER_LANGUAGES else "en"
        payload = report.report_payload or {}
        rendition = report.renditions.filter(language=language).first()
        shown = (rendition.report_payload if rendition is not None else None) or payload
        versions = [{"language": cls.report_language_of(report), "sha256_hash": report.pdf_hash}]
        versions += [
            {"language": item.language, "sha256_hash": item.pdf_hash}
            for item in report.renditions.exclude(pdf_hash="").order_by("language")
        ]
        return {
            "report_id": report.report_number,
            "target_role": shown.get("assessment_context", {}).get("target_role"),
            "assessment_date": payload.get("assessment_context", {}).get("assessment_date"),
            # A code the verification page keys on - kept in English.
            "verification_status": cls._derive_qr_verification_status(report.report_status),
            "public_report_status": cls._display_report_status(report.report_status, language=language),
            "sha256_hash": report.pdf_hash or payload.get("document_integrity", {}).get("hash_value", ""),
            "language_versions": versions,
            "verification_timestamp": timezone.now().isoformat(),
        }

    @classmethod
    def _sanitize_employer_payload(cls, payload):
        sanitized = copy.deepcopy(payload or {})

        sanitized.pop("api_schema_version", None)
        sanitized.pop("assessment_framework_version", None)
        sanitized.pop("role_profile_version", None)
        sanitized.pop("rule_engine_version", None)
        sanitized.pop("legal_record_id", None)

        assessment_context = sanitized.get("assessment_context") or {}
        for key in ["candidate_email", "candidate_passport_id", "assessment_session_id", "role_profile_version"]:
            assessment_context.pop(key, None)

        candidate_snapshot = sanitized.get("candidate_snapshot") or {}
        for key in ["email", "passport_id"]:
            candidate_snapshot.pop(key, None)

        executive_summary = sanitized.get("executive_summary") or {}
        readiness_reason = executive_summary.get("readiness_reason")
        if isinstance(readiness_reason, dict):
            executive_summary["readiness_reason"] = {
                "employer_message": readiness_reason.get("employer_message", ""),
            }
        override_details = executive_summary.get("override_details")
        if isinstance(override_details, dict):
            executive_summary["override_details"] = {
                "triggered": bool(override_details.get("triggered")),
            }
        executive_summary.pop("top_source", None)

        identity = sanitized.get("identity_verification") or {}
        identity.pop("method", None)
        identity.pop("timestamp", None)
        # An internal confidence score, not an assessment result - exposing
        # the exact number to an employer risks letting the underlying
        # acceptance/rejection threshold be inferred over time (same
        # principle that keeps scoring thresholds out of any public-facing
        # document), and it's sensitive biometric detail about the
        # candidate with no operational need to be shown. Only the
        # pass/fail employer_status ("Completed"/"Not Completed") is
        # employer-facing; the exact match percentage never should be.
        identity.pop("face_match_score", None)
        identity.pop("single_face_detected", None)
        identity.pop("liveness_passed", None)
        identity.pop("verification_duration_seconds", None)
        identity.pop("verification_label", None)
        identity.pop("verification_status", None)

        return sanitized

    @classmethod
    def _display_report_status(cls, report_status, language="en"):
        mapping_ar = {
            EvaluationReport.STATUS_ACTIVE: "نشط",
            EvaluationReport.STATUS_SUPERSEDED: "مستبدل",
            EvaluationReport.STATUS_REVOKED: "ملغى",
        }
        mapping = {
            EvaluationReport.STATUS_ACTIVE: "Active",
            EvaluationReport.STATUS_SUPERSEDED: "Superseded",
            EvaluationReport.STATUS_REVOKED: "Revoked",
        }
        if language == "ar":
            return mapping_ar.get(report_status, str(report_status or ""))
        return mapping.get(report_status, str(report_status or "").title())

    @classmethod
    def _localize_assessment_status(cls, assessment_status, language):
        if language != "ar":
            return assessment_status
        mapping_ar = {
            "COMPLETED": "مكتمل",
            "INVALIDATED": "ملغى",
            "ABANDONED": "متروك",
            "IN_PROGRESS": "قيد التنفيذ",
        }
        return mapping_ar.get(assessment_status, assessment_status)

    @classmethod
    def render_existing_pdf(cls, report):
        payload = copy.deepcopy(report.report_payload or {})
        if not payload:
            raise EvaluationReportError(
                "This report PDF is unavailable and cannot be rebuilt because its stored payload is missing."
            )
        return cls._render_employer_pdf(
            report_payload=payload,
            report_number=report.report_number,
        )

    # ------------------------------------------------------------------
    # The report in the viewer's language
    # ------------------------------------------------------------------
    VIEWER_LANGUAGES = ("en", "ar")

    @staticmethod
    def viewer_language(request):
        """The language the person is viewing in: `?lang=` or `?locale=`,
        otherwise the page language the UI sends as Accept-Language. None
        when the request doesn't say."""
        if request is None:
            return None
        params = getattr(request, "query_params", None)
        if params is None:
            params = getattr(request, "GET", {}) or {}
        for key in ("lang", "locale"):
            value = str(params.get(key) or "").strip().lower()
            if value.startswith("ar"):
                return "ar"
            if value.startswith("en"):
                return "en"
        first = request.META.get("HTTP_ACCEPT_LANGUAGE", "").split(",")[0].strip().lower()
        if first.startswith("ar"):
            return "ar"
        if first.startswith("en"):
            return "en"
        return None

    @staticmethod
    def report_language_of(report):
        return (report.report_payload or {}).get("language") or "en"

    @classmethod
    def rendition_for(cls, report, language):
        """The report shown in `language` (see EvaluationReportRendition).
        None when the report is already in that language, or when it can't
        honestly be shown in it - a superseded report, or stored scoring
        that no longer gives the same result. Callers then show the report
        as written."""
        from django.db import IntegrityError

        from api.reports.models import EvaluationReportRendition

        if language not in cls.VIEWER_LANGUAGES or not report.report_payload:
            return None
        if cls.report_language_of(report) == language:
            return None
        existing = report.renditions.filter(language=language).first()
        if existing is not None:
            return existing
        if report.report_status != EvaluationReport.STATUS_ACTIVE:
            return None
        try:
            parts = cls._rebuild_in_language(report, language)
        except Exception:
            logger.exception("Could not build the %s rendition of report %s", language, report.report_number)
            return None
        if parts is None:
            return None
        try:
            with transaction.atomic():
                return EvaluationReportRendition.objects.create(report=report, language=language, **parts)
        except IntegrityError:
            return report.renditions.filter(language=language).first()

    @staticmethod
    def _readiness_code(payload):
        indicator = (payload.get("executive_summary") or {}).get("readiness_indicator")
        if isinstance(indicator, dict):
            return indicator.get("code")
        return indicator

    @classmethod
    def _same_outcome(cls, original, rebuilt):
        """A rendition only rewords: the score and readiness must match the
        report exactly, or it isn't the same report."""
        before = original.get("executive_summary") or {}
        after = rebuilt.get("executive_summary") or {}
        return (
            cls._readiness_code(original) == cls._readiness_code(rebuilt)
            and before.get("overall_score") == after.get("overall_score")
            and bool(before.get("overall_score_available", True)) == bool(after.get("overall_score_available", True))
        )

    @classmethod
    def _rebuild_in_language(cls, report, language):
        evaluation = report.evaluation
        original = report.report_payload or {}
        if (report.metadata or {}).get("assessment_source") == "EMPLOYER_EVALUATOR":
            if getattr(evaluation, "evaluator_rating", None) is None:
                return None
            payload, _score, _readiness = cls._compose_evaluator_payload(
                evaluation=evaluation, actor=report.generated_by, report_number=report.report_number,
                report_version=report.report_version, language=language,
            )
            parts = {
                "competency_breakdown": payload["competency_breakdown"],
                "response_evidence_summary": [],
                "human_review_flags": [],
            }
        else:
            summary = cls._get_summary(evaluation)
            composed = cls._compose_ai_report(
                evaluation=evaluation,
                summary=summary,
                report_number=report.report_number,
                stale_previous_reports=(original.get("metadata") or {}).get("stale_previous_reports", 0),
                language=language,
            )
            payload = composed.pop("report_payload")
            parts = composed
        if not cls._same_outcome(original, payload):
            logger.warning(
                "Report %s: the %s rendition gives a different result; showing the report as written.",
                report.report_number, language,
            )
            return None
        # Facts fixed when the report was written stay as written.
        for key in ("generated_at", "report_version", "audit_log", "qr_verification_url"):
            if key in original:
                payload[key] = original[key]
        original_date = (original.get("assessment_context") or {}).get("assessment_date")
        if original_date:
            payload.setdefault("assessment_context", {})["assessment_date"] = original_date
        payload["document_integrity"] = {
            "hash_algorithm": "SHA-256",
            "hash_value": cls._calculate_document_hash(payload),
        }
        payload["source_language"] = cls.report_language_of(report)
        return {"report_payload": payload, **parts}

    @classmethod
    def rendition_pdf(cls, rendition):
        """The rendition's PDF, made and stored the first time it's asked for."""
        pdf = rendition.employer_pdf
        if pdf and pdf.name and pdf.storage.exists(pdf.name):
            with pdf.open("rb") as handle:
                return handle.read()
        pdf_bytes, pdf_hash = cls._render_employer_pdf(
            report_payload=copy.deepcopy(rendition.report_payload),
            report_number=rendition.report.report_number,
        )
        rendition.pdf_hash = pdf_hash
        rendition.employer_pdf.save(f"{rendition.report.report_number}-{rendition.language}.pdf",
                                    ContentFile(pdf_bytes), save=False)
        rendition.save(update_fields=["employer_pdf", "pdf_hash", "updated_at"])
        return pdf_bytes

    @classmethod
    def localized_report_data(cls, report, language):
        """The parts of a report that hold wording, in `language` where a
        rendition exists - for the API serializer and payload exports."""
        rendition = cls.rendition_for(report, language) if language else None
        source = rendition or report
        return {
            "language": rendition.language if rendition else cls.report_language_of(report),
            "source_language": cls.report_language_of(report),
            "report_payload": source.report_payload,
            "competency_breakdown": source.competency_breakdown,
            "response_evidence_summary": source.response_evidence_summary,
            "human_review_flags": source.human_review_flags,
            "rendition": rendition,
        }

    @classmethod
    def _get_summary(cls, evaluation):
        if evaluation.session_id is None:
            raise EvaluationReportError("Report generation requires an evaluation linked to an interview session.")
        consent_agreement = evaluation.session.candidate_consent_agreement
        if not (consent_agreement and consent_agreement.status == AgreementStatus.SIGNED):
            raise EvaluationReportError("Report generation requires the candidate's consent to be signed.")
        assessment_status = cls._derive_assessment_status(evaluation)
        if assessment_status != "COMPLETED":
            raise EvaluationReportError(
                f"Report generation is only allowed for completed assessments. Current assessment status: {assessment_status}."
            )
        summary = evaluation.session_summaries.select_related("rule_set").first()
        if summary is None:
            raise EvaluationReportError("Report generation requires a scoring summary.")
        if summary.status not in {
            SessionEvaluationSummary.STATUS_EVALUATED,
            SessionEvaluationSummary.STATUS_PARTIALLY_EVALUATED,
            SessionEvaluationSummary.STATUS_REQUIRES_HUMAN_REVIEW,
            SessionEvaluationSummary.STATUS_EVALUATION_FAILED,
        }:
            raise EvaluationReportError(
                f"Report generation requires completed scoring. Current summary status: {summary.status}."
            )
        if evaluation.candidate_id is None:
            raise EvaluationReportError("Report generation requires a linked candidate.")
        return summary

    @classmethod
    def _get_readiness_record(cls, evaluation):
        try:
            return evaluation.readiness_legal_record
        except Exception:
            return None

    @classmethod
    def _build_report_number(cls, *, evaluation):
        return (
            f"ML-REPORT-{timezone.now().strftime('%Y%m%d%H%M%S%f')}-"
            f"{str(evaluation.public_id).split('-')[0].upper()}"
        )

    @classmethod
    def _mark_previous_reports_stale(cls, *, evaluation, actor):
        reports = list(evaluation.reports.filter(report_status=EvaluationReport.STATUS_ACTIVE))
        for report in reports:
            report.report_status = EvaluationReport.STATUS_SUPERSEDED
            report.last_regenerated_at = timezone.now()
            report.save(update_fields=["report_status", "last_regenerated_at", "updated_at"])
            AuditLogService.log(
                user=actor,
                action=AuditLogAction.PREVIOUS_REPORT_MARKED_STALE,
                category=AuditLogCategory.EVALUATION,
                description=f"Previous report marked stale for evaluation {evaluation.public_id}",
                resource=report,
                data={
                    "evaluation_id": str(evaluation.public_id),
                    "report_id": str(report.public_id),
                    "report_number": report.report_number,
                },
            )
        return len(reports)

    @classmethod
    def _friendly_competency_name(cls, competency_code=None, competency_name=None, language="en"):
        haystack = " ".join(
            [
                str(competency_code or "").lower(),
                str(competency_name or "").lower(),
            ]
        )
        mappings = [
            (["patient", "safety"], "Patient Safety Awareness"),
            (["hygiene"], "Hygiene Standards"),
            (["clean"], "Hygiene Standards"),
            (["sanitation"], "Hygiene Standards"),
            (["communication"], "Communication Ability"),
            (["language"], "Communication Ability"),
            (["integrity"], "Behavioral Indicators"),
            (["reliability"], "Behavioral Indicators"),
            (["behavior"], "Behavioral Indicators"),
            (["practical", "task"], "Practical Task Execution"),
            (["task", "execution"], "Practical Task Execution"),
            (["task"], "Practical Task Execution"),
            (["safety"], "Safety Awareness"),
            (["knowledge"], "Knowledge & Comprehension"),
            (["logic"], "Knowledge & Comprehension"),
            (["comprehension"], "Knowledge & Comprehension"),
            (["cognitive"], "Knowledge & Comprehension"),
            # "Psych & Professional" is a legacy skill_tags.py category, not
            # one of the 5 approved CANONICAL_COMPETENCY_DIMENSIONS - its
            # evidence is folded into Behavioral Indicators for display,
            # same governance-approved dimension as integrity/behavior
            # above, instead of surfacing as its own competency line.
            (["psych"], "Behavioral Indicators"),
            (["professional"], "Behavioral Indicators"),
            (["unmapped"], cls.GENERIC_COMPETENCY_LABEL),
        ]
        for tokens, label in mappings:
            if all(token in haystack for token in tokens):
                return cls._localize_competency_label(label, language)
        # No keyword match - falls back to a titleized version of the raw
        # code/name, which has no enumerable Arabic form (see
        # COMPETENCY_LABEL_TRANSLATIONS_AR's docstring), so it stays in
        # English even when language == "ar".
        return cls._titleize_code(competency_name or competency_code or "Readiness Competency")

    @classmethod
    def _localize_competency_label(cls, label, language):
        if language != "ar":
            return label
        if label == cls.GENERIC_COMPETENCY_LABEL:
            return cls.GENERIC_COMPETENCY_LABEL_AR
        return cls.COMPETENCY_LABEL_TRANSLATIONS_AR.get(label, label)

    @classmethod
    def _titleize_code(cls, value):
        text = re.sub(r"[_\-]+", " ", str(value or "")).strip()
        return re.sub(r"\s+", " ", text).title() if text else ""

    @classmethod
    def _normalize_text(cls, value):
        if value is None:
            return ""
        if isinstance(value, (list, tuple, set)):
            items = cls._normalize_text_list(value)
            return ", ".join(items)

        text = str(value).strip()
        if not text:
            return ""

        if "," in text:
            raw_parts = text.split(",")
            non_empty_parts = [part for part in raw_parts if part != ""]
            if non_empty_parts:
                single_char_ratio = sum(len(part.strip()) <= 1 for part in non_empty_parts) / len(non_empty_parts)
                if single_char_ratio >= 0.75:
                    text = "".join(raw_parts)

        text = re.sub(r"\s+", " ", text).strip()
        text = re.sub(r"\s+([,.;:!?])", r"\1", text)
        text = re.sub(r"\.(?:\s*[,.;:!?])+", ".", text)
        text = re.sub(r",(?:\s*[,;:!?])+", ",", text)
        text = re.sub(r"([;:!?])(?:\s*[,.;:!?])+", r"\1", text)
        text = re.sub(
            r"additional evidence is needed for identify hazards?",
            "Additional evidence is needed to identify hazards",
            text,
            flags=re.IGNORECASE,
        )
        return text

    @classmethod
    def _normalize_text_list(cls, value):
        if value is None:
            return []
        if isinstance(value, str):
            normalized = cls._normalize_text(value)
            return [normalized] if normalized else []

        items = list(value) if isinstance(value, (list, tuple, set)) else [value]
        stringified = [str(item) for item in items if item not in (None, "")]
        if stringified:
            single_char_ratio = sum(len(item.strip()) <= 1 for item in stringified) / len(stringified)
            if single_char_ratio >= 0.75:
                rebuilt = cls._normalize_text(",".join(stringified))
                return [rebuilt] if rebuilt else []

        cleaned = []
        seen = set()
        for item in items:
            normalized = cls._normalize_text(item)
            if normalized and normalized not in seen:
                seen.add(normalized)
                cleaned.append(normalized)
        return cleaned

    # The AI interpretation model is asked for a list of transcript issues
    # and, when it finds none, sometimes returns a placeholder string like
    # "none" or "None" instead of an empty list - confirmed against
    # production data (20+ interpretations returned the literal string
    # "none"). Downstream code only checked truthiness, so this placeholder
    # was treated as a real reported issue: it both leaked the literal word
    # "None"/"none" into evidence text and spuriously flagged the response
    # for human review, which factors into certificate_eligibility. Matched
    # as a whole normalized string, never a substring, so a genuine finding
    # that happens to mention "none" (e.g. "none of the required steps were
    # followed") is never misclassified as this placeholder.
    _NO_ISSUE_PLACEHOLDERS = {
        "none", "none noted", "none identified", "n/a", "na",
        "no issues", "no issues identified", "no issues identified in the transcript",
        "no clear issues", "no clear issues identified", "no transcript issues",
        "no significant issues", "no significant issues detected", "no significant issues identified",
        "no issues detected", "no major issues", "no major issues detected",
        "لا توجد مشاكل", "لا توجد مشاكل واضحة في النص",
    }

    SAFETY_CONCERN_PREFIX = "Possible safety or compliance concern"
    # A safety or compliance concern the interpreter raised, in the raw
    # reason or in the report wording; it raises the integrity risk level.
    _SAFETY_CONCERN_RE = re.compile(
        r"\b(safety|compliance)\b[^.]{0,20}\bconcern|Negative indicator evidence|unsafe or incorrect action"
        r"|ملاحظة سلامة|إجراء غير آمن", re.I,
    )

    @classmethod
    def _ai_note_message(cls, review_reason, language="en"):
        """The interpreter's review reason as the employer reads it: what the
        AI noted about the answer and how the answer was scored (HR-01,
        sample-report review 15 Dec 2026). The raw reason asked for human
        review and listed internal indicator ids; neither belongs in a
        report whose result was released automatically."""
        ar = language == "ar"
        text = review_reason or ""
        notes = []
        concern = re.search(re.escape(cls.SAFETY_CONCERN_PREFIX) + r":\s*(.+?)(?:\.\s|\.$|$)", text)
        if concern:
            detail = concern.group(1).strip()
            notes.append(f"ملاحظة سلامة محتملة سجّلها الذكاء الاصطناعي في هذه الإجابة: {detail}." if ar
                         else f"Possible safety concern noted by the AI in this answer: {detail}.")
        if "Negative indicator evidence" in text:
            notes.append("سُجّل في هذه الإجابة إجراء غير آمن أو غير صحيح." if ar
                         else "An unsafe or incorrect action was noted in this answer.")
        if "Uncertain or incomplete indicator observations" in text:
            notes.append("تعذّر التأكد بوضوح من بعض النقاط المتوقعة في هذه الإجابة، فلم تُحتسب ضمن ما أظهره المرشح." if ar
                         else "Some expected points could not be clearly confirmed in this answer, so they were not "
                              "counted as demonstrated.")
        if "Interpretation confidence" in text or "uncertainty notes" in text:
            notes.append("كانت قراءة الذكاء الاصطناعي لهذه الإجابة غير مؤكدة؛ واحتُسبت الإجابة على ما تُظهره بوضوح." if ar
                         else "The AI's reading of this answer was uncertain; the answer was scored on what it clearly shows.")
        if "Translation failed" in text:
            notes.append("تعذّرت ترجمة هذه الإجابة." if ar else "The translation of this answer failed.")
        if not notes:
            notes.append("سجّل الذكاء الاصطناعي ملاحظة على هذه الإجابة (للاطلاع فقط)." if ar
                         else "The AI recorded a note on this answer (information only).")
        return " ".join(notes)

    @classmethod
    def _is_no_issue_placeholder(cls, text):
        normalized = cls._normalize_text(text).strip().rstrip(".").lower()
        return not normalized or normalized in cls._NO_ISSUE_PLACEHOLDERS

    @classmethod
    def _join_evidence_sentences(cls, items):
        # Each item here is already a complete, punctuated sentence (e.g.
        # "X is below the required threshold.") - joining with ", " produces
        # a "sentence., Next sentence." run-on, so these join with a space
        # instead, unlike short comma-separated phrase lists elsewhere.
        return " ".join(cls._normalize_text_list(items))

    @classmethod
    def _strength_statement(cls, label, language="en"):
        if language == "ar":
            return f"أداء قوي في {label}"
        return f"Strong {label.lower()}"

    @classmethod
    def _risk_statement(cls, label, language="en"):
        if language == "ar":
            return f"تم تحديد فجوة في الجاهزية ضمن {label}"
        return f"Readiness gap identified in {label.lower()}"

    @classmethod
    def _humanize_indicator_phrase(cls, value):
        text = cls._normalize_text(value)
        text = re.sub(r"[_\-]+", " ", text).strip(" ,.;:")
        replacements = {
            "identify hazard": "identify hazards",
        }
        lowered = text.lower()
        return replacements.get(lowered, lowered or text)

    _ARABIC_SCRIPT_RE = re.compile(r"[؀-ۿ]")

    @classmethod
    def _arabic_indicator_phrases(cls, phrases):
        """Arabic renderings of indicator phrases, for Arabic reports. A
        phrase the translation service could not put into Arabic is left
        out rather than shown in English (manager's rule, 29 Nov 2026: no
        English fallback in Arabic reports). Returns (translated, dropped)."""
        from api.translation.services import TranslationService

        translated, dropped = [], 0
        for phrase in phrases:
            text = TranslationService.translate_indicator_phrase(phrase)
            if text and cls._ARABIC_SCRIPT_RE.search(text):
                if text not in translated:
                    translated.append(text)
            else:
                dropped += 1
        return translated, dropped

    @classmethod
    def _format_indicator_list(cls, items, language="en"):
        cleaned = []
        seen = set()
        for item in items:
            phrase = cls._humanize_indicator_phrase(item)
            if phrase and phrase not in seen:
                seen.add(phrase)
                cleaned.append(phrase)
        if language == "ar":
            cleaned, dropped = cls._arabic_indicator_phrases(cleaned)
            if not cleaned:
                return "بعض النقاط المتوقعة" if dropped else ""
            if dropped:
                cleaned.append("نقاط أخرى")
        if not cleaned:
            return ""
        if len(cleaned) == 1:
            return cleaned[0]
        if language == "ar":
            if len(cleaned) == 2:
                return f"{cleaned[0]} و{cleaned[1]}"
            return f"{'، '.join(cleaned[:-1])}، و{cleaned[-1]}"
        if len(cleaned) == 2:
            return f"{cleaned[0]} and {cleaned[1]}"
        return f"{', '.join(cleaned[:-1])}, and {cleaned[-1]}"

    @classmethod
    def _credit_points_text(cls, groups, language="en"):
        """The points an approved rule needs before any credit, as a phrase:
        groups joined by "and", equivalent points within a group by "or"."""
        ar = language == "ar"
        parts = []
        for group in groups or ():
            phrases = [cls._humanize_indicator_phrase(p) for p in (group.get("points") or [])]
            phrases = [p for p in phrases if p]
            if ar:
                phrases, _dropped = cls._arabic_indicator_phrases(phrases)
            if phrases:
                parts.append((" أو ".join(phrases)) if ar else " or ".join(f"“{p}”" for p in phrases))
        if not parts:
            return ""
        return ("؛ ".join(parts)) if ar else " and ".join(parts)

    @classmethod
    def _zero_score_note(cls, item, language="en"):
        """For an answer that showed some approved points but scored 0 under
        its approved rule: the score and the reason, in one sentence."""
        groups = item.get("credit_points_missing") or []
        if not groups:
            return ""
        try:
            max_score = cls._rounded_whole(item.get("max_score"))
        except Exception:
            max_score = item.get("max_score")
        points = cls._credit_points_text(groups, language)
        if language == "ar":
            return (
                f"الدرجة 0/{max_score}: وفق قاعدة الاحتساب المعتمدة لا تُمنح الإجابة أي درجة ما لم تتضمن: {points}."
                if points else
                f"الدرجة 0/{max_score}: لم تبلغ الإجابة الحد الأدنى المطلوب وفق قاعدة الاحتساب المعتمدة."
            )
        return (
            f"Scored 0/{max_score}: under the approved scoring rule an answer earns credit only if it includes "
            f"{points}."
            if points else
            f"Scored 0/{max_score}: the answer did not reach the minimum the approved scoring rule requires for credit."
        )

    @classmethod
    def _employer_evidence_finding(cls, item, language="en"):
        """The sentence scaffolding is translated, and (unlike an unmapped
        competency label - see COMPETENCY_LABEL_TRANSLATIONS_AR's docstring)
        the indicator phrases _format_indicator_list wraps are translated
        too, via TranslationService.translate_indicator_phrase - these are
        authored freely in the scoring-rule config across every role
        package (~1,500 distinct phrases system-wide), too large a set to
        hand-maintain a lookup table for the way ROLE_NAME_AR does for the
        21 role codes."""
        matched = cls._normalize_text_list(item.get("matched_indicators") or item.get("observed_indicators") or [])
        missing = cls._normalize_text_list(item.get("missing_indicators") or [])
        if matched and missing:
            # 17 Dec 2026: an answer that showed some points but scored 0
            # says so and why, in line with its Improvement Plan entry.
            zero_note = cls._zero_score_note(item, language)
            if language == "ar":
                return (
                    f"أظهر المرشح: {cls._format_indicator_list(matched, language)}. "
                    f"الأدلة المتوفرة غير كافية بشأن: {cls._format_indicator_list(missing, language)}."
                    + (f" {zero_note}" if zero_note else "")
                )
            return (
                f"Candidate demonstrated {cls._format_indicator_list(matched, language)}. "
                f"Additional evidence is needed to {cls._format_indicator_list(missing, language)}."
                + (f" {zero_note}" if zero_note else "")
            )
        if missing:
            if language == "ar":
                return f"الأدلة المتوفرة غير كافية بشأن: {cls._format_indicator_list(missing, language)}."
            return f"Additional evidence is needed to {cls._format_indicator_list(missing, language)}."
        if matched:
            if language == "ar":
                return f"أظهر المرشح: {cls._format_indicator_list(matched, language)}."
            return f"Candidate demonstrated {cls._format_indicator_list(matched, language)}."
        explanation = cls._normalize_text(item.get("explanation"))
        # The scoring explanation embeds indicator phrases in English; an
        # Arabic report uses the Arabic sentence below instead.
        if explanation and not (language == "ar" and re.search(r"[A-Za-z]{3,}", explanation)):
            return explanation
        return "تم تحديد فجوة في الجاهزية بناءً على إجابة المرشح." if language == "ar" else "Readiness gap identified from the candidate response."

    @classmethod
    def _build_competency_breakdown(cls, competency_results, language="en", critical_failure_codes=()):
        rows = []
        critical_failure_codes = {code for code in critical_failure_codes if code}
        for item in competency_results:
            has_critical_failure = item.competency_code in critical_failure_codes
            display_name = cls._friendly_competency_name(item.competency_code, item.competency_name, language=language)
            max_score = cls._decimal(item.max_score)
            completed_response_count = item.completed_response_count or 0
            if max_score <= 0:
                assessment_status = "NOT_ASSESSED"
                score_display = "غير مقيَّم" if language == "ar" else "Not Assessed"
                explanation = (
                    "لم يتم تقييم هذه الكفاءة في هذه الجلسة."
                    if language == "ar"
                    else "This competency was not assessed in this session."
                )
            elif completed_response_count <= 0:
                assessment_status = "INSUFFICIENT_EVIDENCE"
                score_display = "أدلة غير كافية" if language == "ar" else "Insufficient Evidence"
                explanation = (
                    "لم تتوفر أدلة مكتملة كافية لتقييم هذه الكفاءة."
                    if language == "ar"
                    else "There was insufficient completed evidence to assess this competency."
                )
            elif item.status == CompetencyEvaluationResult.STATUS_BELOW_THRESHOLD:
                assessment_status = item.status
                score_display = f"{cls._decimal(item.total_score)}/{max_score} ({cls._decimal(item.percentage)}%)"
                # Internal scoring thresholds must never appear in
                # employer-facing content (Knowledge Layer security spec
                # v1.1 section 3.1) - pass_threshold itself is still kept
                # on the row for internal comparisons elsewhere in this
                # file, just never spelled out in rendered prose.
                explanation = (
                    (
                        f"هذه الكفاءة دون الحد الأدنى المطلوب للدرجة المحققة {item.percentage} بالمئة."
                    )
                    if language == "ar"
                    else (
                        f"This competency is below the required threshold, with a score of {item.percentage} percent."
                    )
                )
            else:
                assessment_status = item.status
                score_display = f"{cls._decimal(item.total_score)}/{max_score} ({cls._decimal(item.percentage)}%)"
                explanation = (
                    (
                        f"حققت هذه الكفاءة {item.total_score} من {item.max_score} "
                        f"({item.percentage} بالمئة) عبر {item.completed_response_count} من الإجابات المكتملة."
                    )
                    if language == "ar"
                    else (
                        f"This competency scored {item.total_score} out of {item.max_score} "
                        f"({item.percentage} percent) across {item.completed_response_count} completed responses."
                    )
                )
            if has_critical_failure and assessment_status not in {"NOT_ASSESSED", "INSUFFICIENT_EVIDENCE"}:
                # DOC-04: points alone must not present this competency as passed.
                explanation = (
                    f"{explanation} فشل حرج في إحدى الإجابات يمنع اعتبار هذه الكفاءة ناجحة."
                    if language == "ar"
                    else f"{explanation} A critical failure in one answer means this competency is not passed."
                )
            rows.append(
                {
                    "competency_code": item.competency_code,
                    "competency_name": item.competency_name,
                    "display_name": display_name,
                    "score": cls._decimal(item.total_score),
                    "max_score": max_score,
                    "percentage": cls._decimal(item.percentage),
                    "status": item.status,
                    "assessment_status": assessment_status,
                    "score_display": score_display,
                    "response_count": item.response_count,
                    "completed_response_count": item.completed_response_count,
                    "incomplete_response_count": item.incomplete_response_count,
                    "pass_threshold": cls._decimal(item.pass_threshold),
                    "explanation": explanation,
                    "has_critical_failure": has_critical_failure,
                }
            )
        return cls._merge_rows_by_display_name(rows, language=language)

    @classmethod
    def _merge_rows_by_display_name(cls, rows, language="en"):
        """Some raw competency_code values intentionally share one
        display label (see _friendly_competency_name - legacy
        behavior_integrity and psych_professional both read as
        "Behavioral Indicators") so this table never shows two rows with
        the same name and different scores. Rows are combined per
        display_name; anything with no collision passes through as-is."""
        grouped = {}
        for row in rows:
            grouped.setdefault(row["display_name"], []).append(row)
        merged = []
        for group in grouped.values():
            merged.append(group[0] if len(group) == 1 else cls._merge_competency_rows(group, language=language))
        return merged

    @classmethod
    def _merge_competency_rows(cls, group, language="en"):
        total_score = sum(row["score"] or 0 for row in group)
        total_max = sum(row["max_score"] or 0 for row in group)
        response_count = sum(row["response_count"] or 0 for row in group)
        completed_response_count = sum(row["completed_response_count"] or 0 for row in group)
        incomplete_response_count = sum(row["incomplete_response_count"] or 0 for row in group)
        pass_threshold = max((row["pass_threshold"] or 0) for row in group)
        percentage = cls._decimal(round(total_score / total_max * 100, 2)) if total_max else 0.0

        # Most severe assessment_status among the group wins, rather than
        # averaging a failure away - a below-threshold sub-dimension
        # still reads as below-threshold once merged.
        severity = (
            CompetencyEvaluationResult.STATUS_BELOW_THRESHOLD,
            "INSUFFICIENT_EVIDENCE",
            "NOT_ASSESSED",
        )
        assessment_status = next(
            (s for s in severity if any(row["assessment_status"] == s for row in group)),
            None,
        )
        if assessment_status is None:
            # No row hit a severity case (e.g. both are MEETS_THRESHOLD/
            # EVALUATED) - they're computed the same way for the same
            # evaluation/rule_set, so they should already agree; take the
            # first one rather than assuming a specific "passing" constant.
            assessment_status = group[0]["assessment_status"]

        if assessment_status == "NOT_ASSESSED":
            score_display = "غير مقيَّم" if language == "ar" else "Not Assessed"
            explanation = (
                "لم يتم تقييم هذه الكفاءة في هذه الجلسة."
                if language == "ar"
                else "This competency was not assessed in this session."
            )
        elif assessment_status == "INSUFFICIENT_EVIDENCE":
            score_display = "أدلة غير كافية" if language == "ar" else "Insufficient Evidence"
            explanation = (
                "لم تتوفر أدلة مكتملة كافية لتقييم هذه الكفاءة."
                if language == "ar"
                else "There was insufficient completed evidence to assess this competency."
            )
        elif assessment_status == CompetencyEvaluationResult.STATUS_BELOW_THRESHOLD:
            score_display = f"{total_score}/{total_max} ({percentage}%)"
            explanation = (
                (
                    f"هذه الكفاءة دون الحد الأدنى المطلوب للدرجة المحققة {percentage} بالمئة."
                )
                if language == "ar"
                else (
                    f"This competency is below the required threshold, with a score of {percentage} percent."
                )
            )
        else:
            score_display = f"{total_score}/{total_max} ({percentage}%)"
            explanation = (
                (
                    f"حققت هذه الكفاءة {total_score} من {total_max} "
                    f"({percentage} بالمئة) عبر {completed_response_count} من الإجابات المكتملة."
                )
                if language == "ar"
                else (
                    f"This competency scored {total_score} out of {total_max} "
                    f"({percentage} percent) across {completed_response_count} completed responses."
                )
            )

        return {
            "competency_code": "+".join(sorted({row["competency_code"] for row in group if row["competency_code"]})),
            "competency_name": group[0]["display_name"],
            "display_name": group[0]["display_name"],
            "score": total_score,
            "max_score": total_max,
            "percentage": percentage,
            "status": assessment_status,
            "assessment_status": assessment_status,
            "score_display": score_display,
            "response_count": response_count,
            "completed_response_count": completed_response_count,
            "incomplete_response_count": incomplete_response_count,
            "pass_threshold": pass_threshold,
            "explanation": explanation,
            "has_critical_failure": any(row.get("has_critical_failure") for row in group),
        }

    @classmethod
    def _build_evaluator_rating(cls, evaluation):
        """The evaluator's manual 0-100 ratings on the 5 approved
        CANONICAL_COMPETENCY_DIMENSIONS, pulled live at generation time
        (same idiom as identity_verified being pulled live from the
        session) - None if no rating has been submitted yet. Snapshotted
        into report_payload like everything else here, so a later
        rating/resubmission only shows up on a freshly generated report,
        consistent with report immutability. psych_professional is
        deliberately omitted - see EvaluatorRating's docstring in
        api/evaluations/models.py. behavior_integrity is kept here (raw
        score, used by _derive_authoritative_score) alongside its derived
        Risk Level for display - see behavioral_risk_level()."""
        rating = getattr(evaluation, "evaluator_rating", None)
        if rating is None:
            return None
        from api.evaluations.evaluator_rating_services import behavioral_risk_level, calculate_response_consistency

        return {
            "safety_awareness": rating.safety_awareness,
            "hygiene": rating.hygiene,
            "communication": rating.communication,
            "behavior_integrity": rating.behavior_integrity,
            "behavioral_risk_level": behavioral_risk_level(rating.behavior_integrity),
            "task_execution": rating.task_execution,
            "consistency": calculate_response_consistency(evaluation, fallback_rating=rating),
            "rated_by_name": rating.rated_by.get_full_name() if rating.rated_by else None,
            "rated_at": rating.rated_at.isoformat() if rating.rated_at else None,
            "comments": rating.comments,
        }

    @classmethod
    def _derive_authoritative_score(cls, *, is_scheduled_interview, summary, evaluator_rating_payload, base_score_available, language="en"):
        """Which score is headline for the report. AI Interview mode is
        unchanged - the rule-engine score is always authoritative. Scheduled
        Interview mode requires an evaluator rating to have a headline score
        at all (certificate_eligibility enforces the same gate before a
        certificate can issue) - the AI score is still always surfaced
        alongside it as supporting evidence, per EvaluatorRating's own
        "never blended, always both visible" design principle."""
        ai_value = cls._rounded_whole(summary.overall_percentage)
        ai_secondary = {
            "source": "AI_ASSESSMENT",
            "value": ai_value,
            "display": f"{ai_value}%",
            "label": "درجة تقييم الذكاء الاصطناعي (مرجعية)" if language == "ar" else "AI Assessment Score (Reference)",
        }
        if not is_scheduled_interview:
            return {
                "value": ai_value,
                "available": base_score_available,
                "source": "AI_ASSESSMENT",
                "unavailable_reason": None if base_score_available else "ASSESSMENT_INCOMPLETE",
                "secondary": None,
            }
        if evaluator_rating_payload is None:
            return {
                "value": None,
                "available": False,
                "source": None,
                "unavailable_reason": "EVALUATOR_RATING_PENDING",
                "secondary": ai_secondary if base_score_available else None,
            }
        pools = evaluator_rating_payload
        # The approved employer-led headline is the equal average of four
        # fields. Behavioral Indicators and Consistency remain separate.
        dimension_scores = [
            pools[key]
            for key in ("safety_awareness", "hygiene", "communication", "task_execution")
            if pools.get(key) is not None
        ]
        average = round(sum(dimension_scores) / len(dimension_scores)) if dimension_scores else 0
        return {
            "value": average,
            "available": base_score_available,
            "source": "EVALUATOR_ASSESSMENT",
            "unavailable_reason": None if base_score_available else "ASSESSMENT_INCOMPLETE",
            "secondary": ai_secondary,
        }

    @classmethod
    def _credit_points_missing(cls, result):
        """For an answer scored 0 that still showed some approved points: the
        Must Include points (bank order, as groups of equivalent points) its
        approved rule requires before any credit, which the answer did not
        show. [] for any other answer. Manager review of the AI-Led sample
        reports, 17 Dec 2026: the Evidence Summary and Improvement Plan must
        agree with the candidate's actual answer and its recorded score."""
        from api.evaluations import rubric_specs

        try:
            if result.score is None or Decimal(str(result.score)) != 0 or result.critical_failure:
                return []
        except Exception:
            return []
        matched_set = {str(i).strip().lower() for i in (result.matched_indicators or []) if str(i).strip()}
        if not matched_set or not result.rule_id:
            return []
        expected = []
        for item in result.rule.expected_indicators or []:
            if isinstance(item, dict):
                item = item.get("code") or item.get("indicator") or item.get("name") or item.get("value")
            if item not in (None, "") and str(item).strip():
                expected.append(str(item).strip())
        ordinals = [n for n, phrase in enumerate(expected, start=1) if phrase.lower() in matched_set]
        question_code = (result.metadata or {}).get("question_code") or result.rule.question_code or ""
        version = getattr(result.rule_set, "question_set_version", "") or ""
        if not (ordinals and question_code and version):
            return []
        groups = rubric_specs.credit_groups_missing(version, question_code, ordinals)
        return [
            {"ordinals": group, "points": [expected[o - 1] for o in group if 0 < o <= len(expected)]}
            for group in groups
        ]

    @classmethod
    def _build_response_evidence(cls, response_results, language="en"):
        rows = []
        for result in response_results:
            response = result.response
            translation = getattr(response, "translation_artifact", None)
            interpretation = getattr(response, "ai_interpretation", None)
            evaluation_input = getattr(response, "evaluation_input_artifact", None)
            rows.append(
                {
                    "question_id": str(result.question.public_id),
                    # The bank question behind the answer: its approved task
                    # and procedure drive gap-specific training (12 Dec 2026).
                    "question_code": getattr(getattr(result.question, "question_template", None), "question_code", "") or "",
                    "candidate_response_id": str(response.public_id),
                    "question_order": result.question.question_order,
                    "question_type": (
                        getattr(result.rule, "question_type", "")
                        or getattr(getattr(result.question, "question_template", None), "question_type", "")
                    ),
                    "competency_code": result.competency_code,
                    "competency_name": result.competency_name,
                    "display_name": cls._friendly_competency_name(result.competency_code, result.competency_name, language=language),
                    "question_text": result.question.question_text,
                    "score": cls._decimal(result.score),
                    "max_score": cls._decimal(result.max_score),
                    "percentage": cls._decimal(result.percentage),
                    "observed_indicators": result.observed_indicators,
                    "matched_indicators": result.matched_indicators,
                    "missing_indicators": result.missing_indicators,
                    # An answer that showed some points but scored 0: the
                    # points the approved rule needs before any credit
                    # (17 Dec 2026; explains the score, never changes it).
                    "credit_points_missing": cls._credit_points_missing(result),
                    "required_indicators_passed": result.passed_required_indicators,
                    "critical_failure": result.critical_failure,
                    "critical_indicators_detected": (
                        cls._critical_hits_from_explanation(result.explanation) if result.critical_failure else []
                    ),
                    "requires_human_review": result.requires_human_review,
                    "explanation": localize_scoring_explanation(result.explanation, language),
                    "rule_set_version": result.rule_set.version,
                    "traceability": {
                        "transcript_status": response.stt_status,
                        "transcript_language": response.transcript_language,
                        "transcript_reference": {
                            "response_id": str(response.public_id),
                            "has_transcript": bool(response.transcript),
                            "confidence": cls._decimal(response.stt_confidence) if response.stt_confidence is not None else None,
                        },
                        "translation_reference": {
                            "status": getattr(translation, "status", response.translation_status),
                            "provider": getattr(translation, "provider", response.translation_provider),
                            "target_language": getattr(translation, "target_language", response.translation_target_language),
                        },
                        "interpretation_reference": {
                            "status": getattr(interpretation, "status", response.interpretation_status),
                            "provider": getattr(interpretation, "provider", ""),
                            "confidence_score": cls._decimal(getattr(interpretation, "confidence_score", None))
                            if getattr(interpretation, "confidence_score", None) is not None
                            else None,
                        },
                        "evaluation_input_reference": {
                            "source_interpretation_status": getattr(evaluation_input, "source_interpretation_status", ""),
                            "requires_human_review": getattr(evaluation_input, "requires_human_review", False),
                            "review_reason": getattr(evaluation_input, "review_reason", ""),
                        },
                    },
                }
            )
        return rows

    # Why a result has no certificate, per certificate_eligibility code
    # (English, Arabic). "Not included" codes are a package/tier fact, not
    # a judgement on the candidate.
    CERTIFICATE_NOT_INCLUDED = {
        "SCREENING_NO_CERTIFICATE": ("Not included – a Screening assessment does not include a certificate",
                                     "غير مشمولة – لا يتضمن التقييم المبدئي شهادة"),
        "CERTIFICATE_DISABLED": ("Not included – the certificate is not part of this package",
                                 "غير مشمولة – الشهادة ليست ضمن هذه الباقة"),
    }
    CERTIFICATE_NOT_ELIGIBLE_REASONS = {
        "NOT_READY": ("the result is Not Ready", "النتيجة «غير جاهز»"),
        "REQUIRED_COMPETENCY_BELOW_THRESHOLD": ("a required competency is below its pass mark",
                                                "كفاءة مطلوبة دون حد النجاح"),
        "INCOMPLETE": ("the evidence is insufficient for a complete result", "الأدلة غير كافية لنتيجة مكتملة"),
        "INSUFFICIENT_COMPETENCY_COVERAGE": ("not every required competency was assessed",
                                             "لم تُقيَّم جميع الكفاءات المطلوبة"),
        "SUMMARY_REQUIRED": ("the assessment has not been scored", "لم يُحتسب التقييم بعد"),
        "QUALITY_BELOW_THRESHOLD": ("the assessment quality is below the required level",
                                    "جودة التقييم دون المستوى المطلوب"),
        "HUMAN_REVIEW_PENDING": ("the result is awaiting human review", "النتيجة بانتظار المراجعة البشرية"),
        "EVALUATOR_RATING_PENDING": ("the evaluator has not rated the assessment yet",
                                     "لم يقيّم المقيّم التقييم بعد"),
        "VERIFICATION_FAILED": ("the candidate's identity was not verified", "لم يُتحقق من هوية المرشح"),
        "COMPLETION_UNVERIFIED": ("the assessment was not completed", "لم يكتمل التقييم"),
        "CONSENT_REQUIRED": ("the candidate's consent is not signed", "لم يوقّع المرشح على الموافقة"),
    }

    @classmethod
    def _certificate_eligibility_block(cls, evaluation, summary, language="en"):
        """Certificate eligibility as the certificate gate decides it, for the
        Executive Summary (manager's sample-report review, 15 Dec 2026):
        eligible (and the certificate number once issued), not included in
        the package, or not eligible with the gate's reason."""
        from api.evaluations.certificate_services import certificate_eligibility

        ar = language == "ar"
        try:
            eligible, code = certificate_eligibility(evaluation, summary)
        except Exception:  # never let the eligibility line block a report
            return None
        if eligible:
            certificate = Certificate.objects.filter(evaluation=evaluation).first()
            number = getattr(certificate, "certificate_id", "") or ""
            if number:
                display = f"مؤهل – صدرت الشهادة {number}" if ar else f"Eligible – certificate {number} issued"
            else:
                display = "مؤهل للحصول على الشهادة" if ar else "Eligible for a certificate"
            # Manager's review of the sample reports, 15 Dec 2026: a Partially
            # Ready certificate (Rulebook: certificates go to Ready and
            # Partially Ready, stating the gaps) says so here, with the gaps
            # the certificate itself states - including a Critical answer
            # scored 0 (OUT-07), which caps the result at Partially Ready.
            from api.evaluations.certificate_services import _readiness_gaps

            try:
                gaps = _readiness_gaps(evaluation, summary, language)
            except Exception:
                gaps = []
            if gaps:
                joined = "، ".join(gaps) if ar else ", ".join(gaps)
                display += (
                    f" بمستوى «جاهز جزئيًا»؛ تذكر الشهادة الفجوات التي تحتاج إلى تدريب: {joined}."
                    if ar else
                    f" as Partially Ready; the certificate states the gaps that need training: {joined}."
                )
            return {"eligible": True, "code": code, "certificate_id": number, "display": display, "gaps": gaps}
        if code in cls.CERTIFICATE_NOT_INCLUDED:
            return {"eligible": False, "code": code, "certificate_id": "",
                    "display": cls.CERTIFICATE_NOT_INCLUDED[code][1 if ar else 0]}
        reason = cls.CERTIFICATE_NOT_ELIGIBLE_REASONS.get(code)
        why = reason[1 if ar else 0] if reason else ""
        display = ("غير مؤهل" if ar else "Not eligible") + (f" – {why}" if why else "")
        return {"eligible": False, "code": code, "certificate_id": "", "display": display}

    @classmethod
    def _actual_human_review_required(cls, evaluation, summary, human_review_flags=None):
        """Management decision A1 point 5 (9 Dec 2026): "Human Review
        Required" shows whether the result is actually held for review - the
        evaluation's own review status, or a summary awaiting review - not
        whether the AI or the scoring engine left a note. Those notes stay in
        human_review_flags and are shown as information only.

        Sample-report review, 15 Dec 2026: a genuine technical trigger (a
        failed translation, an item with no usable answer) also makes it
        required, by the same rule the Candidate Comparison and the
        Requires Attention queue use (api/dashboard/review_triggers.py), so
        the report and the comparison always agree."""
        from api.dashboard.review_triggers import has_technical_trigger

        held = bool(getattr(evaluation, "is_held_for_review", False))
        return (
            held
            or summary.status == SessionEvaluationSummary.STATUS_REQUIRES_HUMAN_REVIEW
            or has_technical_trigger(human_review_flags)
        )

    @classmethod
    def _result_processing(cls, evaluation, summary, human_review_flags, *, scheduled, language="en"):
        """The Assessment Context row that says how the result was produced.

        Manager review of the AI-Led sample reports, 17 Dec 2026 (Option B):
        an AI-Led Assessment report carries no Human Review or manual
        evaluator wording. Its row is "Result Processing: Fully automatic
        AI-Led Assessment result." A genuine technical issue (a failed
        translation, an answer not captured) is stated as such - the items
        concerned are not scored - never as a human review. A scheduled
        evaluation keeps its Human Review row (the evaluator's rating)."""
        from api.dashboard.review_triggers import technical_flags
        from api.evaluations.human_review_services import review_record

        ar = language == "ar"
        record = review_record(evaluation, language)
        label = record.get("label") or ("المراجعة البشرية" if ar else "Human Review")
        if scheduled:
            required = cls._actual_human_review_required(evaluation, summary, human_review_flags)
            display = ("المراجعة البشرية مطلوبة" if ar else "Human review required") if required else record["display"]
            return {"label": label, "display": display, "technical_issue": False}
        issues = technical_flags(human_review_flags)
        if not issues:
            return {"label": label, "display": record["display"], "technical_issue": False}
        failed = sum(1 for flag in issues if flag.get("flag_type") == "translation_issue")
        missing = len(issues) - failed
        parts = []
        if failed:
            parts.append(f"تعذّرت ترجمة {failed} من الإجابات" if ar else f"the translation of {failed} answer(s) failed")
        if missing:
            parts.append(f"لم تُسجَّل إجابة صالحة لـ{missing} من البنود" if ar
                         else f"no usable answer was captured for {missing} item(s)")
        joined = "؛ ".join(parts) if ar else "; ".join(parts)
        display = (
            f"{record['display']} سُجّلت مشكلة تقنية: {joined}، ولم تُحتسب درجة البنود المعنية." if ar
            else f"{record['display']} Technical issue recorded: {joined}; the items concerned were not scored."
        )
        return {"label": label, "display": display, "technical_issue": True}

    @classmethod
    def _build_human_review_flags(cls, *, evaluation, summary, response_results, competency_results, language="en"):
        """Every message this method writes itself is in the report's
        language (the dashboard shows them as review notes). Raw external
        text it passes through - rule-engine reasons, transcript issues,
        translation errors - stays as recorded, per the same policy as
        _employer_evidence_finding."""
        flags = []
        for failure in summary.critical_failures:
            competency = cls._friendly_competency_name(
                failure.get("competency_code"),
                failure.get("competency_name"),
                language=language,
            )
            fallback_message = (
                f"لم يتم استيفاء دليل الجاهزية المطلوب لـ {competency}."
                if language == "ar"
                else f"Required readiness evidence was not met for {competency}."
            )
            flags.append(
                {
                    "flag_type": "critical_failure",
                    "severity": "high",
                    "source": "scoring_engine",
                    "candidate_response_id": failure.get("response_id"),
                    "message": cls._normalize_text(failure.get("reason")) or fallback_message,
                    "requires_review": True,
                }
            )
        for result in response_results:
            response = result.response
            evaluation_input = getattr(response, "evaluation_input_artifact", None)
            interpretation = getattr(response, "ai_interpretation", None)
            raw_review = cls._normalize_text(getattr(evaluation_input, "review_reason", ""))
            if result.requires_human_review:
                flags.append(
                    {
                        "flag_type": "low_confidence_interpretation",
                        "severity": "medium",
                        "source": "ai_processing",
                        "candidate_response_id": str(response.public_id),
                        # HR-01 / HR-02: an AI note is information only. It is
                        # worded as such, never as "needs human review", and
                        # never shows internal indicator ids.
                        "message": cls._ai_note_message(raw_review, language),
                        "raw_message": raw_review,
                        "requires_review": True,
                    }
                )
            transcript_issues = []
            if interpretation is not None:
                transcript_issues = interpretation.structured_output.get("transcript_issues", []) if interpretation.structured_output else []
            transcript_issues = [
                issue for issue in cls._normalize_text_list(transcript_issues)
                if not cls._is_no_issue_placeholder(issue)
            ]
            if transcript_issues:
                flags.append(
                    {
                        "flag_type": "transcript_issue",
                        "severity": "medium",
                        "source": "ai_processing",
                        "candidate_response_id": str(response.public_id),
                        "message": ", ".join(transcript_issues),
                        "requires_review": True,
                    }
                )
            if response.translation_status == "FAILED":
                flags.append(
                    {
                        "flag_type": "translation_issue",
                        "severity": "medium",
                        "source": "translation",
                        "candidate_response_id": str(response.public_id),
                        "message": cls._normalize_text(response.translation_error)
                        or ("تعذّرت ترجمة الإجابة؛ يلزم أن يراجعها شخص." if language == "ar"
                            else "The answer's translation failed; a person needs to check it."),
                        "requires_review": True,
                    }
                )
            if not result.passed_required_indicators:
                flags.append(
                    {
                        "flag_type": "missing_required_indicator",
                        "severity": "high",
                        "source": "scoring_engine",
                        "candidate_response_id": str(response.public_id),
                        "message": (
                            f"يلزم مزيد من الأدلة لسؤال التقييم رقم {result.question.question_order}."
                            if language == "ar"
                            else f"Additional evidence is required for assessment question {result.question.question_order}."
                        ),
                        "requires_review": True,
                    }
                )
            if not response.transcript and not response.text_response:
                flags.append(
                    {
                        "flag_type": "incomplete_response",
                        "severity": "medium",
                        "source": "session",
                        "candidate_response_id": str(response.public_id),
                        "message": (
                            "لم تُسجَّل إجابة صالحة لهذا البند من التقييم."
                            if language == "ar"
                            else "No usable response was captured for this assessment item."
                        ),
                        "requires_review": True,
                    }
                )
        for item in competency_results:
            if item.status == CompetencyEvaluationResult.STATUS_BELOW_THRESHOLD:
                competency = cls._friendly_competency_name(item.competency_code, item.competency_name, language=language)
                flags.append(
                    {
                        "flag_type": "below_threshold_competency",
                        "severity": "medium",
                        "source": "scoring_engine",
                        "candidate_response_id": "",
                        "message": (
                            f"{competency} دون الحد المطلوب."
                            if language == "ar"
                            else f"{competency} is below the required threshold."
                        ),
                        "requires_review": True,
                    }
                )
        return flags

    @classmethod
    def _build_report_payload(
        cls,
        *,
        evaluation,
        summary,
        report_number,
        competency_breakdown,
        response_evidence_summary,
        human_review_flags,
        stale_previous_reports,
        language,
    ):
        candidate = evaluation.candidate
        session = evaluation.session
        is_scheduled_interview = bool(session and session.is_scheduled_interview)
        evaluator_rating_payload = cls._build_evaluator_rating(evaluation)
        readiness_record = cls._get_readiness_record(evaluation)
        readiness_indicator = cls._report_readiness_indicator(evaluation, readiness_record)
        readiness_reason = cls._get_readiness_reason(evaluation, readiness_record)
        override_triggered = cls._get_override_triggered(evaluation, readiness_record)
        rule_engine_version = cls._get_rule_engine_version(readiness_record)
        assessment_status = cls._derive_assessment_status(evaluation)
        generated_at = timezone.now()
        zero_scored_critical = cls._zero_scored_critical(evaluation, summary, session)
        safety_concerns = cls._safety_concerns(evaluation, summary)
        evidence_summary = cls._build_evidence_summary(
            response_evidence_summary=response_evidence_summary,
            competency_breakdown=competency_breakdown,
            critical_failures=summary.critical_failures,
            safety_concerns=safety_concerns,
            language=language,
        )
        risk_indicators = cls._build_risk_indicators(
            competency_breakdown=competency_breakdown,
            response_evidence_summary=response_evidence_summary,
            human_review_flags=human_review_flags,
            critical_failures=summary.critical_failures,
            language=language,
        )
        improvement_plan = cls._build_improvement_plan(
            readiness_indicator=readiness_indicator,
            competency_breakdown=competency_breakdown,
            risk_indicators=risk_indicators,
            critical_failures=summary.critical_failures,
            language=language,
            role_code=getattr(session, "role_code", "") or "",
            response_evidence_summary=response_evidence_summary,
            session=session,
            zero_scored_critical=zero_scored_critical,
            safety_concerns=safety_concerns,
        )
        # Management review, 10 Dec 2026: every indicator agrees with the
        # gap cards - risk level, competency status, strengths and risks.
        cls._align_indicators_with_gaps(
            improvement_plan=improvement_plan,
            risk_indicators=risk_indicators,
            competency_breakdown=competency_breakdown,
            evidence_summary=evidence_summary,
            zero_scored_critical=zero_scored_critical,
            safety_concerns=safety_concerns,
            language=language,
        )
        gap_risk_keys = {training.DIMENSION_TO_RISK_KEY.get(card.get("dimension")) for card in improvement_plan}
        top_strengths, top_risks = cls._derive_top_strengths_and_risks(
            competency_breakdown=competency_breakdown,
            critical_failures=summary.critical_failures,
            language=language,
            gap_risk_keys=gap_risk_keys,
        )
        top_risks, strengths_note = cls._gap_specific_risks(
            improvement_plan=improvement_plan, top_strengths=top_strengths, top_risks=top_risks, language=language,
        )
        earlier_rule_note = cls._earlier_rule_note(
            readiness_indicator=readiness_indicator, summary=summary, improvement_plan=improvement_plan,
            zero_scored_critical=zero_scored_critical, language=language,
        )
        improvement_evidence_limits = cls._build_improvement_evidence_limits(
            competency_breakdown=competency_breakdown,
            risk_indicators=risk_indicators,
            critical_failures=summary.critical_failures,
            language=language,
            role_code=getattr(session, "role_code", "") or "",
            session=session,
        )
        # The rule engine also overrides when a non-critical competency is
        # below its pass mark (READY -> PARTIALLY_READY). Only an actual
        # critical failure is reported as an unmet critical requirement.
        critical_override = bool(override_triggered and summary.critical_failures)
        employer_message = cls._build_employer_readiness_message(
            readiness_indicator=readiness_indicator,
            risk_indicators=risk_indicators,
            override_triggered=critical_override,
            language=language,
            has_gaps=bool(improvement_plan),
            gap_names=[card.get("competency") for card in improvement_plan or [] if card.get("competency")],
        )
        suggested_action, suggested_action_display = cls._derive_suggested_action(
            readiness_indicator=readiness_indicator,
            override_triggered=critical_override,
            language=language,
            has_gaps=bool(improvement_plan),
        )
        assessment_completeness = cls._derive_assessment_completeness(summary)
        reliability, reliability_factors = cls._derive_evaluation_reliability(
            session=session,
            summary=summary,
            human_review_flags=human_review_flags,
            response_evidence_summary=response_evidence_summary,
            language=language,
        )
        assessment_quality = cls._derive_assessment_quality(
            session=session,
            summary=summary,
            human_review_flags=human_review_flags,
            response_evidence_summary=response_evidence_summary,
            language=language,
        )
        consent_summary = cls._build_consent_summary(session, language=language)
        identity_verification = cls._build_identity_verification_summary(session, language=language)
        candidate_snapshot = cls._build_candidate_snapshot(candidate, session)
        evaluation_bands = cls._build_evaluation_bands(
            competency_breakdown=competency_breakdown,
            response_evidence_summary=response_evidence_summary,
            overall_percentage=summary.overall_percentage,
        )
        assessment_methodology = cls._build_assessment_methodology(language=language)
        critical_competency_status = cls._build_critical_competency_status(
            competency_breakdown=competency_breakdown,
            risk_indicators=risk_indicators,
            language=language,
            role_code=session.role_code,
            session=session,
            improvement_plan=improvement_plan,
        )
        required_competency_coverage = cls._build_required_competency_coverage(
            role_code=session.role_code,
            critical_competency_status=critical_competency_status,
            language=language,
            session=session,
        )
        competency_coverage = cls._derive_competency_coverage(critical_competency_status)
        overall_score_available = (
            assessment_completeness >= 100
            and competency_coverage >= cls._minimum_assessed_competencies(session.role_code)
        )
        score_result = cls._derive_authoritative_score(
            is_scheduled_interview=is_scheduled_interview,
            summary=summary,
            evaluator_rating_payload=evaluator_rating_payload,
            base_score_available=overall_score_available,
            language=language,
        )
        role_fit = cls._build_role_fit_summary(
            evaluation=evaluation,
            overall_percentage=summary.overall_percentage,
            evaluation_bands=evaluation_bands,
        )
        audit_log = cls._build_audit_log_stub(evaluation=evaluation, generated_at=generated_at)
        qr_verification_url = cls._build_qr_verification_url(report_number=report_number)

        payload = {
            "language": language,
            "classification": cls.CLASSIFICATION_AR if language == "ar" else cls.CLASSIFICATION,
            "report_name": cls.REPORT_NAME_AR if language == "ar" else cls.REPORT_NAME,
            "report_version": cls.REPORT_VERSION,
            "api_schema_version": cls.API_SCHEMA_VERSION,
            "assessment_framework_version": cls.ASSESSMENT_FRAMEWORK_VERSION,
            "rule_engine_version": rule_engine_version,
            "role_profile_version": cls._derive_role_profile_version(session),
            "report_status": cls._display_report_status(EvaluationReport.STATUS_ACTIVE, language=language),
            "generated_at": generated_at.isoformat(),
            "generated_by": cls.GENERATED_BY_AR if language == "ar" else cls.GENERATED_BY,
            "legal_record_id": cls._get_readiness_record_id(evaluation),
            "legal_disclaimer": cls.LEGAL_DISCLAIMER_AR if language == "ar" else cls.LEGAL_DISCLAIMER,
            "document_integrity": {
                "hash_algorithm": "SHA-256",
                "hash_value": "",
            },
            "assessment_context": {
                "candidate_reference": cls._build_candidate_reference(candidate),
                "candidate_name": candidate_snapshot["full_name"],
                "candidate_email": candidate_snapshot["email"],
                "candidate_passport_id": candidate_snapshot["passport_id"],
                "assessment_session_id": str(session.public_id),
                "assessment_status": cls._localize_assessment_status(assessment_status, language),
                "target_role": cls._localized_target_role(session, evaluation, language),
                "role_profile_version": cls._derive_role_profile_version(session),
                "assessment_type": "تقييم ما قبل التوظيف" if language == "ar" else "Pre-Employment Readiness",
                "assessment_language": cls._display_language(session.ui_language or evaluation.candidate_preferred_language, language=language),
                "assessment_mode": (
                    ("مقابلة مجدولة (يجريها مقيّم)" if language == "ar" else "Scheduled Interview (Evaluator-Conducted)")
                    if is_scheduled_interview
                    else ("مقابلة يقودها الذكاء الاصطناعي" if language == "ar" else "AI-Led Interview")
                ),
                "assessment_date": (session.ended_at or generated_at).date().isoformat(),
                "assessment_duration_minutes": cls._derive_assessment_duration_minutes(session),
                "assessment_duration_seconds": cls._derive_assessment_duration_seconds(session),
                "assessment_duration_display": cls._duration_display(
                    session, answered=summary.total_response_count, language=language,
                ),
                "duration_ratio_percent": int(round(cls._derive_duration_ratio(session) * 100)),
                "assessment_completeness": assessment_completeness,
                "assessment_quality": assessment_quality,
                "assessment_coverage": cls._derive_assessment_coverage(critical_competency_status),
                "competencies_assessed_count": competency_coverage,
                "competencies_required_count": len(critical_competency_status),
                "competencies_minimum_required": cls._minimum_assessed_competencies(session.role_code),
                "required_competency_coverage": required_competency_coverage,
                "human_review_required": cls._actual_human_review_required(evaluation, summary, human_review_flags),
                # HR-02 (15 Dec 2026): whether a person actually reviewed it.
                "human_review_record": review_record(evaluation, language),
                # The Assessment Context row (17 Dec 2026): "Result
                # Processing" on an AI-Led Assessment, "Human Review" only on
                # a scheduled evaluation.
                "result_processing": cls._result_processing(
                    evaluation, summary, human_review_flags, scheduled=is_scheduled_interview, language=language,
                ),
                # AI and scoring notes stay listed for the reader, marked as
                # information only; they do not mean the result is held.
                "human_review_notes_count": len(human_review_flags),
            },
            "executive_summary": {
                "readiness_indicator": readiness_indicator,
                "overall_score": score_result["value"],
                "overall_score_display": cls._derive_overall_score_display(
                    overall_percentage=score_result["value"],
                    overall_score_available=score_result["available"],
                    unavailable_reason=score_result["unavailable_reason"],
                    language=language,
                ),
                "overall_score_available": score_result["available"],
                "score_source": score_result["source"],
                "overall_score_unavailable_reason": score_result["unavailable_reason"],
                "secondary_score": score_result["secondary"],
                "readiness_reason": {
                    "employer_message": employer_message,
                    "internal_reason": readiness_reason,
                },
                "override_triggered": override_triggered,
                "critical_override": critical_override,
                "override_details": {
                    "triggered": override_triggered,
                    "rule": ("critical_requirement_override" if critical_override
                             else "competency_threshold_override" if override_triggered else None),
                    "impact": "readiness_indicator_takes_precedence_over_overall_score" if override_triggered else None,
                },
                "top_strengths": top_strengths,
                "top_risks": top_risks,
                "strengths_note": strengths_note,
                "top_source": "محرك القواعد - ترتيب درجات الكفاءة" if language == "ar" else "Rule Engine - competency score ranking",
                "suggested_action": suggested_action,
                "suggested_action_display": suggested_action_display,
                # A result scored before OUT-07 keeps its stored outcome; the
                # note says what the current rule would give (A1 point 4).
                "earlier_rule_note": earlier_rule_note,
                # Identity verification is a separate control, not part of
                # the competency readiness result (management review 10 Dec).
                "identity_status": identity_verification["status_display"],
                "identity_note": identity_verification["readiness_note"],
                "certificate_eligibility": cls._certificate_eligibility_block(evaluation, summary, language),
                "assessment_scope": "تقييم جاهزية القوى العاملة لما قبل التوظيف فقط" if language == "ar" else "Pre-employment Workforce Readiness Only",
                "evaluation_reliability": reliability,
                "reliability_factors": reliability_factors,
            },
            "assessment_methodology": assessment_methodology,
            "critical_competency_status": critical_competency_status,
            "risk_indicators": risk_indicators,
            "evidence_summary": evidence_summary,
            "improvement_plan": improvement_plan,
            "improvement_plan_note": training.plan_note(language) if improvement_plan else "",
            "improvement_care_notice": (
                training.care_notice(getattr(session, "role_code", "") or "", language) if improvement_plan else ""
            ),
            "improvement_evidence_limits": improvement_evidence_limits,
            "improvement_evidence_limits_note": (
                training.evidence_limits_note(language) if improvement_evidence_limits else ""
            ),
            "data_processing_consent": consent_summary,
            "candidate_snapshot": candidate_snapshot,
            "identity_verification": identity_verification,
            "transcript_report": {
                "evaluation_bands": evaluation_bands,
                "role_fit": role_fit,
                "privacy_commitments": cls._build_privacy_commitments(),
                "compliance_badges": cls._build_compliance_badges(),
            },
            "verification_status": cls._derive_qr_verification_status(EvaluationReport.STATUS_ACTIVE, language=language),
            "qr_verification_url": qr_verification_url,
            "candidate_id": str(candidate.public_id),
            "overall_score": cls._decimal(summary.overall_percentage),
            "competency_breakdown": competency_breakdown,
            "evaluator_rating": evaluator_rating_payload,
            "critical_failures": summary.critical_failures,
            "human_review_flags": human_review_flags,
            "audit_log": audit_log,
            "score_readiness_policy": {
                "overall_score_note": "overall_score represents aggregate performance only.",
                "readiness_indicator_note": "readiness_indicator is the authoritative output from the Rule Engine and may override overall_score.",
            },
            "evaluation_flow_reference": cls.EVALUATION_FLOW_REFERENCE,
            "metadata": {
                "stale_previous_reports": stale_previous_reports,
                "summary_status": summary.status,
                "scoring_rule_set_name": summary.rule_set.name,
                "scoring_rule_version": summary.rule_set.version,
                "requires_human_review": cls._actual_human_review_required(evaluation, summary, human_review_flags),
            },
        }
        payload["document_integrity"]["hash_value"] = cls._calculate_document_hash(payload)
        return payload

    @classmethod
    def _log_started(cls, *, evaluation, actor):
        AuditLogService.log(
            user=actor,
            action=AuditLogAction.REPORT_GENERATION_STARTED,
            category=AuditLogCategory.EVALUATION,
            description=f"Report generation started for evaluation {evaluation.public_id}",
            resource=evaluation,
            data={
                "evaluation_id": str(evaluation.public_id),
                "session_id": str(evaluation.session.public_id) if evaluation.session_id else None,
                "candidate_id": str(evaluation.candidate.public_id),
                "report_version": cls.REPORT_VERSION,
            },
        )

    @classmethod
    def _log_completed(cls, *, evaluation, actor, report, stale_previous_reports):
        action = AuditLogAction.REPORT_REGENERATED if stale_previous_reports else AuditLogAction.REPORT_GENERATION_COMPLETED
        AuditLogService.log(
            user=actor,
            action=action,
            category=AuditLogCategory.EVALUATION,
            description=f"Report generated for evaluation {evaluation.public_id}",
            resource=report,
            data={
                "evaluation_id": str(evaluation.public_id),
                "session_id": str(evaluation.session.public_id) if evaluation.session_id else None,
                "candidate_id": str(evaluation.candidate.public_id),
                "report_id": str(report.public_id),
                "report_number": report.report_number,
                "report_version": report.report_version,
                "scoring_rule_version": report.scoring_rule_version,
            },
        )

    @classmethod
    def _log_failed(cls, *, evaluation, actor):
        AuditLogService.log(
            user=actor,
            action=AuditLogAction.REPORT_GENERATION_FAILED,
            category=AuditLogCategory.EVALUATION,
            description=f"Report generation failed for evaluation {evaluation.public_id}",
            resource=evaluation,
            severity=AuditLogSeverity.WARNING,
            data={
                "evaluation_id": str(evaluation.public_id),
                "session_id": str(evaluation.session.public_id) if evaluation.session_id else None,
                "candidate_id": str(evaluation.candidate.public_id),
                "report_version": cls.REPORT_VERSION,
            },
        )

    @classmethod
    def _derive_assessment_status(cls, evaluation):
        session = evaluation.session
        if evaluation.status == "COMPLETED" and session and session.status == "COMPLETED":
            return "COMPLETED"
        if session and session.status in {"FAILED", "EXPIRED"}:
            return "INVALIDATED"
        if evaluation.status == "CANCELLED":
            return "ABANDONED"
        return "IN_PROGRESS"

    @classmethod
    def _report_readiness_indicator(cls, evaluation, readiness_record):
        """The readiness shown in the report. When the package does not
        include the readiness level (readiness switched off for the session:
        B2B Starter, B2C Basic/Essential, B2B Screening without a package)
        no level was ever decided, so none is shown - before this the
        undecided PENDING status read as "Partially Ready" (full-system
        review RD-01, Dec 2026)."""
        if not getattr(evaluation, "readiness_indicator_enabled", True):
            return dict(cls.READINESS_NOT_INCLUDED)
        return cls._resolve_readiness_indicator(evaluation, readiness_record)

    READINESS_NOT_INCLUDED = {
        "value": "غير مشمول",
        "display": "Readiness level not included in this package",
        "display_ar": "مستوى الجاهزية غير مشمول في هذه الباقة",
        "code": "NOT_INCLUDED",
        "level": 0,
    }

    @classmethod
    def _resolve_readiness_indicator(cls, evaluation, readiness_record):
        from api.evaluations.readiness_record_services import EvaluationReadinessRecordService

        # A formal, auditable correction (see EvaluationReadinessCorrection)
        # takes priority over even the locked readiness_record - it exists
        # specifically to be the authoritative "what's true now" answer for
        # an evaluation whose original decision was later found wrong,
        # without altering that original record at all.
        correction = EvaluationReadinessRecordService.get_correction(evaluation)
        raw_value = ""
        if correction is not None:
            raw_value = {
                "READY": "جاهز",
                "NOT_READY": "غير جاهز",
                "INCOMPLETE": "أدلة غير كافية",
                "PARTIALLY_READY": "متوسط",
            }.get(correction.corrected_readiness_status, "متوسط")
        elif readiness_record is not None:
            raw_value = readiness_record.readiness_indicator or ""
        elif evaluation.readiness_status == "READY":
            raw_value = "جاهز"
        elif evaluation.readiness_status == "NOT_READY":
            raw_value = "غير جاهز"
        elif evaluation.readiness_status == "INCOMPLETE":
            raw_value = "أدلة غير كافية"
        elif evaluation.readiness_status == "PARTIALLY_READY":
            raw_value = "متوسط"
        else:
            raw_value = "متوسط"

        normalized = str(raw_value).strip().upper()
        if raw_value in {"جاهز", "READY"} or normalized == "READY":
            return {"value": "جاهز", "display": "Ready", "code": "READY", "level": 1}
        # Checked before the PARTIALLY_READY fallback below, since this
        # indicator means "not enough evidence to say either way" - a
        # meaningfully different claim from "assessed and found gaps",
        # which the report/certificate/readiness chain must never conflate
        # (see Week6ScoringService._apply_evaluation_rollups).
        if raw_value in {"أدلة غير كافية", "INCOMPLETE", "INSUFFICIENT_EVIDENCE"} or normalized in {
            "INCOMPLETE",
            "INSUFFICIENT_EVIDENCE",
        }:
            return {
                "value": "أدلة غير كافية",
                "display": "Insufficient Evidence",
                "code": "INCOMPLETE",
                "level": 4,
            }
        if raw_value in {"متوسط", "PARTIALLY_READY", "جاهزية جزئية", "جاهز جزئيًا"} or normalized == "PARTIALLY_READY":
            return {"value": "جاهز جزئيًا", "display": "Partially Ready", "code": "PARTIALLY_READY", "level": 2}
        # OUT-06: one label per rating. The older Not Ready wording is still
        # recognised so reports generated before the change resolve correctly.
        if raw_value in {"غير جاهز", "NOT_READY", "توجد فجوات جاهزية", "تم تحديد فجوات في الجاهزية"} or normalized == "NOT_READY":
            return {
                "value": "غير جاهز",
                "display": "Not Ready",
                "code": "NOT_READY",
                "level": 3,
            }
        return {"value": "جاهز جزئيًا", "display": "Partially Ready", "code": "PARTIALLY_READY", "level": 2}

    @classmethod
    def _derive_top_strengths_and_risks(cls, *, competency_breakdown, critical_failures, language="en",
                                        gap_risk_keys=()):
        generic_label = cls.GENERIC_COMPETENCY_LABEL_AR if language == "ar" else cls.GENERIC_COMPETENCY_LABEL
        risk_labels = set()
        risks = []
        # A competency with a confirmed gap card is a risk, never a strength
        # (management review, 10 Dec 2026).
        gap_risk_keys = {key for key in gap_risk_keys or () if key}
        for item in competency_breakdown:
            label = item.get("display_name") or item.get("competency_name") or item.get("competency_code")
            if (
                label and label != generic_label
                and cls._risk_key_for_competency(item.get("competency_code"), item.get("competency_name")) in gap_risk_keys
            ):
                risk_labels.add(label)
                statement = cls._risk_statement(label, language=language)
                if statement not in risks:
                    risks.append(statement)
        for failure in critical_failures:
            label = cls._friendly_competency_name(
                failure.get("competency_code") or failure.get("topic"),
                failure.get("competency_name"),
                language=language,
            )
            if label and label != generic_label:
                risk_labels.add(label)
                statement = cls._risk_statement(label, language=language)
                if statement not in risks:
                    risks.append(statement)

        for item in competency_breakdown:
            label = item.get("display_name") or item.get("competency_name") or item.get("competency_code")
            if (
                label
                and label != generic_label
                and item.get("assessment_status") == CompetencyEvaluationResult.STATUS_BELOW_THRESHOLD
            ):
                risk_labels.add(label)
                statement = cls._risk_statement(label, language=language)
                if statement not in risks:
                    risks.append(statement)

        ordered = sorted(
            competency_breakdown,
            key=lambda item: item.get("percentage") if item.get("percentage") is not None else -1,
            reverse=True,
        )
        strengths = []
        for item in ordered:
            if not item:
                continue
            label = item.get("display_name") or item.get("competency_name") or item.get("competency_code")
            percentage = float(item.get("percentage") or 0)
            threshold = float(item.get("pass_threshold") or 0)
            if (
                not label
                or label == generic_label
                or label in risk_labels
                or item.get("completed_response_count", 0) <= 0
                or item.get("assessment_status")
                not in {
                    CompetencyEvaluationResult.STATUS_EVALUATED,
                    CompetencyEvaluationResult.STATUS_MEETS_THRESHOLD,
                }
                or float(item.get("max_score") or 0) <= 0
                or percentage <= 0
                or percentage < threshold
            ):
                continue
            statement = cls._strength_statement(label, language=language)
            if statement not in strengths:
                strengths.append(statement)
            if len(strengths) >= 3:
                break
        if not strengths:
            strengths = [
                "لم يتم تحديد نقاط قوة جوهرية في هذا التقييم."
                if language == "ar"
                else "No significant strengths identified in this assessment."
            ]

        weakest = sorted(
            competency_breakdown,
            key=lambda item: item.get("percentage") if item.get("percentage") is not None else 101,
        )
        for item in weakest:
            label = item.get("display_name") or item.get("competency_name") or item.get("competency_code")
            percentage = float(item.get("percentage") or 0)
            threshold = float(item.get("pass_threshold") or 0)
            if (
                not label
                or label == generic_label
                or item.get("completed_response_count", 0) <= 0
                or item.get("assessment_status") != CompetencyEvaluationResult.STATUS_BELOW_THRESHOLD
                or percentage >= threshold
            ):
                continue
            statement = cls._risk_statement(label, language=language)
            if statement not in risks:
                risks.append(statement)
        # Every gap is a risk: the list is not capped (manager review, 15 Dec 2026).
        return strengths[:3], risks

    @classmethod
    def _build_evidence_summary(cls, *, response_evidence_summary, competency_breakdown, critical_failures, language="en",
                                safety_concerns=()):
        items = []
        # 17 Dec 2026: a possible safety concern is a confirmed gap (Option
        # B), so its answer always has an Evidence Summary line, even when
        # the answer showed every approved point.
        concern_orders = {a.get("question_order") for a in safety_concerns or () if a.get("question_order") is not None}
        for failure in critical_failures:
            items.append(
                {
                    "category": cls._friendly_competency_name(
                        failure.get("competency_code"),
                        failure.get("competency_name"),
                        language=language,
                    ),
                    "finding": cls._normalize_text(failure.get("reason"))
                    or ("لم يتم استيفاء متطلب جاهزية أساسي." if language == "ar" else "Critical readiness requirement was not met."),
                    "source": "متطلب التقييم" if language == "ar" else "Assessment requirement",
                    "severity": "High",
                }
            )
        for item in response_evidence_summary:
            concern = item.get("question_order") in concern_orders and not item.get("critical_failure")
            if item.get("missing_indicators") or concern:
                finding = cls._employer_evidence_finding(item, language=language)
                if concern:
                    note = (
                        "رُصدت ملاحظة سلامة محتملة في هذه الإجابة (فجوة مؤكدة، انظر خطة التحسين)." if language == "ar"
                        else "Possible safety concern noted in this answer (confirmed gap; see the Improvement Plan)."
                    )
                    finding = f"{note} {finding}" if finding else note
                items.append(
                    {
                        "category": item.get("display_name") or item.get("competency_name") or item.get("competency_code"),
                        "finding": finding,
                        "source": f"السؤال {item.get('question_order')}" if language == "ar" else f"Question {item.get('question_order')}",
                        "severity": "High" if item.get("critical_failure") or concern else "Medium",
                    }
                )
        deduped = []
        seen = set()
        for item in items:
            key = (item["category"], item["finding"], item["source"], item["severity"])
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        # No cap (manager review of the AI-Led sample reports, 17 Dec 2026):
        # a cap of 10 left whole gap competencies (e.g. Behavioral
        # Indicators) without any evidence line behind their Improvement
        # Plan card.
        return deduped

    @classmethod
    def _build_risk_indicators(cls, *, competency_breakdown, response_evidence_summary, human_review_flags, critical_failures, language="en"):
        def competency_percentage(name_matches):
            for item in competency_breakdown:
                code = (item.get("competency_code") or "").lower()
                name = (item.get("competency_name") or "").lower()
                if any(token in code or token in name for token in name_matches):
                    return item.get("percentage") or 0, item
            return 0, None

        safety_pct, safety_item = competency_percentage(["safety"])
        hygiene_pct, hygiene_item = competency_percentage(["hygiene", "clean", "sanitation"])
        communication_pct, communication_item = competency_percentage(["communication", "language"])
        practical_pct, practical_item = competency_percentage(["practical", "task"])
        # "psych"/"professional" is the legacy "Psych & Professional" tag -
        # its evidence folds into Behavioral Indicators (see
        # _friendly_competency_name), so it must match here too or a role
        # whose only behavioral evidence is psych_professional (no separate
        # behavior_integrity rows) would wrongly read as "Not Assessed".
        integrity_pct, integrity_item = competency_percentage(["integrity", "reliability", "behavior", "psych", "professional"])

        interpretation_confidences = []
        for item in response_evidence_summary:
            confidence = (
                ((item.get("traceability") or {}).get("interpretation_reference") or {}).get("confidence_score")
            )
            if confidence is not None:
                interpretation_confidences.append(float(confidence))
        avg_language_quality = sum(interpretation_confidences) / len(interpretation_confidences) if interpretation_confidences else 1.0

        # DOC-03: each risk is listed under the competency of the answer it
        # came from. Only flags tied to Behavioral answers, or to no answer,
        # stay in the integrity block.
        response_risk_keys = {
            str(item.get("candidate_response_id")): cls._risk_key_for_competency(
                item.get("competency_code"), item.get("competency_name")
            )
            for item in response_evidence_summary
            if item.get("candidate_response_id")
        }
        flag_messages_by_risk_key = {}
        for flag in human_review_flags:
            if flag.get("flag_type") not in {"critical_failure", "low_confidence_interpretation", "transcript_issue"}:
                continue
            # Management decision A1 (9 Dec 2026): a transcript note is about
            # the answer it came from, so it is listed under that answer's
            # competency - never as an integrity finding.
            risk_key = response_risk_keys.get(str(flag.get("candidate_response_id"))) or "integrity_risk"
            flag_messages_by_risk_key.setdefault(risk_key, []).append(cls._normalize_text(flag.get("message")))
        integrity_flag_messages = flag_messages_by_risk_key.get("integrity_risk", [])

        return {
            "note": (
                "تستخدم درجات المخاطر مقياسًا من 0 إلى 100. الدرجات الأعلى تشير إلى قلق أكبر بشأن الجاهزية."
                if language == "ar"
                else "Risk scores use a 0 to 100 scale. Higher scores indicate greater readiness concern."
            ),
            "safety_risk": cls._risk_block(
                competency_item=safety_item,
                competency_percentage=safety_pct,
                has_critical_failure=any("safety" in str((f.get("competency_code") or f.get("competency_name") or "")).lower() for f in critical_failures),
                fallback_evidence=flag_messages_by_risk_key.get("safety_risk", []),
                language=language,
            ),
            "hygiene_risk": cls._risk_block(
                competency_item=hygiene_item,
                competency_percentage=hygiene_pct,
                has_critical_failure=any("hygiene" in str((f.get("competency_code") or f.get("competency_name") or "")).lower() for f in critical_failures),
                fallback_evidence=flag_messages_by_risk_key.get("hygiene_risk", []),
                language=language,
            ),
            "communication_risk": cls._communication_risk_block(
                avg_language_quality=avg_language_quality,
                competency_item=communication_item,
                competency_percentage=communication_pct,
                extra_evidence=flag_messages_by_risk_key.get("communication_risk", []),
                language=language,
            ),
            "practical_tasks_risk": cls._risk_block(
                competency_item=practical_item,
                competency_percentage=practical_pct,
                has_critical_failure=any(
                    any(token in str((f.get("competency_code") or f.get("competency_name") or "")).lower() for token in ("practical", "task"))
                    for f in critical_failures
                ),
                fallback_evidence=flag_messages_by_risk_key.get("practical_tasks_risk", []),
                language=language,
            ),
            "integrity_risk": cls._integrity_risk_block(
                integrity_item=integrity_item,
                integrity_percentage=integrity_pct,
                human_review_flags=[
                    flag for flag in human_review_flags
                    if (response_risk_keys.get(str(flag.get("candidate_response_id"))) or "integrity_risk") == "integrity_risk"
                ],
                integrity_flag_messages=integrity_flag_messages,
                language=language,
            ),
        }

    @staticmethod
    def _risk_key_for_competency(competency_code, competency_name=""):
        haystack = f"{competency_code or ''} {competency_name or ''}".lower()
        for tokens, risk_key in (
            (("safety",), "safety_risk"),
            (("hygiene", "clean", "sanitation"), "hygiene_risk"),
            (("communication", "language"), "communication_risk"),
            (("practical", "task"), "practical_tasks_risk"),
            (("integrity", "reliability", "behavior", "psych", "professional"), "integrity_risk"),
        ):
            if any(token in haystack for token in tokens):
                return risk_key
        return None

    @classmethod
    def _risk_block(cls, *, competency_item, competency_percentage, has_critical_failure, fallback_evidence, language="en"):
        if not competency_item or competency_item.get("assessment_status") in {"NOT_ASSESSED", "INSUFFICIENT_EVIDENCE"}:
            return {
                "level": "Not Assessed",
                "risk_score": None,
                "risk_score_display": "غير مقيَّم" if language == "ar" else "Not Assessed",
                "evidence": [
                    "لم تتوفر أدلة كافية لتقييم فئة المخاطر هذه."
                    if language == "ar"
                    else "Insufficient evidence was available to assess this risk category."
                ],
            }
        risk_score = max(0, min(100, int(round(100 - float(competency_percentage or 0)))))
        if has_critical_failure or competency_percentage < 40:
            level = "High"
        elif competency_percentage <= 70:
            level = "Medium"
        else:
            level = "Low"
        evidence = []
        if competency_item and competency_item.get("status") == "BELOW_THRESHOLD":
            label = competency_item.get("display_name") or competency_item.get("competency_name") or competency_item.get("competency_code")
            evidence.append(f"{label} دون الحد الأدنى المطلوب." if language == "ar" else f"{label} is below the required threshold.")
        # fallback_evidence carries raw critical-failure "reason" text authored
        # by the scoring/rule engine - not owned by this service, so it stays
        # in English even when language == "ar" (see _employer_evidence_finding).
        evidence.extend(cls._normalize_text_list(fallback_evidence))
        if has_critical_failure and not evidence:
            # DOC-04: a competency with a critical failure never reads as "no risk".
            evidence.append(
                "لم يتم استيفاء متطلب سلامة أساسي في إحدى الإجابات."
                if language == "ar"
                else "A critical requirement was not met in at least one answer."
            )
        if level != "Low" and not evidence:
            # Management decision A1 (9 Dec 2026): a risk level is never shown
            # without its reason - here, the competency's own score.
            label = (
                competency_item.get("display_name") or competency_item.get("competency_name")
                or competency_item.get("competency_code")
            )
            pct = f"{float(competency_percentage or 0):.2f}"
            evidence.append(
                f"حصلت {label} على {pct}٪؛ الدرجات بين 40٪ و70٪ تُعدّ مستوى مخاطر متوسطًا."
                if language == "ar" and level == "Medium"
                else f"حصلت {label} على {pct}٪، أي أقل من 40٪."
                if language == "ar"
                else f"{label} scored {pct}%; scores from 40% to 70% carry a Medium risk level."
                if level == "Medium"
                else f"{label} scored {pct}%, below 40%."
            )
        return {
            "level": level,
            "risk_score": risk_score,
            "risk_score_display": str(risk_score),
            "evidence": evidence[:5],
        }

    @classmethod
    def _communication_risk_block(cls, *, avg_language_quality, competency_item, competency_percentage, extra_evidence=(), language="en"):
        if not competency_item or competency_item.get("assessment_status") in {"NOT_ASSESSED", "INSUFFICIENT_EVIDENCE"}:
            return {
                "level": "Not Assessed",
                "risk_score": None,
                "risk_score_display": "غير مقيَّم" if language == "ar" else "Not Assessed",
                "evidence": [
                    "لم تتوفر أدلة كافية لتقييم مخاطر التواصل."
                    if language == "ar"
                    else "Insufficient evidence was available to assess communication risk."
                ],
            }
        # DOC-03: the competency result counts as well as language quality,
        # so a competency below threshold can never read as Low risk.
        competency_percentage = float(competency_percentage or 0)
        risk_score = max(
            0,
            min(100, int(round(max((1 - avg_language_quality) * 100, 100 - competency_percentage)))),
        )
        below_threshold = bool(competency_item and competency_item.get("status") == "BELOW_THRESHOLD")
        if avg_language_quality < 0.5 or competency_percentage < 40:
            level = "High"
        elif avg_language_quality <= 0.75 or below_threshold or competency_percentage <= 70:
            level = "Medium"
        else:
            level = "Low"
        evidence = list(cls._normalize_text_list(extra_evidence))
        if competency_item and competency_percentage < 70:
            label = competency_item.get("display_name") or competency_item.get("competency_name") or competency_item.get("competency_code")
            evidence.append(
                f"{label} يحتاج إلى دعم إضافي في التواصل." if language == "ar" else f"{label} requires additional communication support."
            )
        return {"level": level, "risk_score": risk_score, "risk_score_display": str(risk_score), "evidence": evidence}

    @classmethod
    def _integrity_risk_block(cls, *, integrity_item, integrity_percentage, human_review_flags, integrity_flag_messages, language="en"):
        if not integrity_item or integrity_item.get("assessment_status") in {"NOT_ASSESSED", "INSUFFICIENT_EVIDENCE"}:
            evidence = cls._normalize_text_list(integrity_flag_messages)[:5]
            return {
                "level": "Not Assessed",
                "risk_score": None,
                "risk_score_display": "غير مقيَّم" if language == "ar" else "Not Assessed",
                "evidence": evidence
                or [
                    "لم تتوفر أدلة كافية لتقييم مخاطر النزاهة."
                    if language == "ar"
                    else "Insufficient evidence was available to assess integrity risk."
                ],
            }
        # Sample-report review, 15 Dec 2026: the level follows the same score
        # bands as every other risk block (below 40% High, up to 70% Medium),
        # raised only by a recorded critical failure or a safety concern in
        # a Behavioral answer. The AI's notes on an answer's quality are
        # listed as evidence but never raise the level (HR-01). A real 0% is
        # a risk score of 100 - it used to be read as "no score" and shown
        # as 8.
        integrity_percentage = float(integrity_percentage) if integrity_percentage is not None else 100.0
        risk_score = max(0, min(100, int(round(100 - integrity_percentage))))
        raising = [
            flag for flag in human_review_flags
            if flag.get("flag_type") == "critical_failure"
            or (flag.get("flag_type") == "low_confidence_interpretation"
                and cls._SAFETY_CONCERN_RE.search(f"{flag.get('raw_message') or ''} {flag.get('message') or ''}"))
        ]
        if raising or integrity_percentage < 40:
            level = "High"
        elif integrity_percentage <= 70:
            level = "Medium"
        else:
            level = "Low"
        evidence = cls._normalize_text_list(integrity_flag_messages)[:5]
        if integrity_item and integrity_item.get("status") == "BELOW_THRESHOLD":
            label = integrity_item.get("display_name") or integrity_item.get("competency_name") or integrity_item.get("competency_code")
            evidence.append(f"{label} دون الحد الأدنى المطلوب." if language == "ar" else f"{label} is below the required threshold.")
        return {
            "level": level,
            "risk_score": risk_score,
            "risk_score_display": str(risk_score),
            "evidence": evidence[:5],
        }

    @classmethod
    def _build_improvement_plan(
        cls, *, readiness_indicator, competency_breakdown, risk_indicators, critical_failures, language="en", role_code="",
        response_evidence_summary=None, session=None, zero_scored_critical=(), safety_concerns=(),
    ):
        """One card per confirmed competency gap (Improvement Plan spec, 28
        Nov 2026). A confirmed gap is what the existing scoring already
        records: the competency is BELOW_THRESHOLD, one of its answers has a
        critical failure, or (OUT-07, 8 Dec 2026) one of its answers in a
        Critical competency scored 0. Risk level, risk score and priority are the
        existing Risk Indicator values; the evidence is the per-question
        record. Every confirmed gap gets a card unless the role profile marks
        the competency Not Applicable (see _plan_dimensions).
        Recommendations only - see api/reports/training_recommendations.py.

        Built whatever the readiness result (management review, 10 Dec
        2026): a Ready result scored before OUT-07 can still hold a confirmed
        gap, and that gap gets its card and training like any other. Not
        Assessed and Not Applicable competencies never get a card."""
        required = cls._plan_dimensions(session) if session is not None else None
        failed_keys = {
            cls._risk_key_for_competency(f.get("competency_code"), f.get("competency_name")) for f in critical_failures
        }
        zero_keys = {
            cls._risk_key_for_competency(z.get("competency_code"), z.get("competency_name"))
            for z in zero_scored_critical or ()
        }
        # Manager decision, 16 Dec 2026 (Option B, AI-Assisted Assessment):
        # a possible safety concern the AI noted on an answer is reported as
        # a confirmed High-priority gap of that answer's competency - in the
        # gap card, risk level, Top Risks and the certificate's gaps - in
        # line with the Partially Ready cap it already causes (#283).
        safety_orders = {}
        for answer in safety_concerns or ():
            key = cls._risk_key_for_competency(answer.get("competency_code"), answer.get("competency_name"))
            safety_orders.setdefault(key, set()).add(answer.get("question_order"))
        # Manager decision, 8 Dec 2026: every gap in a Critical competency of
        # the role is High priority (a competency below its pass mark used to
        # take its risk level, often Medium, while a single zero answer was
        # High). Roles without a Critical marking keep the risk level.
        critical_dims = set()
        if session is not None:
            from api.evaluations.certificate_services import role_competency_config

            config = role_competency_config(
                getattr(session, "role_code", ""),
                getattr(session, "question_set_version", ""),
                getattr(session, "evaluation_tier", ""),
            ) or {}
            critical_dims = {dim for dim, level in config.items() if level == "CRITICAL"}

        def breakdown_row(risk_key):
            for row in competency_breakdown:
                if cls._risk_key_for_competency(row.get("competency_code"), row.get("competency_name")) != risk_key:
                    continue
                if row.get("assessment_status") in {"NOT_ASSESSED", "INSUFFICIENT_EVIDENCE"}:
                    continue
                return row
            return None

        items = []
        for risk_key, dimension in training.RISK_KEY_TO_DIMENSION.items():
            if required is not None and dimension not in required:
                continue
            row = breakdown_row(risk_key)
            critical = risk_key in failed_keys
            zero_scored = risk_key in zero_keys
            concern = risk_key in safety_orders
            below = bool(row) and CompetencyEvaluationResult.STATUS_BELOW_THRESHOLD in {
                row.get("status"), row.get("assessment_status"),
            }
            if not (critical or below or zero_scored or concern):
                continue
            risk = risk_indicators.get(risk_key) or {}
            level = risk.get("level") if risk.get("level") in {"High", "Medium", "Low"} else ""
            competency = cls._friendly_competency_name(risk_key.replace("_risk", ""), language=language)
            evidence, gap_detail = cls._plan_evidence(
                risk_key=risk_key,
                competency=competency,
                response_evidence_summary=response_evidence_summary or [],
                critical_failures=critical_failures,
                risk=risk,
                language=language,
            )
            card_priority = training.training_priority(
                critical=critical or zero_scored or concern or dimension in critical_dims, risk_level=level,
            )
            targeted = cls._targeted_training(
                risk_key=risk_key,
                response_evidence_summary=response_evidence_summary or [],
                session=session,
                card_priority=card_priority,
                critical_competency=dimension in critical_dims,
                language=language,
                safety_orders=safety_orders.get(risk_key, ()),
            )
            item = training.build_plan_item(
                dimension=dimension,
                competency=competency,
                priority=training.training_priority(critical=critical or dimension in critical_dims, risk_level=level),
                critical=critical,
                result=(row or {}).get("score_display") or "",
                risk_score_display=f"{risk['risk_score']}/100" if isinstance(risk.get("risk_score"), int) else "",
                risk_level=level,
                evidence=evidence,
                gap_detail=gap_detail,
                role_code=role_code,
                language=language,
                # A below-threshold competency keeps its standard wording.
                zero_scored=zero_scored and not below,
                targeted=targeted,
                safety_concern=concern and not critical,
            )
            items.append(item)
        # High-priority gaps first; otherwise the report's dimension order.
        order = {"High": 0, "Medium": 1, "Low": 2}
        items.sort(key=lambda item: order.get(item["priority"], 3))
        return items

    @classmethod
    def _gap_specific_risks(cls, *, improvement_plan, top_strengths, top_risks, language="en"):
        """Management review, 12 Dec 2026: Top Risks name the exact task
        behind each confirmed gap, and Top Strengths say they cover only
        the competency named - a strength in Safety Awareness (scenario
        questions) must not read as covering a safety procedure that is a
        confirmed gap in another competency (e.g. refuelling, assessed under
        Practical Task Execution)."""
        ar = language == "ar"
        if not improvement_plan:
            return top_risks, ""
        # Manager review of the sample reports, 15 Dec 2026: Top Risks list
        # every confirmed gap (no cap), in the plan's order (High first).
        specific = []
        for card in improvement_plan:
            targeted = card.get("targeted_training") or []
            priority = card.get("priority_display") or card.get("priority") or ""
            if targeted:
                tasks = "; ".join(
                    (f"السؤال {t['question_order']}: «{t['task']}»" if ar
                     else f"Question {t['question_order']}: \u201c{t['task']}\u201d")
                    for t in targeted
                )
                specific.append(
                    f"{card['competency']} – فجوة مؤكدة (أولوية {priority}): {tasks}" if ar
                    else f"{card['competency']} – confirmed gap ({priority} priority): {tasks}"
                )
            else:
                specific.append(
                    f"{card['competency']} – فجوة مؤكدة (أولوية {priority})" if ar
                    else f"{card['competency']} – confirmed gap ({priority} priority)"
                )
        # Gap cards first, then any other recorded risk not already covered.
        covered = {card["competency"].lower() for card in improvement_plan}
        others = [r for r in top_risks if not any(name in r.lower() for name in covered)]
        risks = specific + others
        real_strengths = [
            s for s in top_strengths
            if s not in {"No significant strengths identified in this assessment.",
                         "لم يتم تحديد نقاط قوة جوهرية في هذا التقييم."}
        ]
        note = ""
        if real_strengths:
            gaps = "، ".join(card["competency"] for card in improvement_plan) if ar else ", ".join(
                card["competency"] for card in improvement_plan
            )
            note = (
                "تنطبق كل نقطة قوة على الكفاءة المذكورة فيها فقط، ولا تشمل المهام التي ظهرت فيها فجوة مؤكدة "
                f"في كفاءة أخرى ({gaps}). اقرأ نقاط القوة مع أبرز المخاطر وخطة التحسين."
                if ar else
                "Each strength applies only to the competency it names. It does not cover the tasks with a "
                f"confirmed gap in another competency ({gaps}); read the strengths together with Top Risks "
                "and the Improvement Plan."
            )
        return risks, note

    @classmethod
    def _bank_question(cls, question_code, session, cache):
        """The approved bank content of one question in EN and AR: the task
        text and the procedure points (QuestionTemplate.expected_steps,
        imported from the bank's Must Include), in bank order."""
        if not question_code or session is None:
            return None
        key = (getattr(session, "role_code", ""), question_code)
        if key in cache:
            return cache[key]
        from api.questions.models import QuestionTemplate

        templates = QuestionTemplate.objects.filter(question_code=question_code)
        role_code = getattr(session, "role_code", "") or ""
        if role_code:
            templates = templates.filter(role_code=role_code)
        version = getattr(session, "question_set_version", "") or ""
        entry = {}
        # The session's own bank version first, then active, then newest.
        ordered = sorted(
            templates,
            key=lambda t: (bool(version) and t.question_set_version == version, t.is_active, t.updated_at),
            reverse=True,
        )
        for template in ordered:
            lang = (template.language or "").lower()[:2]
            if lang not in {"en", "ar"} or lang in entry:
                continue
            entry[lang] = {
                "text": template.question_text or "",
                "points": [str(p).strip() for p in (template.expected_steps or []) if str(p).strip()],
            }
        cache[key] = entry or None
        return cache[key]

    @classmethod
    def _report_language_points(cls, phrases, language="en"):
        """Scoring-record phrases (English) for display: as written in an
        English report; in an Arabic report only real Arabic renderings,
        never an English fallback."""
        cleaned = [cls._humanize_indicator_phrase(p) for p in phrases]
        cleaned = [p for p in cleaned if p]
        if language == "ar" and cleaned:
            cleaned, _dropped = cls._arabic_indicator_phrases(cleaned)
        return cleaned

    @classmethod
    def _targeted_training(cls, *, risk_key, response_evidence_summary, session, card_priority, critical_competency,
                           language="en", safety_orders=()):
        """One targeted training item per answer in this competency that fell
        short (scored below its maximum or had a critical failure), from that
        question's approved task and procedure. Ordered by question."""
        cache = {}
        items = []
        rows = sorted(
            (
                row for row in response_evidence_summary
                if cls._risk_key_for_competency(row.get("competency_code"), row.get("competency_name")) == risk_key
            ),
            key=lambda row: row.get("question_order") or 0,
        )
        for row in rows:
            score, max_score = row.get("score"), row.get("max_score")
            try:
                short = score is not None and max_score is not None and float(score) < float(max_score)
            except (TypeError, ValueError):
                short = False
            concern = row.get("question_order") in set(safety_orders or ())
            if not (short or row.get("critical_failure") or concern):
                continue
            scored_zero = score is not None and float(score or 0) == 0
            bank = cls._bank_question(row.get("question_code"), session, cache) or {}
            local = bank.get("ar" if language == "ar" else "en") or {}
            english = bank.get("en") or {}
            task_text = local.get("text") or row.get("question_text") or ""
            if language == "ar" and re.search(r"[A-Za-z]", task_text):
                # No Arabic bank text: the question is referred to by number
                # only, never quoted in English in an Arabic report.
                task_text = ""
            points = local.get("points") or []
            if not points and language != "ar":
                # No bank record (older or custom question): the scoring
                # record's own expected points are the procedure.
                points = cls._normalize_text_list(
                    list(row.get("matched_indicators") or []) + list(row.get("missing_indicators") or [])
                )
            priority = (
                "High" if (row.get("critical_failure") or concern or (scored_zero and critical_competency))
                else card_priority
            )
            items.append(training.build_targeted_training(
                question_order=row.get("question_order"),
                question_code=row.get("question_code"),
                task_text=task_text,
                approved_points=points,
                approved_points_en=english.get("points") or None,
                missing_points_en=row.get("missing_indicators") or [],
                critical_failure=bool(row.get("critical_failure")),
                scored_zero=scored_zero,
                score_display=(
                    f"{cls._rounded_whole(score)}/{cls._rounded_whole(max_score)}"
                    if score is not None and max_score is not None else ""
                ),
                priority=priority,
                language=language,
                critical_points=cls._report_language_points(row.get("critical_indicators_detected") or [], language),
                matched_any=bool(cls._normalize_text_list(row.get("matched_indicators") or [])),
                credit_points_missing=row.get("credit_points_missing") or (),
            ))
        return items

    # Management decision A1 point 4: results scored before OUT-07 went live
    # (8 Dec 2026 14:35 UTC) keep their stored outcome.
    OUT07_LIVE_AT = datetime.datetime(2026, 12, 8, 14, 35, tzinfo=datetime.timezone.utc)
    _LEVEL_RANK = {"Low": 1, "Medium": 2, "High": 3}

    @classmethod
    def _safety_concerns(cls, evaluation, summary):
        """Answers on which the AI noted a possible safety or compliance
        concern (not a critical failure). Summaries scored since #283 record
        them; for an older summary they are read from the stored answer
        evidence (nothing is re-scored)."""
        metadata = summary.metadata or {}
        if "safety_concern_answers" in metadata:
            return metadata.get("safety_concern_answers") or []
        from api.evaluations.certificate_services import safety_concern_answers

        return safety_concern_answers(list(
            evaluation.response_results.select_related("question", "response", "response__evaluation_input_artifact")
        ))

    @classmethod
    def _zero_scored_critical(cls, evaluation, summary, session):
        """OUT-07 zero-scored Critical answers. Summaries scored since OUT-07
        record them; for an older summary they are worked out from the
        stored answer results (read only - nothing is re-scored), so the
        report can show the confirmed gap they represent."""
        metadata = summary.metadata or {}
        if "zero_scored_critical_answers" in metadata:
            return metadata.get("zero_scored_critical_answers") or []
        from api.evaluations.certificate_services import zero_scored_critical_answers

        return zero_scored_critical_answers(
            session, list(evaluation.response_results.select_related("question", "response")),
        )

    @classmethod
    def _align_indicators_with_gaps(
        cls, *, improvement_plan, risk_indicators, competency_breakdown, evidence_summary, zero_scored_critical,
        language="en", safety_concerns=(),
    ):
        """Management review, 10 Dec 2026: one consistent picture per
        competency. Where the improvement plan has a confirmed gap card:
        - the competency's risk level is at least the gap's priority (a
          Critical-competency gap is High, so it never reads Medium risk),
          and the reason is stated;
        - the breakdown row says Gap Confirmed with that priority, never
          Passed;
        - the evidence row of a zero-scored Critical answer is High.
        Scores, risk scores and readiness are unchanged."""
        zero_orders = {}
        for answer in zero_scored_critical or ():
            key = cls._risk_key_for_competency(answer.get("competency_code"), answer.get("competency_name"))
            zero_orders.setdefault(key, []).append(answer.get("question_order"))
        concern_orders = {}
        for answer in safety_concerns or ():
            key = cls._risk_key_for_competency(answer.get("competency_code"), answer.get("competency_name"))
            concern_orders.setdefault(key, []).append(answer.get("question_order"))
        for card in improvement_plan:
            risk_key = training.DIMENSION_TO_RISK_KEY.get(card.get("dimension"))
            risk = risk_indicators.get(risk_key) if risk_key else None
            priority = card.get("priority")
            if risk and cls._LEVEL_RANK.get(priority, 0) > cls._LEVEL_RANK.get(risk.get("level"), 0):
                risk["level"] = priority
                orders = [o for o in zero_orders.get(risk_key, []) if o is not None]
                concerns = sorted(o for o in concern_orders.get(risk_key, []) if o is not None)
                if concerns and language == "ar":
                    reason = (f"ملاحظة سلامة محتملة في إجابة (السؤال {', '.join(str(o) for o in concerns)}): "
                              "فجوة مؤكدة بأولوية عالية.")
                elif concerns:
                    reason = (f"Possible safety concern in an answer (Question {', '.join(str(o) for o in concerns)}): "
                              "confirmed gap, High priority.")
                elif orders and language == "ar":
                    reason = (f"إجابة حرجة حصلت على صفر (السؤال {', '.join(str(o) for o in orders)}): "
                              "فجوة مؤكدة بأولوية عالية (OUT-07).")
                elif orders:
                    reason = (f"A Critical answer scored 0 (Question {', '.join(str(o) for o in orders)}): "
                              "confirmed gap, High priority (OUT-07).")
                elif language == "ar":
                    reason = "فجوة مؤكدة في كفاءة حرجة لهذا الدور: أولوية عالية."
                else:
                    reason = "Confirmed gap in a Critical competency of this role: High priority."
                risk["evidence"] = [reason, *(risk.get("evidence") or [])][:5]
                card["risk_level"] = priority
                card["risk_level_display"] = training.risk_level_display(priority, language)
            # GC-02: say why the level is above what the risk score gives.
            if risk and isinstance(risk.get("risk_score"), (int, float)):
                percentage = 100 - risk["risk_score"]
                score_level = "High" if percentage < 40 else "Medium" if percentage <= 70 else "Low"
                training.explain_raised_risk_level(card, score_level=score_level, language=language)
            for row in competency_breakdown:
                if cls._risk_key_for_competency(row.get("competency_code"), row.get("competency_name")) == risk_key:
                    row["gap_confirmed"] = True
                    row["gap_priority"] = priority
                    row["gap_priority_display"] = card.get("priority_display") or priority
            zero_sources = {
                (f"السؤال {o}" if language == "ar" else f"Question {o}") for o in zero_orders.get(risk_key, [])
            }
            for item in evidence_summary:
                if item.get("source") in zero_sources and item.get("category") == card.get("competency"):
                    item["severity"] = "High"

    @classmethod
    def _earlier_rule_note(cls, *, readiness_indicator, summary, improvement_plan, zero_scored_critical, language="en"):
        """A Ready result scored before OUT-07 that has a zero-scored
        Critical answer keeps its stored outcome (decision A1 point 4). The
        note says so, and what the current rule gives."""
        if (
            readiness_indicator.get("code") != "READY" or not zero_scored_critical or not improvement_plan
            or summary.created_at >= cls.OUT07_LIVE_AT
        ):
            return None
        if language == "ar":
            text = ("قُيّمت هذه النتيجة في 8 ديسمبر 2026 قبل تطبيق قاعدة الإجابة الحرجة الصفرية (OUT-07). "
                    "تبقى النتيجة المحفوظة (جاهز) دون تغيير؛ ووفق القاعدة الحالية تكون النتيجة جاهز جزئيًا، "
                    "مع الفجوة المؤكدة والتدريب الموضّحين في خطة التحسين.")
        else:
            text = ("Scored on 8 Dec 2026, before the Critical zero-score rule (OUT-07) went live. The stored result "
                    "(Ready) is not changed; under the current rule it would be Partially Ready, with the confirmed "
                    "gap and training shown in the Improvement Plan.")
        return {"rule": "OUT-07", "rule_live_at": cls.OUT07_LIVE_AT.isoformat(),
                "current_rule_outcome": "PARTIALLY_READY", "text": text}

    _CRITICAL_HITS_RE = re.compile(r"Critical failure indicators detected: (.+?)\.(?:\s|$)")

    @classmethod
    def _critical_hits_from_explanation(cls, explanation):
        """The critical-failure indicators the scoring engine recorded for an
        answer (it writes them only into its English explanation)."""
        match = cls._CRITICAL_HITS_RE.search(explanation or "")
        if not match:
            return []
        return [part.strip() for part in match.group(1).split(", ") if part.strip()]

    @classmethod
    def _quoted_points(cls, phrases, language="en", limit=4):
        cleaned = []
        for phrase in phrases:
            text = cls._humanize_indicator_phrase(phrase)
            if text and text not in cleaned:
                cleaned.append(text)
        if limit is not None:
            cleaned = cleaned[:limit]
        if language == "ar":
            # Only real Arabic renderings are quoted; an untranslated phrase
            # is never shown in English. "" when none could be translated -
            # callers then use their Arabic wording without quoted points.
            cleaned, dropped = cls._arabic_indicator_phrases(cleaned)
            quoted = "، ".join(f"«{text}»" for text in cleaned)
            return f"{quoted} وغيرها" if quoted and dropped else quoted
        return ", ".join(f'"{text}"' for text in cleaned)

    @classmethod
    def _plan_evidence(cls, *, risk_key, competency, response_evidence_summary, critical_failures, risk, language="en"):
        """Supporting Assessment Evidence for one gap card, and the gap
        detail for its "Why This Training?" - both built only from what the
        assessment recorded for this competency's answers: the expected
        points each answer did not include, and any critical-failure points
        the scoring engine detected. Nothing is inferred or invented."""
        ar = language == "ar"
        lines, all_missing, all_critical = [], [], []
        rows = sorted(
            (
                item for item in response_evidence_summary
                if cls._risk_key_for_competency(item.get("competency_code"), item.get("competency_name")) == risk_key
            ),
            key=lambda item: item.get("question_order") or 0,
        )
        for item in rows:
            number = item.get("question_order")
            hits = item.get("critical_indicators_detected") or []
            if item.get("critical_failure"):
                all_critical.extend(hits)
                points = cls._quoted_points(hits, language) if hits else ""
                if points:
                    lines.append(
                        f"السؤال {number}: تضمّنت الإجابة نقطة إخفاق حرجة: {points}." if ar
                        else f"Question {number}: the answer included a critical failure point: {points}."
                    )
                else:
                    lines.append(
                        f"السؤال {number}: لم يُستوفَ متطلب أساسي في هذه الإجابة." if ar
                        else f"Question {number}: a critical requirement was not met in this answer."
                    )
            missing = cls._normalize_text_list(item.get("missing_indicators") or [])
            if missing:
                all_missing.extend(missing)
                points = cls._quoted_points(missing, language, limit=None)
                if points:
                    lines.append(
                        f"السؤال {number}: لم تتضمن الإجابة النقاط المتوقعة التالية: {points}." if ar
                        else f"Question {number}: the answer did not include these expected points: {points}."
                    )
                else:
                    # Arabic report where no phrase could be put into Arabic.
                    lines.append(
                        f"السؤال {number}: لم تتضمن الإجابة بعض النقاط المتوقعة." if ar
                        else f"Question {number}: the answer did not include some expected points."
                    )
        if not lines:
            # No per-question record (e.g. an older report): fall back to
            # the existing Risk Indicator evidence for this competency.
            lines = cls._normalize_text_list(risk.get("evidence") or [])
            reasons = [
                cls._normalize_text(f.get("reason")) for f in critical_failures
                if cls._risk_key_for_competency(f.get("competency_code"), f.get("competency_name")) == risk_key
            ]
            lines = [reason for reason in reasons if reason and reason not in lines] + lines

        parts = []
        if all_critical:
            points = cls._quoted_points(all_critical, language)
            if ar:
                parts.append(
                    f"تضمّنت إجابات المرشح نقطة إخفاق حرجة ({points})" if points
                    else "تضمّنت إجابات المرشح نقطة إخفاق حرجة"
                )
            else:
                parts.append(f"the candidate's answers included a critical failure point ({points})")
        if all_missing:
            points = cls._quoted_points(all_missing, language)
            if ar and not points:
                points = "بعض النقاط المتوقعة"
            if parts:
                parts.append(f"ولم تتضمن {points}" if ar else f"did not include {points}")
            else:
                parts.append(
                    f"لم تتضمن إجابات المرشح {points}" if ar
                    else f"the candidate's answers did not include {points}"
                )
        if parts:
            gap_detail = "، ".join(parts) if ar else " and ".join(parts)
        else:
            gap_detail = (
                f"جاءت نتيجة {competency} دون المستوى المتوقع لهذه الوظيفة" if ar
                else f"the {competency} result was below the level expected for this role"
            )
        return lines[:6], gap_detail

    @staticmethod
    def _is_low_confidence_only(risk_key, row):
        """Communication can read Medium/High from low answer-interpretation
        confidence alone, while the competency result itself shows no gap
        (same 70 / below-threshold boundary _communication_risk_block uses).
        That is an evidence problem, not a confirmed skills gap."""
        if risk_key != "communication_risk" or row is None:
            return False
        return row.get("status") != "BELOW_THRESHOLD" and float(row.get("percentage") or 0) > 70

    @classmethod
    def _build_improvement_evidence_limits(
        cls, *, competency_breakdown, risk_indicators, critical_failures=(), language="en", role_code="", session=None,
    ):
        """Required competencies whose level this assessment could not
        determine. Reported alongside the Improvement Plan so they are never
        mistaken for skills gaps; no training is recommended for them.
        "Required" follows the session's role profile where it has one."""
        from api.evaluations.certificate_services import required_dimensions_for_role

        required = (
            cls._role_dimensions(session) if session is not None
            else set(required_dimensions_for_role(role_code))
        )
        failed_keys = {
            cls._risk_key_for_competency(f.get("competency_code"), f.get("competency_name")) for f in critical_failures
        }
        limits = []
        for risk_key, dimension in training.RISK_KEY_TO_DIMENSION.items():
            if dimension not in required or risk_key in failed_keys:
                continue
            risk = risk_indicators.get(risk_key) or {}
            rows = [
                row for row in competency_breakdown
                if cls._risk_key_for_competency(row.get("competency_code"), row.get("competency_name")) == risk_key
            ]
            assessed = next(
                (row for row in rows if row.get("assessment_status") not in {"NOT_ASSESSED", "INSUFFICIENT_EVIDENCE"}),
                None,
            )
            if risk.get("level") == "Not Assessed":
                status = (
                    training.INSUFFICIENT_EVIDENCE
                    if any(row.get("assessment_status") == "INSUFFICIENT_EVIDENCE" for row in rows)
                    else training.NOT_ASSESSED
                )
            elif risk.get("level") in {"High", "Medium"} and cls._is_low_confidence_only(risk_key, assessed):
                status = training.LOW_CONFIDENCE
            else:
                continue
            limits.append(
                training.build_evidence_limit_item(
                    dimension=dimension,
                    competency=cls._friendly_competency_name(risk_key.replace("_risk", ""), language=language),
                    status=status,
                    language=language,
                )
            )
        return limits

    @classmethod
    def _build_employer_readiness_message(cls, *, readiness_indicator, risk_indicators, override_triggered, language="en",
                                          has_gaps=False, gap_names=()):
        if readiness_indicator["code"] == "NOT_INCLUDED":
            return (
                "لا تشمل هذه الباقة مستوى الجاهزية. نتائج الكفاءات والفجوات أدناه للاطلاع."
                if language == "ar" else
                "This package does not include a readiness level. The competency results and gaps below are for information."
            )
        if readiness_indicator["code"] == "READY" and has_gaps:
            # Only a result scored before OUT-07 can be Ready with a gap.
            return (
                "استوفى المرشح المعايير وفق القاعدة المطبّقة وقت التقييم؛ توجد فجوة مؤكدة تحتاج إلى تدريب."
                if language == "ar" else
                "Met the criteria under the rule applied when it was scored; a confirmed gap needs training."
            )
        # Manager review of the sample reports, 15 Dec 2026: the message names
        # the competencies with a confirmed gap, so it always matches the
        # gap list and the Top Risks (it used to say "Safety readiness gap"
        # whenever the safety risk was High, whatever the gaps were).
        names = list(dict.fromkeys(gap_names or ()))
        if names and readiness_indicator["code"] in {"PARTIALLY_READY", "NOT_READY"}:
            joined = "، ".join(names) if language == "ar" else ", ".join(names)
            if language == "ar":
                lead = "لم يتم استيفاء متطلب جاهزية أساسي. " if override_triggered else ""
                tail = (
                    "يُنصح بالتدريب على هذه المجالات – راجع خطة التحسين."
                    if readiness_indicator["code"] == "PARTIALLY_READY"
                    else "يُنصح بإعادة التقييم بعد التدريب."
                )
                return f"{lead}فجوات مؤكدة في: {joined}. {tail}"
            lead = "A critical readiness requirement was not met. " if override_triggered else ""
            tail = (
                "Training in these areas is recommended – see the Improvement Plan."
                if readiness_indicator["code"] == "PARTIALLY_READY"
                else "Re-evaluation after training is recommended."
            )
            return f"{lead}Confirmed gaps in: {joined}. {tail}"
        if language == "ar":
            if override_triggered:
                return "لم يتم استيفاء متطلب جاهزية أساسي."
            if risk_indicators["safety_risk"]["level"] == "High":
                return "تم تحديد فجوة في جاهزية السلامة"
            if readiness_indicator["code"] == "READY":
                return "يستوفي المرشح معايير التقييم لهذا الدور."
            if readiness_indicator["code"] == "PARTIALLY_READY":
                return "تم تحديد فجوات في الجاهزية. يُنصح بالتدريب في مجالات محددة."
            if readiness_indicator["code"] == "INCOMPLETE":
                return "التغطية التقييمية غير كافية لتحديد الجاهزية لهذا الدور. يُنصح باستكمال التقييم."
            return "تم تحديد فجوات في الجاهزية. يُنصح بإعادة التقييم بعد التدريب."
        if override_triggered:
            return "A critical readiness requirement was not met."
        if risk_indicators["safety_risk"]["level"] == "High":
            return "Safety readiness gap identified"
        if readiness_indicator["code"] == "READY":
            return "Candidate meets the assessment criteria for this role."
        if readiness_indicator["code"] == "PARTIALLY_READY":
            return "Readiness gaps identified. Training in specific areas is recommended."
        if readiness_indicator["code"] == "INCOMPLETE":
            return "Assessment coverage was insufficient to determine readiness for this role. Completing the assessment is recommended."
        return "Readiness gaps identified. Re-evaluation after training is recommended."

    @classmethod
    def _derive_suggested_action(cls, *, readiness_indicator, override_triggered, language="en", has_gaps=False):
        if readiness_indicator["code"] == "NOT_INCLUDED":
            return (
                ("REVIEW_RESULTS", "مراجعة نتائج الكفاءات والفجوات")
                if language == "ar" else
                ("REVIEW_RESULTS", "Review the competency results and gaps")
            )
        if readiness_indicator["code"] == "READY" and has_gaps and not override_triggered:
            return (
                ("PROCEED_WITH_TRAINING", "المضي قدمًا مع التدريب على الفجوة المؤكدة")
                if language == "ar" else
                ("PROCEED_WITH_TRAINING", "Proceed, with training for the confirmed gap")
            )
        if language == "ar":
            if readiness_indicator["code"] == "READY" and not override_triggered:
                return "PROCEED", "المضي قدمًا"
            if readiness_indicator["code"] == "PARTIALLY_READY" and not override_triggered:
                return "CONSIDER_TRAINING", "يوصى بالتدريب – راجع خطة التحسين"
            if override_triggered:
                return "RE_EVALUATE_CRITICAL", "إعادة التقييم بعد تدريب حرج"
            if readiness_indicator["code"] == "INCOMPLETE":
                return "COMPLETE_ASSESSMENT", "استكمال التقييم"
            return "RE_EVALUATE", "إعادة التقييم"
        if readiness_indicator["code"] == "READY" and not override_triggered:
            return "PROCEED", "Proceed"
        if readiness_indicator["code"] == "PARTIALLY_READY" and not override_triggered:
            # Points to the gap-by-gap Improvement Plan rather than a bare
            # "Consider Training" (manager's clarification, 1 Dec 2026).
            return "CONSIDER_TRAINING", "Training Recommended – see Improvement Plan"
        if override_triggered:
            return "RE_EVALUATE_CRITICAL", "Re-evaluate after Critical Training"
        if readiness_indicator["code"] == "INCOMPLETE":
            return "COMPLETE_ASSESSMENT", "Complete Assessment"
        return "RE_EVALUATE", "Re-evaluate"

    @classmethod
    def _derive_evaluation_reliability(cls, *, session, summary, human_review_flags, response_evidence_summary, language="en"):
        # Management review, 12 Dec 2026: only a flag that questions how an
        # answer was captured or understood lowers reliability. A note about
        # the answer's content (e.g. "did not articulate any steps" on a
        # clear non-answer, which is a scoring result) is not a reliability
        # concern, and a typed answer cannot have a transcription problem.
        audio_responses = {
            item.get("candidate_response_id") for item in response_evidence_summary
            if item.get("traceability", {}).get("transcript_reference", {}).get("confidence") is not None
        }
        human_review_flags = [
            flag for flag in human_review_flags
            if flag.get("flag_type") == "low_confidence_interpretation"
            or (flag.get("flag_type") == "transcript_issue" and flag.get("candidate_response_id") in audio_responses)
        ]
        order_by_response = {
            item.get("candidate_response_id"): item.get("question_order") for item in response_evidence_summary
        }
        flagged_orders = sorted({
            order_by_response.get(flag.get("candidate_response_id")) for flag in human_review_flags
            if order_by_response.get(flag.get("candidate_response_id")) is not None
        })
        flagged = ", ".join(str(order) for order in flagged_orders)
        factors = []
        completeness = cls._derive_assessment_completeness(summary)
        stt_scores = [
            item.get("traceability", {}).get("transcript_reference", {}).get("confidence")
            for item in response_evidence_summary
            if item.get("traceability", {}).get("transcript_reference", {}).get("confidence") is not None
        ]
        avg_stt = sum(float(score) for score in stt_scores) / len(stt_scores) if stt_scores else 0.9
        # DOC-05 / AI-03: only claim what was captured. Audio quality is
        # reported only when answers were transcribed from audio, and no
        # practical observation is claimed: the platform records none.
        if language == "ar":
            factors.append("مقابلة مكتملة" if completeness >= 90 else f"اكتمال المقابلة {completeness}%")
            if not stt_scores:
                factors.append("إجابات مكتوبة؛ لم يتم تسجيل صوت")
            else:
                factors.append("جودة صوت جيدة" if avg_stt >= 0.8 else "جودة الصوت تتطلب مراجعة")
            factors.append(
                "اتساق عالٍ في الإجابات" if not human_review_flags
                else f"تعذّر تفسير بعض الإجابات بثقة كاملة (السؤال {flagged})" if flagged
                else "تعذّر تفسير بعض الإجابات بثقة كاملة"
            )
            if human_review_flags:
                return "متوسطة", factors
            if completeness >= 90 and avg_stt >= 0.8:
                return "مرتفعة", factors
            return "منخفضة", factors
        if completeness >= 90:
            factors.append("Complete interview")
        else:
            factors.append(f"Interview completeness {completeness}%")
        if not stt_scores:
            factors.append("Typed answers; no audio captured")
        elif avg_stt >= 0.8:
            factors.append("Good audio quality")
        else:
            factors.append("Audio quality requires review")
        if not human_review_flags:
            factors.append("High response consistency")
        elif flagged:
            factors.append(f"Some answers could not be interpreted with full confidence (Question {flagged})")
        else:
            factors.append("Some answers could not be interpreted with full confidence")
        if human_review_flags:
            return "Medium", factors
        if completeness >= 90 and avg_stt >= 0.8:
            return "High", factors
        return "Low", factors

    @classmethod
    def _derive_duration_ratio(cls, session):
        """Time taken as a share of the scheduled assessment time."""
        duration_minutes = cls._derive_assessment_duration_minutes(session)
        target_duration = (
            getattr(getattr(session, "package_session_config", None), "duration_minutes", None)
            or getattr(getattr(session, "config", None), "duration_minutes", None)
            or 0
        )
        return (duration_minutes / target_duration) if target_duration else 1

    @classmethod
    def _derive_assessment_quality(cls, *, session, summary, human_review_flags, response_evidence_summary, language="en"):
        # EXC-01, management decision 23 Oct 2026: completing faster than
        # scheduled never lowers quality below "Good", the certificate
        # minimum. Duration is kept for monitoring only: it separates
        # Excellent from Good and is reported as duration_ratio_percent.
        completeness = cls._derive_assessment_completeness(summary)
        duration_ratio = cls._derive_duration_ratio(session)
        stt_scores = [
            item.get("traceability", {}).get("transcript_reference", {}).get("confidence")
            for item in response_evidence_summary
            if item.get("traceability", {}).get("transcript_reference", {}).get("confidence") is not None
        ]
        avg_stt = sum(float(score) for score in stt_scores) / len(stt_scores) if stt_scores else 0.9
        has_evidence = bool(response_evidence_summary)

        if language == "ar":
            if completeness >= 90 and has_evidence and avg_stt >= 0.85 and duration_ratio >= 0.5 and not human_review_flags:
                return "ممتازة"
            if completeness >= 75 and has_evidence and avg_stt >= 0.7:
                return "جيدة"
            return "محدودة"
        if completeness >= 90 and has_evidence and avg_stt >= 0.85 and duration_ratio >= 0.5 and not human_review_flags:
            return "Excellent"
        if completeness >= 75 and has_evidence and avg_stt >= 0.7:
            return "Good"
        return "Limited"

    @classmethod
    def _build_assessment_methodology(cls, language="en"):
        # DOC-05 / AI-03: describe only the method actually used - scenario
        # questions answered by voice or text, scored by fixed rules. No
        # simulation, speech-analysis or task-observation claims.
        if language == "ar":
            method = "أسئلة سيناريو (إجابة صوتية أو مكتوبة) مقيّمة بقواعد ثابتة"
            evaluated_and_method = [
                ("تحديد المخاطر، التصرف الآمن، الإبلاغ", method),
                ("إجراءات النظافة، منع التلوث المتبادل", method),
                ("وضوح الإجابة واكتمالها، الإبلاغ والتسليم", method),
                ("تسلسل خطوات العمل ومعرفة المهام", method),
                ("النزاهة والموثوقية في مواقف العمل", method),
            ]
        else:
            method = "Scenario questions (voice or typed answers), scored by fixed rules"
            evaluated_and_method = [
                ("Hazard identification, safe action, reporting", method),
                ("Cleanliness procedures, cross-contamination prevention", method),
                ("Clarity and completeness of answers, reporting and handover", method),
                ("Step sequence and task knowledge", method),
                ("Integrity and reliability in workplace scenarios", method),
            ]
        dimensions = cls.CANONICAL_COMPETENCY_DIMENSIONS_AR if language == "ar" else cls.CANONICAL_COMPETENCY_DIMENSIONS
        return [
            {"domain": domain, "evaluated": evaluated, "method": method}
            for domain, (evaluated, method) in zip(dimensions, evaluated_and_method)
        ]

    # Maps each _build_critical_competency_status risk_key to the same
    # dimension code certificate_services.ROLE_COMPETENCY_CONFIG uses
    # (SAFETY/HYGIENE/COMMUNICATION/PRACTICAL_TASKS/BEHAVIORAL), so a role
    # migrated onto the Required/Critical model can be cross-referenced
    # against this report-layer status list directly.
    RISK_KEY_TO_DIMENSION = {
        "safety_risk": "SAFETY",
        "hygiene_risk": "HYGIENE",
        "communication_risk": "COMMUNICATION",
        "practical_tasks_risk": "PRACTICAL_TASKS",
        "integrity_risk": "BEHAVIORAL",
    }

    @classmethod
    def _build_critical_competency_status(
        cls, *, competency_breakdown, risk_indicators, language="en", role_code=None, session=None, improvement_plan=None,
    ):
        gap_cards = {card.get("dimension"): card for card in improvement_plan or []}
        # Labels come from CANONICAL_COMPETENCY_DIMENSIONS - not hardcoded
        # short names - so this section can't drift out of sync with the
        # full names Assessment Methodology and Full Competency Breakdown
        # already use.
        matchers = (
            (["safety"], "safety_risk"),
            (["hygiene", "clean", "sanitation"], "hygiene_risk"),
            (["communication", "language"], "communication_risk"),
            (["practical", "task"], "practical_tasks_risk"),
            (["integrity", "reliability", "behavior", "psych", "professional"], "integrity_risk"),
        )
        dimensions = cls.CANONICAL_COMPETENCY_DIMENSIONS_AR if language == "ar" else cls.CANONICAL_COMPETENCY_DIMENSIONS
        categories = [
            (label, tokens, risk_key)
            for label, (tokens, risk_key) in zip(dimensions, matchers)
        ]
        from api.evaluations.certificate_services import role_competency_config, role_dimension_criticality

        role_config = role_competency_config(
            role_code, getattr(session, "question_set_version", ""), getattr(session, "evaluation_tier", "")
        )
        role_marking = role_dimension_criticality(role_code, getattr(session, "question_set_version", "")) or {}
        items = []
        for label, tokens, risk_key in categories:
            # Management decision A1 (9 Dec 2026): a competency the role has
            # but this tier's questions don't cover (a Non-Critical one in a
            # Screening) is Not Assessed - never N/A, never a gap, never a 0.
            dimension = cls.RISK_KEY_TO_DIMENSION.get(risk_key)
            if (
                role_config is not None and dimension not in role_config
                and role_marking.get(dimension) in ("CRITICAL", "NON_CRITICAL")
            ):
                not_assessed_label = "غير مقيَّم" if language == "ar" else "Not Assessed"
                items.append(
                    {
                        "label": label,
                        "status_label": not_assessed_label,
                        "tone": "neutral",
                        "not_applicable": False,
                        "outside_scope": True,
                        "risk_level": "Low",
                        "risk_score": 0,
                        "score_display": not_assessed_label,
                        "percentage": 0,
                        "score": 0,
                        "max_score": 0,
                        "pass_threshold": 0,
                        "summary": (
                            "لا يشمله هذا الفحص الأولي، فهو يقيّم الكفاءات الحرجة للدور فقط. ليس فجوة ولا يُحتسب صفرًا."
                            if language == "ar" else
                            "Not covered by this screening, which assesses the role's Critical competencies only. "
                            "It is not a gap and is not scored as zero."
                        ),
                    }
                )
                continue
            # A dimension this role's Required/Critical config doesn't list
            # at all is Not Applicable - a deliberate exclusion, not a gap
            # in coverage - so it must never read the same as "we should
            # have assessed this and didn't" (NOT_ASSESSED/Insufficient
            # Evidence). Only applies to roles actually migrated onto that
            # config; every other role's dimensions are unaffected.
            if role_config is not None and cls.RISK_KEY_TO_DIMENSION.get(risk_key) not in role_config:
                na_label = "غير منطبق" if language == "ar" else "N/A"
                items.append(
                    {
                        "label": label,
                        "status_label": na_label,
                        "tone": "neutral",
                        "not_applicable": True,
                        "risk_level": "Low",
                        "risk_score": 0,
                        "score_display": na_label,
                        "percentage": 0,
                        "score": 0,
                        "max_score": 0,
                        "pass_threshold": 0,
                        "summary": (
                            "غير مطلوب لهذا الدور." if language == "ar" else "Not required for this role."
                        ),
                    }
                )
                continue
            competency = None
            for item in competency_breakdown:
                haystack = " ".join(
                    [
                        str(item.get("competency_code") or "").lower(),
                        str(item.get("competency_name") or "").lower(),
                    ]
                )
                if any(token in haystack for token in tokens):
                    competency = item
                    break
            risk = risk_indicators.get(risk_key, {}) if isinstance(risk_indicators, dict) else {}
            risk_level = risk.get("level", "Low")
            assessment_status = competency.get("assessment_status") if competency else "NOT_ASSESSED"
            if language == "ar":
                not_assessed_label, insufficient_label = "غير مقيَّم", "أدلة غير كافية"
                meets_label, gap_label = "يستوفي المعيار", "فجوة مؤكدة"
            else:
                not_assessed_label, insufficient_label = "Not Assessed", "Insufficient Evidence"
                meets_label, gap_label = "Meets Standard", "Gap Confirmed"
            # Management decision A1 (9 Dec 2026): one status per competency.
            # Gap Confirmed exactly when the improvement plan has a gap card
            # for it (or it is below its pass mark); otherwise Meets
            # Standard. The risk band is reported separately (risk_level),
            # never as the status.
            gap_card = gap_cards.get(dimension)
            below = bool(competency) and competency.get("status") == "BELOW_THRESHOLD"
            priority = ""
            if assessment_status in {"NOT_ASSESSED", "INSUFFICIENT_EVIDENCE"}:
                status_label = not_assessed_label if assessment_status == "NOT_ASSESSED" else insufficient_label
                tone = "neutral"
                score_display = status_label
            elif gap_card or below:
                priority = (gap_card or {}).get("priority_display") or ""
                status_label = f"{gap_label} · {priority}" if priority else gap_label
                tone = "danger"
                score_display = competency.get("score_display")
            else:
                status_label = meets_label
                tone = "good"
                score_display = competency.get("score_display")
            items.append(
                {
                    "label": label,
                    "status_label": status_label,
                    "tone": tone,
                    "not_applicable": False,
                    "gap_confirmed": tone == "danger",
                    "gap_priority": priority,
                    "risk_level": risk_level,
                    "risk_score": risk.get("risk_score", 0),
                    "score_display": score_display,
                    "percentage": competency.get("percentage") if competency else 0,
                    "score": competency.get("score") if competency else 0,
                    "max_score": competency.get("max_score") if competency else 0,
                    "pass_threshold": competency.get("pass_threshold") if competency else 0,
                    "summary": cls._join_evidence_sentences(risk.get("evidence") or [])
                    or ("لا توجد عوامل خطر محددة لهذا البُعد." if language == "ar" else "No risk factors identified for this dimension."),
                }
            )
        return items

    @classmethod
    def _build_required_competency_coverage(cls, *, role_code, critical_competency_status, language="en", session=None):
        """Required Competency Coverage for a role migrated onto the
        Required/Critical model (certificate_services.ROLE_COMPETENCY_CONFIG)
        - e.g. "3 of 4 (75%)" for driver with Communication Ability
        unassessed - computed with Not Applicable dimensions (Hygiene &
        Standards for driver) excluded from both the numerator and the
        denominator entirely, never counted as a missing required
        competency. Returns None for a role not on this model; callers
        fall back to the generic 5-dimension assessment_coverage/
        competencies_assessed_count fields in that case, unchanged."""
        from api.evaluations.certificate_services import role_competency_config

        if role_competency_config(
            role_code, getattr(session, "question_set_version", ""), getattr(session, "evaluation_tier", "")
        ) is None:
            return None
        # Not Applicable and outside-this-screening (Not Assessed) items are
        # not required for this assessment, so neither counts as missing.
        applicable = [
            item for item in critical_competency_status
            if not item.get("not_applicable") and not item.get("outside_scope")
        ]
        required = len(applicable)
        assessed = sum(1 for item in applicable if item.get("tone") != "neutral")
        percentage = round(assessed / required * 100, 2) if required else 0
        assessed_items = [item for item in applicable if item.get("tone") != "neutral"]
        total_score = sum(item.get("score") or 0 for item in assessed_items)
        total_max = sum(item.get("max_score") or 0 for item in assessed_items)
        score_on_assessed = round(float(total_score) / float(total_max) * 100, 2) if total_max else None
        return {
            "assessed": assessed,
            "required": required,
            "percentage": percentage,
            "is_complete": assessed == required,
            "label": (
                f"{assessed} من {required} ({percentage}%)" if language == "ar"
                else f"{assessed} of {required} ({percentage}%)"
            ),
            "status_label": (
                ("مكتملة" if assessed == required else "غير مكتملة")
                if language == "ar" else ("Complete" if assessed == required else "Incomplete")
            ),
            "not_applicable_labels": [item["label"] for item in critical_competency_status if item.get("not_applicable")],
            "score_on_assessed_competencies": score_on_assessed,
            "score_on_assessed_display": (
                "N/A" if score_on_assessed is None
                else (f"{score_on_assessed}%" if language != "ar" else f"{score_on_assessed}٪")
            ),
        }

    @classmethod
    def _build_consent_summary(cls, session, language="en"):
        agreement = session.candidate_consent_agreement
        candidate_consented = bool(agreement and agreement.status == "SIGNED")
        completed_label = "مكتمل" if language == "ar" else "Completed"
        not_completed_label = "غير مكتمل" if language == "ar" else "Not Completed"
        return {
            "candidate_consented": candidate_consented,
            "employer_status": completed_label if candidate_consented else not_completed_label,
            "consent_timestamp": agreement.accepted_at.isoformat() if agreement and agreement.accepted_at else None,
            "consent_version": agreement.version if agreement else None,
        }

    @classmethod
    def _build_identity_verification_summary(cls, session, language="en"):
        candidate = session.candidate
        captured_artifact = session.artifacts.filter(
            artifact_type__in=["WEBCAM_FRAME", "SELFIE_IMAGE"],
        ).order_by("-uploaded_at").first()
        reference_artifact = session.artifacts.filter(
            artifact_type="ID_DOCUMENT",
        ).order_by("-uploaded_at").first()

        timestamp_source = captured_artifact or reference_artifact
        timestamp = timestamp_source.uploaded_at.isoformat() if timestamp_source is not None else None
        verification_status = session.verification_status or "NOT_STARTED"
        employer_completed = bool(session.identity_verified)
        # Management review, 10 Dec 2026: identity verification is reported
        # apart from the competency readiness result, and says so.
        if language == "ar":
            status_display = "تم التحقق" if employer_completed else "لم يتم التحقق"
            readiness_note = (
                "التحقق من الهوية إجراء رقابي مستقل وليس جزءًا من نتيجة الجاهزية. "
                + ("تم التحقق من هوية المرشح في هذه الجلسة."
                   if employer_completed else
                   "لم يتم التحقق من هوية المرشح في هذه الجلسة؛ نتيجة الجاهزية مبنية على الإجابات فقط. "
                   "تحقّق من هوية المرشح قبل الاعتماد على النتيجة.")
            )
        else:
            status_display = "Verified" if employer_completed else "Not verified"
            readiness_note = (
                "Identity verification is a separate control and is not part of the competency readiness result. "
                + ("The candidate's identity was verified for this session."
                   if employer_completed else
                   "The candidate's identity was not verified for this session; the readiness result reflects "
                   "the answers only. Confirm the candidate's identity before relying on the result.")
            )
        return {
            "status_display": status_display,
            "readiness_note": readiness_note,
            "status": "VERIFIED" if session.identity_verified else "NOT_APPLICABLE",
            "method": "SESSION_IDENTITY_VERIFICATION" if session.identity_verified else None,
            "timestamp": timestamp,
            "verification_status": verification_status,
            "verification_label": cls._verification_status_label(verification_status),
            "employer_completed": employer_completed,
            "employer_status": ("مكتمل" if language == "ar" else "Completed") if employer_completed else ("غير مكتمل" if language == "ar" else "Not Completed"),
            "face_match_score": cls._decimal(session.face_match_score),
            "single_face_detected": bool(session.single_face_detected),
            "liveness_passed": cls._resolve_liveness_passed(session),
            "verification_duration_seconds": cls._derive_verification_duration_seconds(
                session,
                captured_artifact=captured_artifact,
                reference_artifact=reference_artifact,
            ),
            "captured_image_data_uri": (
                cls._file_to_data_uri(getattr(captured_artifact, "file", None))
                or cls._file_to_data_uri(getattr(candidate, "verification_photo", None))
                or cls._file_to_data_uri(getattr(candidate, "profile_photo", None))
                or cls._document_to_image_data_uri(getattr(candidate, "passport_document", None))
            ),
            "verified_photo_data_uri": (
                cls._document_to_image_data_uri(getattr(reference_artifact, "file", None))
                or cls._file_to_data_uri(getattr(candidate, "verification_photo", None))
                or cls._document_to_image_data_uri(getattr(candidate, "passport_document", None))
                or cls._file_to_data_uri(getattr(candidate, "profile_photo", None))
            ),
        }

    @classmethod
    def _build_evaluation_bands(cls, *, competency_breakdown, response_evidence_summary, overall_percentage):
        configs = [
            {
                "code": "COGNITIVE",
                "label": "Cognitive Skills",
                "description": "Problem Solving, Logic, Comprehension",
            },
            {
                "code": "BEHAVIORAL",
                "label": "Behavioral Traits",
                "description": "Adaptability, Integrity, Attitude",
            },
            {
                "code": "TASK_EXECUTION",
                "label": "Task Execution",
                "description": "Accuracy, Efficiency, Consistency",
            },
        ]
        grouped_scores = {config["code"]: [] for config in configs}

        for item in response_evidence_summary:
            grouped_scores[cls._resolve_evaluation_band(item)].append(float(item.get("percentage") or 0))

        fallback_percentage = float(overall_percentage or 0)
        fallback_by_band = {
            "COGNITIVE": cls._fallback_band_percentages(
                competency_breakdown=competency_breakdown,
                keywords=["communication", "language", "knowledge", "problem", "logic", "comprehension"],
            ),
            "BEHAVIORAL": cls._fallback_band_percentages(
                competency_breakdown=competency_breakdown,
                keywords=["behavior", "integrity", "reliability", "professional", "attitude", "patience", "teamwork"],
            ),
            "TASK_EXECUTION": cls._fallback_band_percentages(
                competency_breakdown=competency_breakdown,
                keywords=["task", "safety", "clean", "maintenance", "execution", "operation", "first aid"],
            ),
        }

        results = []
        for config in configs:
            percentages = grouped_scores[config["code"]] or fallback_by_band[config["code"]] or [fallback_percentage]
            score = int(round(sum(percentages) / len(percentages))) if percentages else int(round(fallback_percentage))
            results.append(
                {
                    **config,
                    "score": max(0, min(100, score)),
                    "out_of": 100,
                }
            )
        return results

    @classmethod
    def _fallback_band_percentages(cls, *, competency_breakdown, keywords):
        matches = []
        for item in competency_breakdown:
            haystack = " ".join(
                [
                    str(item.get("competency_code") or "").lower(),
                    str(item.get("competency_name") or "").lower(),
                ]
            )
            if any(keyword in haystack for keyword in keywords):
                matches.append(float(item.get("percentage") or 0))
        return matches

    @classmethod
    def _resolve_evaluation_band(cls, item):
        question_type = str(item.get("question_type") or "").strip().lower()
        competency_text = " ".join(
            [
                str(item.get("competency_code") or "").lower(),
                str(item.get("competency_name") or "").lower(),
            ]
        )

        if question_type in {"behavioral", "integrity"}:
            return "BEHAVIORAL"
        if question_type in {"safety", "task"}:
            return "TASK_EXECUTION"
        if question_type in {"communication", "knowledge", "situational", "scenario"}:
            return "COGNITIVE"

        if any(token in competency_text for token in ["behavior", "integrity", "reliability", "professional", "teamwork"]):
            return "BEHAVIORAL"
        if any(token in competency_text for token in ["task", "safety", "clean", "maintenance", "first aid"]):
            return "TASK_EXECUTION"
        return "COGNITIVE"

    @classmethod
    def _build_role_fit_summary(cls, *, evaluation, overall_percentage, evaluation_bands):
        band_scores = {
            item["code"]: float(item.get("score") or 0)
            for item in evaluation_bands
        }
        role_profiles = [
            {
                "code": "HK",
                "label": "Cleaning",
                "description": "Evaluates hygiene awareness, attention to detail, and task efficiency.",
                "weights": {"TASK_EXECUTION": 0.55, "BEHAVIORAL": 0.20, "COGNITIVE": 0.25},
            },
            {
                "code": "NA",
                "label": "Child Care",
                "description": "Assesses empathy, patience, responsibility, and safety awareness.",
                "weights": {"BEHAVIORAL": 0.45, "TASK_EXECUTION": 0.25, "COGNITIVE": 0.30},
            },
            {
                "code": "EC",
                "label": "Elderly Care",
                "description": "Measures compassion, reliability, communication, and personal care skills.",
                "weights": {"BEHAVIORAL": 0.50, "TASK_EXECUTION": 0.30, "COGNITIVE": 0.20},
            },
            {
                "code": "DR",
                "label": "Driver",
                "description": "Balances hazard awareness, consistency, and route decision-making.",
                "weights": {"TASK_EXECUTION": 0.45, "COGNITIVE": 0.35, "BEHAVIORAL": 0.20},
            },
            {
                "code": "KA",
                "label": "Kitchen Support",
                "description": "Highlights food safety, pacing, and team coordination.",
                "weights": {"TASK_EXECUTION": 0.50, "COGNITIVE": 0.20, "BEHAVIORAL": 0.30},
            },
            {
                "code": "MW",
                "label": "Maintenance",
                "description": "Measures task accuracy, troubleshooting, and dependable follow-through.",
                "weights": {"TASK_EXECUTION": 0.55, "COGNITIVE": 0.20, "BEHAVIORAL": 0.25},
            },
            {
                "code": "OT",
                "label": "General Support",
                "description": "General multi-signal fit across task execution, cognitive, and behavioral traits.",
                "weights": {"TASK_EXECUTION": 0.34, "COGNITIVE": 0.33, "BEHAVIORAL": 0.33},
            },
        ]

        scored_roles = []
        for profile in role_profiles:
            raw_score = 0
            for band_code, weight in profile["weights"].items():
                raw_score += band_scores.get(band_code, float(overall_percentage or 0)) * weight
            match_score = max(0, min(100, int(round(raw_score))))
            scored_roles.append(
                {
                    "code": profile["code"],
                    "label": profile["label"],
                    "description": profile["description"],
                    "match_score": match_score,
                    "match_label": cls._match_label(match_score),
                }
            )

        # DOC-05: no suitability claims for roles the candidate was not
        # assessed for - only the assessed role is returned.
        current_role_code = evaluation.candidate_job_role or getattr(evaluation.candidate, "job_role", "") or "OT"
        current_role = next((item for item in scored_roles if item["code"] == current_role_code), None)
        return [current_role] if current_role is not None else []

    @classmethod
    def _build_privacy_commitments(cls):
        return [
            {
                "title": "End-to-End Encryption",
                "description": "All assessment data is encrypted in transit and at rest.",
                "retention_days": 30,
            },
            {
                "title": "Purpose Limitation",
                "description": "Candidate data is used strictly for evaluation and hiring workflows.",
                "retention_days": 30,
            },
            {
                "title": "Minimal Data Retention",
                "description": "Only essential interview records are retained for a limited audit window.",
                "retention_days": 30,
            },
            {
                "title": "User Consent & Control",
                "description": "Candidate consent, disclosure, and privacy acknowledgements are captured before assessment.",
                "retention_days": 30,
            },
        ]

    @classmethod
    def _build_compliance_badges(cls):
        return ["GDPR", "ISO/IEC 27001", "SOC 2 Type II"]

    @classmethod
    def _verification_status_label(cls, status):
        labels = {
            "VERIFIED": "Verified",
            "PENDING": "Pending",
            "FAILED": "Failed",
            "NOT_STARTED": "Not Started",
        }
        return labels.get((status or "").upper(), status or "Not Started")

    @classmethod
    def _resolve_liveness_passed(cls, session):
        for log in session.integrity_logs.order_by("-detected_at")[:10]:
            details = log.details or {}
            if details.get("liveness_passed") is not None:
                return bool(details.get("liveness_passed"))
        return True if session.identity_verified else None

    @classmethod
    def _derive_verification_duration_seconds(cls, session, *, captured_artifact, reference_artifact):
        timestamps = [
            artifact.uploaded_at
            for artifact in (captured_artifact, reference_artifact)
            if artifact is not None and artifact.uploaded_at is not None
        ]
        if len(timestamps) < 2:
            return None
        return round((max(timestamps) - min(timestamps)).total_seconds(), 1)

    @classmethod
    def _file_to_data_uri(cls, file_field):
        if not file_field:
            return None
        file_name = getattr(file_field, "name", "") or ""
        mime_type = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
        if not mime_type.startswith("image/"):
            return None
        try:
            file_field.open("rb")
            encoded = base64.b64encode(file_field.read()).decode("ascii")
        except Exception:
            return None
        finally:
            try:
                file_field.close()
            except Exception:
                pass
        return f"data:{mime_type};base64,{encoded}"

    @classmethod
    def _document_to_image_data_uri(cls, file_field):
        return cls._file_to_data_uri(file_field) or cls._pdf_file_to_png_data_uri(file_field)

    @classmethod
    def _pdf_file_to_png_data_uri(cls, file_field):
        if not file_field:
            return None

        file_name = getattr(file_field, "name", "") or ""
        if Path(file_name).suffix.lower() != ".pdf":
            return None

        pdftoppm_path = shutil.which("pdftoppm")
        if not pdftoppm_path:
            return None

        try:
            file_field.open("rb")
        except Exception:
            return None

        try:
            with tempfile.TemporaryDirectory(prefix="report-pdf-preview-") as tmpdir:
                source_path = Path(tmpdir) / "reference.pdf"
                output_prefix = str(Path(tmpdir) / "reference-page")

                with open(source_path, "wb") as source_file:
                    if hasattr(file_field, "chunks"):
                        for chunk in file_field.chunks():
                            source_file.write(chunk)
                    else:
                        source_file.write(file_field.read())

                subprocess.run(
                    [
                        pdftoppm_path,
                        "-f",
                        "1",
                        "-l",
                        "1",
                        "-singlefile",
                        "-png",
                        str(source_path),
                        output_prefix,
                    ],
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30,
                )

                image_path = Path(f"{output_prefix}.png")
                if not image_path.exists():
                    return None

                encoded = base64.b64encode(image_path.read_bytes()).decode("ascii")
                return f"data:image/png;base64,{encoded}"
        except Exception:
            return None
        finally:
            try:
                file_field.close()
            except Exception:
                pass

    @classmethod
    def _match_label(cls, score):
        if score >= 88:
            return "Excellent Match"
        if score >= 75:
            return "Strong Match"
        return "Potential Match"

    @classmethod
    def _build_audit_log_stub(cls, *, evaluation, generated_at):
        return {
            "created_by": cls.GENERATED_BY,
            "created_at": generated_at.isoformat(),
            "events": [
                {"event": "REPORT_GENERATED", "timestamp": generated_at.isoformat()},
                {"event": "RULE_ENGINE_DECISION_RECORDED", "timestamp": generated_at.isoformat()},
            ],
            "evaluation_id": str(evaluation.public_id),
        }

    @classmethod
    def _calculate_document_hash(cls, payload):
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @classmethod
    def _build_qr_verification_url(cls, *, report_number):
        frontend_url = (getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
        if not frontend_url or "localhost" in frontend_url or "127.0.0.1" in frontend_url:
            frontend_url = cls.PUBLIC_VERIFY_FRONTEND_URL
        return f"{frontend_url}/en/verify-report?id={report_number}"

    @classmethod
    def _derive_qr_verification_status(cls, report_status, language="en"):
        if language == "ar":
            if report_status == EvaluationReport.STATUS_SUPERSEDED:
                return "مستبدل"
            if report_status == EvaluationReport.STATUS_REVOKED:
                return "ملغى"
            return "أصلي"
        if report_status == EvaluationReport.STATUS_SUPERSEDED:
            return "Superseded"
        if report_status == EvaluationReport.STATUS_REVOKED:
            return "Revoked"
        return "Authentic"

    @classmethod
    def _derive_role_profile_version(cls, session):
        role_code = (session.role_code or "ROLE").upper().replace(" ", "-")
        version = session.question_set_version or "1.0"
        return f"{role_code}-{version}"

    @classmethod
    def _localized_target_role(cls, session, evaluation, language):
        """Employer-facing role name (assessment_context.target_role) - the
        only role-name field actually rendered on the Arabic report
        template. ROLE_NAME_AR lives in evaluations/certificate_services.py
        (translation need came up there first, for the certificate) and is
        imported lazily here to avoid a module-level import cycle - that
        module already imports from this one lazily for the same reason,
        in its own _role_profile_version."""
        role_name = (session.role_name if session else "") or evaluation.get_candidate_job_role_display()
        if language == "ar" and session and session.role_code:
            from api.evaluations.certificate_services import ROLE_NAME_AR

            translated = ROLE_NAME_AR.get(session.role_code)
            if translated:
                return translated
        return role_name

    @classmethod
    def _build_candidate_reference(cls, candidate):
        token = str(candidate.public_id).split("-")[0].upper()
        year = timezone.now().year
        return f"ML-REF-{year}-{token}"

    @classmethod
    def _build_candidate_snapshot(cls, candidate, session):
        return {
            "full_name": candidate.get_full_name(),
            "email": candidate.email,
            "passport_id": candidate.passport_id,
            "role_name": session.role_name or candidate.get_job_role_display(),
            "preferred_language": cls._display_language(candidate.preferred_language),
        }

    @classmethod
    def _display_language(cls, value, language="en"):
        if language == "ar":
            mapping_ar = {
                "EN": "الإنجليزية",
                "AR": "العربية",
                "FR": "الفرنسية",
                "ES": "الإسبانية",
                "DE": "الألمانية",
                "ZH": "الصينية",
            }
            return mapping_ar.get((value or "").upper(), mapping_ar["EN"])
        mapping = {
            "EN": "English",
            "AR": "Arabic",
            "FR": "French",
            "ES": "Spanish",
            "DE": "German",
            "ZH": "Chinese",
        }
        return mapping.get((value or "").upper(), value or "English")

    @classmethod
    def _derive_assessment_duration_seconds(cls, session):
        if session.started_at and session.ended_at:
            return max(0, int((session.ended_at - session.started_at).total_seconds()))
        return None

    @classmethod
    def _duration_display(cls, session, *, answered=0, language="en"):
        """Management review, 12 Dec 2026: the measured time is shown to the
        second with the time per answer, instead of whole minutes rounded
        down (70 seconds used to read "1 minutes"). Facts only - duration
        never changes the result (EXC-01)."""
        seconds = cls._derive_assessment_duration_seconds(session)
        ar = language == "ar"
        if seconds is None:
            minutes = cls._derive_assessment_duration_minutes(session)
            return f"{minutes} دقيقة (المدة المجدولة)" if ar else f"{minutes} min (scheduled time)"
        minutes, rest = divmod(seconds, 60)
        if ar:
            text = f"{minutes} دقيقة و{rest} ثانية" if minutes else f"{rest} ثانية"
        else:
            text = f"{minutes} min {rest} s" if minutes else f"{rest} s"
        if answered:
            per_answer = int(round(seconds / answered))
            text += (
                f" ({answered} إجابات، بمعدل {per_answer} ثانية لكل إجابة)" if ar
                else f" ({answered} answers, about {per_answer} s per answer)"
            )
        return text

    @classmethod
    def _derive_assessment_duration_minutes(cls, session):
        if session.started_at and session.ended_at:
            return max(1, int((session.ended_at - session.started_at).total_seconds() // 60))
        if session.package_session_config and session.package_session_config.duration_minutes:
            return session.package_session_config.duration_minutes
        return session.config.duration_minutes

    @classmethod
    def _derive_assessment_completeness(cls, summary):
        """Scored answers as a share of the questions the session assigned.
        Counting only the answers that exist would read 100% for a session
        ended with questions never answered (full-system review CER-01)."""
        metadata = getattr(summary, "metadata", None)
        assigned_questions = metadata.get("assigned_question_count") if isinstance(metadata, dict) else None
        assigned = max(summary.total_response_count or 0, int(assigned_questions or 0))
        if not assigned:
            return 0
        return int(round((summary.evaluated_response_count / assigned) * 100))

    @classmethod
    def _derive_overall_score_display(cls, *, overall_percentage, overall_score_available, unavailable_reason=None, language="en"):
        if not overall_score_available:
            if language == "ar":
                if unavailable_reason == "EVALUATOR_RATING_PENDING":
                    return "بانتظار تقييم المقيّم"
                return "غير متوفر بالكامل"
            if unavailable_reason == "EVALUATOR_RATING_PENDING":
                return "Pending Evaluator Rating"
            return "Not fully available"
        return str(cls._rounded_whole(overall_percentage))

    @classmethod
    def _derive_assessment_coverage(cls, critical_competency_status):
        """Per-dimension coverage for the Assessment Coverage panel - must
        reflect each dimension's real assessed/not-assessed status (same
        "tone != neutral" signal _derive_competency_coverage counts with),
        not a fixed all-5-covered list. A dimension with no evidence has to
        render as not covered here, or it visually contradicts its own
        "Not Assessed" status shown elsewhere in the same report.
        not_applicable is carried through so the template can show "N/A"
        instead of "(Not Assessed)" for a dimension the role's config
        deliberately excludes (e.g. Hygiene & Standards for driver) -
        those two states are not the same claim and must not read the
        same way."""
        return [
            {
                "label": item["label"],
                "covered": item.get("tone") != "neutral",
                "not_applicable": bool(item.get("not_applicable")),
                "outside_scope": bool(item.get("outside_scope")),
            }
            for item in critical_competency_status
        ]

    @classmethod
    def _derive_competency_coverage(cls, critical_competency_status):
        """How many of the 5 canonical dimensions actually have evidence -
        distinct from assessment_completeness (which only measures whether
        submitted responses were scored, not whether enough competencies
        were administered at all)."""
        return sum(1 for item in critical_competency_status if item.get("tone") != "neutral")

    @classmethod
    def _rounded_whole(cls, value):
        if value in (None, ""):
            return 0
        return int(round(float(value)))

    @classmethod
    def _render_employer_pdf(cls, *, report_payload, report_number):
        employer_payload = cls._sanitize_employer_payload(report_payload)
        language = report_payload.get("language", "en")
        template_name = "reports/employer_report_ar.html" if language == "ar" else "reports/employer_report.html"
        context = {
            "report": employer_payload,
            "report_number": report_number,
            "qr_data_uri": cls._build_qr_data_uri(employer_payload.get("qr_verification_url", "")),
            "logo_data_uri": cls._logo_data_uri(),
        }
        if language == "ar":
            from api.core.pdf_fonts import arabic_font_context

            context.update(arabic_font_context())
        html = render_to_string(template_name, context)

        if HTML is not None:
            try:
                pdf_bytes = HTML(
                    string=html,
                    base_url=str(getattr(settings, "BASE_DIR", "")),
                ).write_pdf()
                pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
                return pdf_bytes, pdf_hash
            except Exception:
                pass

        playwright_pdf = cls._render_employer_pdf_via_playwright(html=html)
        if playwright_pdf is not None:
            pdf_hash = hashlib.sha256(playwright_pdf).hexdigest()
            return playwright_pdf, pdf_hash

        chrome_pdf = cls._render_employer_pdf_via_chrome(html=html)
        if chrome_pdf is not None:
            pdf_hash = hashlib.sha256(chrome_pdf).hexdigest()
            return chrome_pdf, pdf_hash

        pdf_lines = cls._build_employer_pdf_lines(
            report_payload=employer_payload,
            report_number=report_number,
        )
        pdf_bytes = cls._build_simple_pdf(pdf_lines)
        pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
        return pdf_bytes, pdf_hash

    @classmethod
    def _render_html_to_pdf(cls, html):
        """Generic HTML->PDF for the two documents-bundle files below (see
        build_documents_zip) - the same WeasyPrint/Playwright/Chrome fallback
        chain _render_employer_pdf uses, minus its report-payload-specific
        last-resort text fallback (_build_employer_pdf_lines/_build_simple_pdf
        only know how to render an employer report's own shape). All three
        engines unavailable is treated as a real error here rather than
        silently degrading to a blank document."""
        if HTML is not None:
            try:
                return HTML(string=html, base_url=str(getattr(settings, "BASE_DIR", ""))).write_pdf()
            except Exception:
                pass

        playwright_pdf = cls._render_employer_pdf_via_playwright(html=html)
        if playwright_pdf is not None:
            return playwright_pdf

        chrome_pdf = cls._render_employer_pdf_via_chrome(html=html)
        if chrome_pdf is not None:
            return chrome_pdf

        raise EvaluationReportError("No PDF rendering engine is available on this server.")

    @classmethod
    def _build_qa_rows(cls, report):
        """Question + the candidate's own actual answer text, keyed by the
        question's own stable public_id (question_id) - the same id
        _build_response_evidence's rows carry - so the merge in
        _build_qa_and_score_rows below is a real ID-based join, never a
        question_order/array-position association. question_order is still
        attached for display numbering only ("Q1", "Q2", ...); it plays no
        role in matching a row to its evidence/score. Deliberately separate
        from evidence_summary (which only carries `has_transcript: bool`,
        never the literal transcript, since that payload is built for the
        employer-facing structured report). Prefers the translated
        transcript (most readable to whoever downloads the bundle), falling
        back to the original-language transcript when no translation exists
        or it failed."""
        responses = (
            CandidateResponse.objects.filter(session_id=report.session_id)
            .select_related("question")
            .order_by("question__question_order", "created_at")
        )
        rows = []
        for response in responses:
            answer = (
                response.translated_transcript
                or response.original_transcript
                or response.transcript
                or ""
            ).strip()
            rows.append(
                {
                    "question_id": str(response.question.public_id),
                    "response_id": str(response.public_id),
                    "question_order": response.question.question_order,
                    "question_text": response.question.question_text,
                    "answer_text": answer,
                }
            )
        return rows

    @classmethod
    def _build_qa_and_score_rows(cls, report, language=None):
        """One row per question, combining the candidate's actual answer
        text (see _build_qa_rows) with its score/result/explanation. The
        score/explanation side can't come from report.report_payload -
        see _build_response_evidence's docstring at its call site below for
        why - so it's rebuilt fresh from ResponseEvaluationResult, the same
        way generate_for_evaluation itself does, then joined to the answer
        rows by the question's own public_id (question_id) - a stable,
        ID-based relationship. Never joined by question_order or array
        position, so two rows can never swap content because of ordering,
        renumbering, or a gap in the sequence."""
        language = language or cls.report_language_of(report)
        summary = report.evaluation.session_summaries.select_related("rule_set").first()
        response_results = []
        if summary is not None:
            response_results = list(
                ResponseEvaluationResult.objects.filter(
                    evaluation=report.evaluation,
                    rule_set=summary.rule_set,
                )
                .select_related("question", "response", "rule_set")
                .order_by("question__question_order", "created_at")
            )
        evidence_by_question_id = {
            row["question_id"]: row
            for row in cls._build_response_evidence(response_results, language=language)
        }
        rows = []
        for qa_row in cls._build_qa_rows(report):
            evidence = evidence_by_question_id.get(qa_row["question_id"], {})
            rows.append({**qa_row, **evidence, "answer_text": qa_row["answer_text"], "scored": bool(evidence)})
        return rows

    @classmethod
    def render_ai_analysis_pdf(cls, report, language=None):
        return cls._render_qa_and_score_pdf(report, language=language)

    @classmethod
    def _render_qa_and_score_pdf(cls, report, language=None):
        localized = cls.localized_report_data(report, language)
        payload = localized["report_payload"] or {}
        language = localized["language"]
        template_name = "reports/qa_and_score_ar.html" if language == "ar" else "reports/qa_and_score.html"
        rows = cls._build_qa_and_score_rows(report, language=language)
        executive_summary = payload.get("executive_summary", {})
        context = {
            "rows": rows,
            "report_number": report.report_number,
            "assessment_context": payload.get("assessment_context", {}),
            "executive_summary": executive_summary,
            # From the scored answers themselves, so reports stored before
            # critical_override existed are described correctly too.
            "critical_override": bool(executive_summary.get("override_triggered"))
            and any(row.get("critical_failure") for row in rows),
            "logo_data_uri": cls._logo_data_uri(),
            "header_meta": cls._document_header_meta(payload.get("assessment_context", {}), report.report_number,
                                                     language),
        }
        if language == "ar":
            from api.core.pdf_fonts import arabic_font_context

            context.update(arabic_font_context())
        return cls._render_html_to_pdf(render_to_string(template_name, context))

    _TRANSCRIPT_LANGUAGE_NAMES = {
        "en": ("English", "الإنجليزية"), "ar": ("Arabic", "العربية"), "am": ("Amharic", "الأمهرية"),
        "hi": ("Hindi", "الهندية"), "ur": ("Urdu", "الأردية"), "tl": ("Filipino", "الفلبينية"),
        "fil": ("Filipino", "الفلبينية"), "sw": ("Swahili", "السواحيلية"), "fr": ("French", "الفرنسية"),
    }

    @classmethod
    def render_transcript_pdf(cls, evaluation, *, transcript, conversation, language="en"):
        """The interview transcript as a PDF in the reports' look: for an AI
        interview each question with the answer and its translation, for a
        scheduled interview each turn of the call (pass its conversation)."""
        ar = language == "ar"

        def language_name(code):
            key = str(code or "").split("-")[0].lower()
            names = cls._TRANSCRIPT_LANGUAGE_NAMES.get(key)
            return (names[1] if ar else names[0]) if names else (str(code or "").upper() or "—")

        def text_dir(value):
            # Each text keeps its own direction, so an English answer in the
            # Arabic transcript doesn't get its punctuation flipped.
            return "rtl" if re.search(r"[؀-ۿ]", value or "") else "ltr"

        session = evaluation.session if evaluation.session_id else None
        report = evaluation.reports.filter(report_status="ACTIVE").first()
        when = evaluation.completed_at or evaluation.scheduled_date
        scheduled = bool(conversation)
        context = {
            "rtl": ar,
            "logo_data_uri": cls._logo_data_uri(),
            # (label, value, keep on one line)
            "header_meta": [
                ("المرشح" if ar else "Candidate",
                 f"{evaluation.candidate_first_name} {evaluation.candidate_last_name}".strip(), False),
                ("الوظيفة المستهدفة" if ar else "Target role", getattr(session, "role_name", "") or "", False),
                ("طريقة التقييم" if ar else "Method",
                 ("بقيادة صاحب العمل" if ar else "Employer-led") if scheduled
                 else ("مقابلة بالذكاء الاصطناعي" if ar else "AI interview"), False),
                ("التاريخ" if ar else "Date", timezone.localtime(when).strftime("%Y-%m-%d") if when else "", True),
                ("رقم التقرير" if ar else "Report", report.report_number if report else "", True),
            ],
            "turns": [{
                "number": index + 1,
                "speaker": ("المرشح" if ar else "Candidate") if turn.get("speaker_role") == "CANDIDATE"
                else ("المقيّم" if ar else "Evaluator"),
                "is_candidate": turn.get("speaker_role") == "CANDIDATE",
                "time": str(turn.get("sent_at") or "")[11:16],
                "typed": turn.get("input_mode") == "TEXT",
                "original": turn.get("original_text") or "",
                "original_dir": text_dir(turn.get("original_text")),
                "original_language": language_name(turn.get("source_language")),
                "translation": turn.get("translated_text") or "",
                "translation_dir": text_dir(turn.get("translated_text")),
                "translation_language": language_name(turn.get("target_language")),
            } for index, turn in enumerate(conversation)],
            "questions": [{
                "number": index + 1,
                "question": item["question"],
                "question_dir": text_dir(item["question"]),
                "answers": [{
                    "original": (response.get("original") or "").strip(),
                    "original_dir": text_dir(response.get("original")),
                    "original_language": language_name(response.get("language")),
                    "translation": (response.get("translation") or "").strip(),
                    "translation_dir": text_dir(response.get("translation")),
                    "translation_language": language_name(response.get("translation_language")),
                } for response in item["responses"]],
            } for index, item in enumerate(transcript)] if not scheduled else [],
            "reference": str(evaluation.public_id),
        }
        if ar:
            from api.core.pdf_fonts import arabic_font_context

            context.update(arabic_font_context())
        return cls._render_html_to_pdf(render_to_string("reports/transcript.html", context))

    @staticmethod
    def _document_header_meta(assessment_context, report_number, language):
        """(label, value, keep on one line) for the details strip under the
        score report header."""
        ar = language == "ar"
        date = str(assessment_context.get("assessment_date") or "")[:10]
        return [
            ("المرشح" if ar else "Candidate", assessment_context.get("candidate_name"), False),
            ("الوظيفة المستهدفة" if ar else "Target role", assessment_context.get("target_role"), False),
            ("رقم التقرير" if ar else "Report", report_number, True),
            ("تاريخ التقييم" if ar else "Assessment date", date, True),
        ]

    @classmethod
    def build_documents_zip(cls, report, language=None):
        """Bundles every document for one evaluation into a single zip:
        the existing transcript/evidence report PDF, the existing
        certificate PDF (when one has been issued - not every evaluation
        has one, e.g. a NOT_READY result), and one new file built fresh
        from live data each time (never cached) - each question paired with
        the candidate's actual answer and that answer's score/result/
        explanation together, plus the overall readiness result up top."""
        rendition = cls.rendition_for(report, language) if language else None
        if rendition is not None:
            transcript_pdf_bytes = cls.rendition_pdf(rendition)
        elif not report.employer_pdf or not (
            report.employer_pdf.name and report.employer_pdf.storage.exists(report.employer_pdf.name)
        ):
            try:
                transcript_pdf_bytes, _hash = cls.render_existing_pdf(report)
            except EvaluationReportError:
                transcript_pdf_bytes = None
        else:
            report.employer_pdf.open("rb")
            transcript_pdf_bytes = report.employer_pdf.read()
            report.employer_pdf.close()

        certificate = getattr(report.evaluation, "certificate", None)
        certificate_bytes = None
        if certificate is not None and certificate.pdf_file:
            certificate.pdf_file.open("rb")
            certificate_bytes = certificate.pdf_file.read()
            certificate.pdf_file.close()

        qa_and_score_pdf_bytes = cls._render_qa_and_score_pdf(report, language=language)

        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            if transcript_pdf_bytes:
                archive.writestr(f"{report.report_number}-transcript.pdf", transcript_pdf_bytes)
            if certificate_bytes:
                archive.writestr(f"{certificate.certificate_id or report.report_number}-certificate.pdf", certificate_bytes)
            archive.writestr(f"{report.report_number}-questions-answers-and-score.pdf", qa_and_score_pdf_bytes)
        buffer.seek(0)
        return buffer.getvalue()

    @classmethod
    def _logo_data_uri(cls):
        if cls._logo_data_uri_cache is None:
            try:
                encoded = base64.b64encode(cls.LOGO_PATH.read_bytes()).decode("ascii")
                cls._logo_data_uri_cache = f"data:image/png;base64,{encoded}"
            except Exception:
                cls._logo_data_uri_cache = None
        return cls._logo_data_uri_cache

    @classmethod
    def _render_employer_pdf_via_playwright(cls, *, html):
        playwright_binary = shutil.which("playwright")
        if not playwright_binary:
            return None

        with tempfile.TemporaryDirectory(prefix="meritlense-report-pw-") as temp_dir:
            temp_path = Path(temp_dir)
            html_path = temp_path / "employer-report.html"
            pdf_path = temp_path / "employer-report.pdf"
            html_path.write_text(html, encoding="utf-8")

            command_sets = [
                [
                    playwright_binary,
                    "pdf",
                    "--channel",
                    "chrome",
                    "--paper-format",
                    "A4",
                    "--wait-for-timeout",
                    "1200",
                    html_path.resolve().as_uri(),
                    str(pdf_path),
                ],
                [
                    playwright_binary,
                    "pdf",
                    "--paper-format",
                    "A4",
                    "--wait-for-timeout",
                    "1200",
                    html_path.resolve().as_uri(),
                    str(pdf_path),
                ],
            ]

            for command in command_sets:
                try:
                    subprocess.run(
                        command,
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=90,
                    )
                except (OSError, subprocess.SubprocessError):
                    continue

                if pdf_path.exists():
                    return pdf_path.read_bytes()

        return None

    @classmethod
    def _render_employer_pdf_via_chrome(cls, *, html):
        chrome_binary = cls._resolve_chrome_binary()
        if not chrome_binary:
            return None

        with tempfile.TemporaryDirectory(prefix="meritlense-report-") as temp_dir:
            temp_path = Path(temp_dir)
            html_path = temp_path / "employer-report.html"
            pdf_path = temp_path / "employer-report.pdf"
            profile_dir = temp_path / "chrome-profile"
            cache_dir = temp_path / "xdg-cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            html_path.write_text(html, encoding="utf-8")
            chrome_env = os.environ.copy()
            chrome_env.setdefault("XDG_CACHE_HOME", str(cache_dir))

            chrome_commands = [
                [
                    chrome_binary,
                    "--headless=new",
                    "--disable-gpu",
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-sync",
                    "--metrics-recording-only",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--allow-file-access-from-files",
                    "--no-pdf-header-footer",
                    f"--user-data-dir={profile_dir}",
                    f"--print-to-pdf={pdf_path}",
                    "--print-to-pdf-no-header",
                    html_path.resolve().as_uri(),
                ],
                [
                    chrome_binary,
                    "--headless",
                    "--disable-gpu",
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-sync",
                    "--metrics-recording-only",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--allow-file-access-from-files",
                    "--no-pdf-header-footer",
                    f"--user-data-dir={profile_dir}",
                    f"--print-to-pdf={pdf_path}",
                    "--print-to-pdf-no-header",
                    html_path.resolve().as_uri(),
                ],
            ]

            for command in chrome_commands:
                try:
                    subprocess.run(
                        command,
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=90,
                        env=chrome_env,
                    )
                except (OSError, subprocess.SubprocessError):
                    continue

                if pdf_path.exists():
                    return pdf_path.read_bytes()

        return None

    @classmethod
    def _resolve_chrome_binary(cls):
        configured = [
            getattr(settings, "CHROME_BIN", ""),
        ]
        configured.extend(
            [
                os_value
                for os_value in [
                    os.environ.get("GOOGLE_CHROME_BIN"),
                    os.environ.get("CHROME_BIN"),
                ]
                if os_value
            ]
        )

        discovered = [
            shutil.which("google-chrome"),
            shutil.which("chromium"),
            shutil.which("chromium-browser"),
            shutil.which("chrome"),
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]

        for candidate in configured + discovered:
            if candidate and Path(candidate).exists():
                return candidate
        return None

    @classmethod
    def _build_qr_data_uri(cls, verification_url):
        if not verification_url or qrcode is None:
            return None
        qr_image = qrcode.make(verification_url)
        buffer = BytesIO()
        qr_image.save(buffer, format="PNG")
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"data:image/png;base64,{encoded}"

    @classmethod
    def _build_employer_pdf_lines(cls, *, report_payload, report_number):
        context = report_payload.get("assessment_context", {})
        summary = report_payload.get("executive_summary", {})
        readiness = summary.get("readiness_indicator", {})
        methodology = report_payload.get("assessment_methodology", [])
        critical_status = report_payload.get("critical_competency_status", [])
        competency_breakdown = report_payload.get("competency_breakdown", [])
        risk_indicators = report_payload.get("risk_indicators", {})
        evidence_summary = report_payload.get("evidence_summary", [])
        improvement_plan = report_payload.get("improvement_plan", [])
        identity = report_payload.get("identity_verification", {})
        integrity = report_payload.get("document_integrity", {})

        lines = [
            report_payload.get("report_name", "MeritLense Workforce Readiness Assessment Report"),
            report_payload.get("classification", "CONFIDENTIAL - Internal Use Only"),
            f"Report Number: {report_number}",
            f"Report Version: {report_payload.get('report_version', '')}",
            f"Generated At: {report_payload.get('generated_at', '')}",
            f"Generated By: {report_payload.get('generated_by', '')}",
            "",
            "Assessment Context",
            f"Target Role: {context.get('target_role', '')}",
            f"Assessment Date: {context.get('assessment_date', '')}",
            f"Assessment Status: {context.get('assessment_status', '')}",
            f"Assessment Duration Minutes: {context.get('assessment_duration_minutes', '')}",
            f"Assessment Quality: {context.get('assessment_quality', '')}",
            f"Candidate Reference: {context.get('candidate_reference', '')}",
            f"Assessment Language: {context.get('assessment_language', '')}",
            "",
            "Executive Summary",
            f"Readiness Indicator: {readiness.get('display', readiness.get('value', ''))}",
            f"Readiness Reason: {(summary.get('readiness_reason') or {}).get('employer_message', '')}",
            f"Overall Score: {summary.get('overall_score_display', summary.get('overall_score', ''))}"
            f"{'%' if summary.get('overall_score_available', True) else ''}",
            f"Assessment Scope: {summary.get('assessment_scope', '')}",
            f"Suggested Action: {summary.get('suggested_action_display', '')}",
            f"Assessment Coverage: {', '.join(item['label'] + ('' if item['covered'] else ' (Not Assessed)') for item in context.get('assessment_coverage', []))}",
            f"Evaluation Reliability: {summary.get('evaluation_reliability', '')}",
        ]
        for factor in summary.get("reliability_factors", []):
            lines.append(f"  - {factor}")
        lines.extend(["", "Top Strengths"])
        for strength in summary.get("top_strengths", []):
            lines.append(f"- {strength}")
        lines.extend(["", "Top Risks"])
        for risk in summary.get("top_risks", []):
            lines.append(f"- {risk}")
        lines.extend(["", "Assessment Methodology"])
        for item in methodology:
            lines.extend(
                [
                    f"- {item.get('domain', '')}",
                    f"  Evaluated: {item.get('evaluated', '')}",
                    f"  Method: {item.get('method', '')}",
                ]
            )
        lines.extend(["", "Critical Competency Status"])
        for item in critical_status:
            lines.append(
                f"- {item.get('label', '')}: {item.get('status_label', '')} | "
                f"{item.get('score_display', '')}"
            )
        lines.extend(["", "Competency Breakdown"])
        for item in competency_breakdown:
            lines.extend(
                [
                    f"- {item.get('display_name') or item.get('competency_name') or item.get('competency_code', '')}",
                    (
                        "  Score: "
                        f"{item.get('score_display', '')} | "
                        f"Status: {item.get('assessment_status', item.get('status', ''))}"
                    ),
                ]
            )
        lines.extend([
            "",
            "Risk Indicators",
        ])

        if risk_indicators:
            for risk_name, risk in risk_indicators.items():
                if risk_name == "note":
                    continue
                if not isinstance(risk, dict):
                    lines.append(f"- {risk_name}: {risk}")
                    continue
                title = risk_name.replace("_", " ").replace("risk", "risk").title()
                detail = cls._join_evidence_sentences(risk.get("evidence") or []) or "No risk factors identified for this dimension."
                lines.extend(
                    [
                        f"- {title}: {risk.get('level', '')} ({risk.get('risk_score_display', risk.get('risk_score', ''))})",
                        f"  Detail: {detail}",
                    ]
                )
        else:
            lines.append("- No material risk indicators were recorded.")

        lines.extend(["", "Evidence Summary"])
        if evidence_summary:
            for item in evidence_summary:
                lines.extend(
                    [
                        f"- {item.get('category', 'Evidence')}: {item.get('finding', '')}",
                        f"  Source: {item.get('source', '')} | Severity: {item.get('severity', '')}",
                    ]
                )
        else:
            lines.append("- No evidence summary available.")

        lines.extend(["", "Improvement Plan"])
        if improvement_plan:
            for item in improvement_plan:
                lines.append(f"- Competency: {item.get('competency', '')}")
                lines.append(f"  Identified Gap: {item.get('gap', '')}")
                if item.get("result"):
                    lines.append(f"  Competency Result: {item['result']}")
                if item.get("risk_score_display"):
                    lines.append(f"  Risk Indicator Score: {item['risk_score_display']}")
                for evidence_line in item.get("evidence") or ([item["finding"]] if item.get("finding") else []):
                    lines.append(f"  Supporting Assessment Evidence: {evidence_line}")
                if item.get("risk_level_display"):
                    lines.append(f"  Risk Level: {item['risk_level_display']}")
                lines.append(f"  Training Priority: {item.get('priority_display') or item.get('priority', '')}")
                lines.append(
                    f"  Recommended Training Area: {item.get('training_area') or item.get('recommended_action', '')}"
                )
                for label, key in (
                    ("Why This Training?", "rationale"), ("Suggested Reassessment", "reassessment"),
                    ("Recommendation Status", "status_display"),
                ):
                    if item.get(key):
                        lines.append(f"  {label}: {item[key]}")
            if report_payload.get("improvement_plan_note"):
                lines.append(f"Note: {report_payload['improvement_plan_note']}")
            if report_payload.get("improvement_care_notice"):
                lines.append(f"Note: {report_payload['improvement_care_notice']}")
        else:
            lines.append("- No improvement actions were recommended.")
        evidence_limits = report_payload.get("improvement_evidence_limits") or []
        if evidence_limits:
            lines.extend(["", "Not a Confirmed Gap – Insufficient Evidence", report_payload.get("improvement_evidence_limits_note", "")])
            for item in evidence_limits:
                lines.extend([
                    f"- {item.get('competency', '')}: {item.get('status_display', '')}",
                    f"  {item.get('explanation', '')}",
                    f"  Next Step: {item.get('next_step', '')}",
                ])

        lines.extend(
            [
                "",
                "Verification",
                f"Identity Verification Status: {identity.get('employer_status', '')}",
                f"Verification URL: {report_payload.get('qr_verification_url', '')}",
                f"Document Hash: {integrity.get('hash_value', '')}",
                "",
                "Legal Disclaimer",
                report_payload.get("legal_disclaimer", ""),
            ]
        )
        return lines

    @classmethod
    def _build_simple_pdf(cls, lines):
        page_width = 595
        page_height = 842
        left_margin = 50
        top_start = 790
        line_height = 16
        body_lines_per_page = 42

        total_pages = max(1, (len(lines) + body_lines_per_page - 1) // body_lines_per_page)
        pages = []
        for index in range(total_pages):
            page_lines = lines[index * body_lines_per_page : (index + 1) * body_lines_per_page]
            page_lines = list(page_lines)
            page_lines.extend(
                [
                    "",
                    f"Page {index + 1} of {total_pages}",
                    "MeritLense Workforce Readiness Assessment Report",
                ]
            )
            pages.append(page_lines)

        objects = []
        page_object_numbers = []
        content_object_numbers = []
        next_object_number = 4
        for _ in pages:
            page_object_numbers.append(next_object_number)
            content_object_numbers.append(next_object_number + 1)
            next_object_number += 2

        font_object_number = 3
        kids = " ".join(f"{obj_num} 0 R" for obj_num in page_object_numbers)
        pages_object = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_object_numbers)} >>".encode("latin-1")
        catalog_object = b"<< /Type /Catalog /Pages 2 0 R >>"
        font_object = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"

        objects.extend([catalog_object, pages_object, font_object])

        for page_object_number, content_object_number, page_lines in zip(
            page_object_numbers,
            content_object_numbers,
            pages,
        ):
            content_stream = cls._build_pdf_content_stream(
                page_lines=page_lines,
                left_margin=left_margin,
                top_start=top_start,
                line_height=line_height,
            )
            page_object = (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_width} {page_height}] "
                f"/Resources << /Font << /F1 {font_object_number} 0 R >> >> "
                f"/Contents {content_object_number} 0 R >>"
            ).encode("latin-1")
            content_object = (
                f"<< /Length {len(content_stream)} >>\nstream\n".encode("latin-1")
                + content_stream
                + b"\nendstream"
            )
            objects.extend([page_object, content_object])

        buffer = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0]
        for index, obj in enumerate(objects, start=1):
            offsets.append(len(buffer))
            buffer.extend(f"{index} 0 obj\n".encode("latin-1"))
            buffer.extend(obj)
            buffer.extend(b"\nendobj\n")

        xref_start = len(buffer)
        buffer.extend(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
        buffer.extend(b"0000000000 65535 f \n")
        for offset in offsets[1:]:
            buffer.extend(f"{offset:010d} 00000 n \n".encode("latin-1"))
        buffer.extend(
            (
                f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
                f"startxref\n{xref_start}\n%%EOF"
            ).encode("latin-1")
        )
        return bytes(buffer)

    @classmethod
    def _build_pdf_content_stream(cls, *, page_lines, left_margin, top_start, line_height):
        escaped_lines = [cls._escape_pdf_text(line) for line in page_lines]
        commands = [
            "BT",
            "/F1 11 Tf",
            f"{left_margin} {top_start} Td",
            f"{line_height} TL",
        ]
        for idx, line in enumerate(escaped_lines):
            if idx == 0:
                commands.append(f"({line}) Tj")
            else:
                commands.append(f"T* ({line}) Tj")
        commands.append("ET")
        return "\n".join(commands).encode("latin-1")

    @classmethod
    def _escape_pdf_text(cls, value):
        text = (value or "").replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        return text.encode("latin-1", "replace").decode("latin-1")

    @staticmethod
    def _decimal(value):
        if value in (None, ""):
            return None
        if isinstance(value, Decimal):
            return float(value)
        return float(Decimal(str(value)))

    @staticmethod
    def _get_readiness_record_id(evaluation):
        try:
            return str(evaluation.readiness_legal_record.public_id)
        except Exception:
            return None

    @staticmethod
    def _get_rule_engine_version(readiness_record):
        if readiness_record is None:
            return ""
        return readiness_record.rule_engine_version

    @staticmethod
    def _get_override_triggered(evaluation, readiness_record):
        if readiness_record is not None:
            return readiness_record.override_triggered
        return bool(evaluation.readiness_override_applied)

    @staticmethod
    def _get_readiness_reason(evaluation, readiness_record):
        if readiness_record is not None:
            return readiness_record.readiness_reason
        return evaluation.readiness_override_reason or ""
