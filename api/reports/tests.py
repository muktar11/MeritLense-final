import copy
import datetime
import hashlib
import re
import shutil
import tempfile
import zipfile
from io import BytesIO
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from api.accounts.models import User
from api.audit.models import AuditLog
from api.candidates.models import Candidate
from api.contracts.models import Agreement
from api.core.constants import (
    AgreementMethod,
    AgreementStatus,
    AgreementType,
    AuditLogAction,
    CandidateResponseType,
    EvaluationType,
    InterviewEvaluationTier,
    QuestionDifficulty,
    QuestionLifecycleStatus,
    Roles,
)
from api.evaluations.models import (
    Evaluation,
    EvaluatorRating,
    ResponseEvaluationResult,
    ScoringRule,
    ScoringRuleSet,
    SessionEvaluationSummary,
)
from api.evaluations.scoring_services import Week6ScoringService
from api.interviews.models import InterviewConfiguration
from api.questions.models import QuestionTemplate
from api.reports.models import EvaluationReport
from api.reports.services import EvaluationReportService
from api.sessions.models import CandidateResponse, InterviewSession, SessionQuestion
from api.translation.models import (
    CandidateResponseInterpretation,
    CandidateResponseTranslation,
    EvaluationInputArtifact,
)
from api.reports.services import EvaluationReportService


class EvaluationReportApiTests(TestCase):
    def _assert_not_held_for_review(self):
        """Rulebook EXC-01: routine scoring and quality flags never hold a
        result for human review, so the report is released to the employer
        as soon as it is generated (see HumanReviewService.flag_after_scoring)."""
        self.evaluation.refresh_from_db()
        self.assertEqual(self.evaluation.review_status, Evaluation.REVIEW_NOT_REQUIRED)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_dir = tempfile.mkdtemp(prefix="report-tests-")
        cls._override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="week7@example.com",
            password="testpass123",
            first_name="Week",
            last_name="Seven",
            role=Roles.B2C,
            is_verified=True,
        )
        self.other_user = User.objects.create_user(
            email="blocked@example.com",
            password="testpass123",
            first_name="Blocked",
            last_name="User",
            role=Roles.B2C,
            is_verified=True,
        )
        self.client.force_authenticate(self.user)
        self.candidate = Candidate.objects.create(
            first_name="Report",
            last_name="Candidate",
            email="report@example.com",
            passport_id="REPORT-001",
            job_role="NA",
            core_skills="safety",
            preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf",
            created_by=self.user,
        )
        self.config = InterviewConfiguration.objects.create(
            role_name="Housekeeper",
            role_code="domestic_worker",
            language="EN",
            evaluation_tier=InterviewEvaluationTier.FULL,
            duration_minutes=45,
            total_questions=1,
            allow_retries=True,
            max_retries=1,
            enable_translation=True,
            rubric_version="v2.0",
            question_set_version="v1.2",
        )
        self.session = InterviewSession.objects.create(
            candidate=self.candidate,
            organization=self.candidate.company,
            config=self.config,
            role_name=self.config.role_name,
            role_code=self.config.role_code,
            ui_language="EN",
            # Independent of the response-level Arabic transcript/translation
            # fixtures below (transcript_language="ar", source_language="AR")
            # - this drives EvaluationReportService's report-language
            # selection (see _report_language), and these existing tests
            # assert English report_payload strings, so it stays "EN" here;
            # ReportArabicLanguageTests below covers the Arabic report path.
            candidate_language="EN",
            tts_language_code="en-US",
            stt_language_code="ar-SA",
            translation_target="EN",
            total_questions=1,
            evaluation_tier=InterviewEvaluationTier.FULL,
            package_code="premium",
            package_name="Premium",
            rubric_version="v2.0",
            question_set_version="v1.2",
            started_at=timezone.now(),
            ended_at=timezone.now(),
            expires_at=InterviewSession.build_expiry(30),
            created_by=self.user,
            status="COMPLETED",
        )
        consent_agreement = Agreement.objects.create(
            user=self.user,
            agreement_type=AgreementType.CANDIDATE_CONSENT,
            version="v1",
            method=AgreementMethod.CHECKBOX,
            status=AgreementStatus.SIGNED,
            accepted_at=timezone.now(),
        )
        self.session.candidate_consent_agreement = consent_agreement
        self.session.save(update_fields=["candidate_consent_agreement"])
        self.template = QuestionTemplate.objects.create(
            role_name="Housekeeper",
            role_code="domestic_worker",
            question_code="HK-SAF-003",
            question_version="1.0",
            question_status=QuestionLifecycleStatus.ACTIVE,
            domain="Safety & Hygiene",
            skill_tag="safety_awareness",
            skill="Safety Awareness",
            sequence_number=1,
            difficulty=QuestionDifficulty.MEDIUM,
            question_text="What do you do when a child slips near a spill?",
            question_type="safety",
            question_format="SCENARIO",
            language="EN",
            scoring_type="0/3/5",
            difficulty_score=2,
            estimated_time_seconds=60,
            expected_answer_type="multi_step",
            evaluation_tier=InterviewEvaluationTier.FULL,
            rubric_version="v2.0",
            question_set_version="v1.2",
            critical_question=False,
            is_active=True,
        )
        self.session_question = SessionQuestion.objects.create(
            session=self.session,
            question_template=self.template,
            question_text=self.template.question_text,
            domain=self.template.domain,
            skill=self.template.skill_tag,
            difficulty=self.template.difficulty,
            question_order=1,
            status="ANSWERED",
            is_mandatory=True,
            asked_at=timezone.now(),
            answered_at=timezone.now(),
        )
        self.response = CandidateResponse.objects.create(
            session=self.session,
            question=self.session_question,
            response_type=CandidateResponseType.TEXT,
            transcript="I would move the child away, dry the floor, and warn others.",
            original_transcript="سأبعد الطفل وأنشف الأرض وأنبه الآخرين",
            transcript_language="ar",
            translated_transcript="I would move the child away, dry the floor, and warn others.",
            translation_status="COMPLETED",
            text_response="I would move the child away, dry the floor, and warn others.",
            interpretation_status="COMPLETED",
            processing_status="RULE_INPUT_PREPARED",
            stt_status="COMPLETED",
            stt_confidence="0.9100",
        )
        CandidateResponseTranslation.objects.create(
            response=self.response,
            session=self.session,
            question=self.session_question,
            source_language="AR",
            target_language="EN",
            original_transcript=self.response.original_transcript,
            translated_transcript=self.response.translated_transcript,
            provider="fake-translate",
            provider_model="v1",
            status="COMPLETED",
        )
        CandidateResponseInterpretation.objects.create(
            response=self.response,
            session=self.session,
            question=self.session_question,
            provider="fake-interpret",
            model="v1",
            status="COMPLETED",
            # Reliable interpretation: under the current rules (EXC-01, no
            # routine review holds) a low-confidence answer is not held for
            # review but left unscored, which would make the whole result
            # Incomplete and skip the readiness record these tests cover.
            confidence_score="0.920",
            structured_output={
                "transcript_issues": ["background noise detected"],
            },
        )
        EvaluationInputArtifact.objects.create(
            response=self.response,
            session=self.session,
            question=self.session_question,
            competency_code="safety_awareness",
            expected_indicators=["move child away", "dry floor", "warn others"],
            observed_indicators=["move child away", "dry floor"],
            missing_indicators=["warn others"],
            risk_flags=[],
            source_interpretation_status="COMPLETED",
            requires_human_review=False,
            metadata={"source": "week5"},
        )
        self.evaluation = Evaluation.objects.create(
            session=self.session,
            candidate=self.candidate,
            evaluation_type=EvaluationType.INTERVIEW,
            scheduled_date=timezone.now() + timezone.timedelta(days=1),
            duration_minutes=45,
            created_by=self.user,
            status="COMPLETED",
            completed_at=timezone.now(),
        )
        self.rule_set = ScoringRuleSet.objects.create(
            name="Week 7 Default",
            version="week6-v1",
            role_code="domestic_worker",
            role_name="Housekeeper",
            evaluation_tier=InterviewEvaluationTier.FULL,
            is_active=True,
            created_by=self.user,
        )
        ScoringRule.objects.create(
            rule_set=self.rule_set,
            competency_code="safety_awareness",
            competency_name="Safety Awareness",
            question_template=self.template,
            question_code="HK-SAF-003",
            expected_indicators=["move child away", "dry floor", "warn others"],
            required_indicators=["move child away"],
            weighted_indicators={
                "move child away": "4",
                "dry floor": "3",
                "warn others": "3",
            },
            max_score="10.00",
            pass_threshold="8.00",
            scoring_method=ScoringRule.SCORING_METHOD_WEIGHTED_MATCH,
            is_active=True,
        )
        Week6ScoringService.run_for_evaluation(
            evaluation=self.evaluation,
            actor=self.user,
            rule_set=self.rule_set,
        )

    def test_generate_report_persists_payload_and_exposes_endpoints(self):
        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["report_status"], EvaluationReport.STATUS_ACTIVE)
        self.assertEqual(response.data["report_version"], "1.3")
        self.assertEqual(response.data["scoring_rule_version"], "week6-v1")
        self.assertEqual(response.data["rule_engine_version"], "v1.0")
        self.assertFalse(response.data["override_triggered"])
        # Only Safety has evidence (1 of the 5 competencies), below the
        # minimum coverage, so the result is Insufficient Evidence (OUT-05).
        self.assertEqual(response.data["readiness_indicator"], "أدلة غير كافية")
        self.assertEqual(response.data["report_payload"]["assessment_context"]["assessment_status"], "COMPLETED")
        self.assertEqual(response.data["report_payload"]["assessment_context"]["assessment_quality"], "Good")
        self.assertEqual(
            response.data["report_payload"]["assessment_context"]["candidate_name"],
            self.candidate.get_full_name(),
        )
        self.assertEqual(
            response.data["report_payload"]["assessment_context"]["candidate_email"],
            self.candidate.email,
        )
        self.assertEqual(
            response.data["report_payload"]["assessment_context"]["candidate_passport_id"],
            self.candidate.passport_id,
        )
        self.assertEqual(response.data["report_payload"]["executive_summary"]["readiness_indicator"]["code"], "INCOMPLETE")
        self.assertEqual(
            list(response.data["report_payload"]["executive_summary"].keys())[:2],
            ["readiness_indicator", "overall_score"],
        )
        # Only one of the five canonical competencies (Safety) has any
        # evidence in this fixture - exactly the scenario a plain response-
        # scoring completeness check misses (all submitted responses WERE
        # scored, so completeness reads 100%), so the overall score must
        # stay withheld until enough competencies are actually covered.
        self.assertEqual(
            response.data["report_payload"]["executive_summary"]["overall_score_display"],
            "Not fully available",
        )
        self.assertFalse(response.data["report_payload"]["executive_summary"]["overall_score_available"])
        self.assertEqual(response.data["report_payload"]["assessment_context"]["competencies_assessed_count"], 1)
        self.assertEqual(response.data["report_payload"]["assessment_context"]["competencies_required_count"], 5)
        self.assertEqual(
            response.data["report_payload"]["executive_summary"]["assessment_scope"],
            "Pre-employment Workforce Readiness Only",
        )
        self.assertEqual(
            response.data["report_payload"]["executive_summary"]["top_strengths"][0],
            "No significant strengths identified in this assessment.",
        )
        self.assertIn(
            "Complete interview",
            response.data["report_payload"]["executive_summary"]["reliability_factors"],
        )
        self.assertIn(
            "Some answers could not be interpreted with full confidence (Question 1)",
            response.data["report_payload"]["executive_summary"]["reliability_factors"],
        )
        self.assertEqual(response.data["report_payload"]["rule_engine_version"], "v1.0")
        self.assertEqual(
            response.data["report_payload"]["legal_record_id"],
            str(self.evaluation.readiness_legal_record.public_id),
        )
        self.assertEqual(
            response.data["report_payload"]["legal_disclaimer"],
            "This report provides decision support only and does not constitute an employment decision. Final hiring decisions remain with the employer.",
        )
        self.assertEqual(
            response.data["report_payload"]["evaluation_flow_reference"],
            "Interview Session -> Responses -> AI Processing -> Deterministic Scoring -> Rule Engine -> Evaluation Report",
        )
        self.assertTrue(
            response.data["report_payload"]["qr_verification_url"].startswith(
                "https://www.meritlense.com/en/verify-report?id="
            )
        )
        self.assertEqual(
            response.data["report_payload"]["candidate_snapshot"]["full_name"],
            self.candidate.get_full_name(),
        )
        self.assertEqual(response.data["report_payload"]["assessment_context"]["assessment_coverage"][0]["label"], "Safety Awareness")
        self.assertTrue(response.data["report_payload"]["assessment_context"]["assessment_coverage"][0]["covered"])
        self.assertFalse(response.data["report_payload"]["assessment_context"]["assessment_coverage"][-1]["covered"])
        self.assertIn("transcript_report", response.data["report_payload"])
        self.assertEqual(
            response.data["report_payload"]["transcript_report"]["evaluation_bands"][0]["code"],
            "COGNITIVE",
        )
        self.assertTrue(response.data["report_payload"]["transcript_report"]["role_fit"])
        self.assertEqual(
            response.data["report_payload"]["identity_verification"]["verification_status"],
            "NOT_STARTED",
        )
        self.assertEqual(
            response.data["report_payload"]["identity_verification"]["employer_status"],
            "Not Completed",
        )
        self.assertEqual(response.data["report_payload"]["verification_status"], "Authentic")
        self.assertTrue(response.data["report_payload"]["document_integrity"]["hash_value"])
        self.assertEqual(response.data["response_evidence_summary"][0]["traceability"]["translation_reference"]["status"], "COMPLETED")

        report = EvaluationReport.objects.get(evaluation=self.evaluation, report_status=EvaluationReport.STATUS_ACTIVE)
        self.assertEqual(report.report_payload["report_name"], "MeritLense Workforce Readiness Assessment Report")
        self.assertEqual(report.report_version, "1.3")
        self.assertEqual(report.rule_engine_version, "v1.0")
        self.assertEqual(report.readiness_indicator, "أدلة غير كافية")
        self.assertFalse(report.override_triggered)
        self.assertEqual(report.readiness_legal_record, self.evaluation.readiness_legal_record)
        self.assertTrue(report.employer_pdf.name.endswith(".pdf"))
        self.assertTrue(report.pdf_hash)

        # EXC-01: no routine review hold - the employer sees the report at once.
        self._assert_not_held_for_review()

        latest_report = self.client.get(f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/report")
        self.assertEqual(latest_report.status_code, 200)
        self.assertEqual(latest_report.data["id"], str(report.public_id))
        self.assertTrue(latest_report.data["employer_pdf_url"].endswith(".pdf"))

        report_detail = self.client.get(f"/api/v1/evaluations/reports/{report.public_id}")
        self.assertEqual(report_detail.status_code, 200)

        export_payload = self.client.get(f"/api/v1/evaluations/reports/{report.public_id}/export-payload")
        self.assertEqual(export_payload.status_code, 200)
        self.assertIn("competency_breakdown", export_payload.data)
        self.assertIn("evaluation_flow_reference", export_payload.data)
        self.assertIn("document_integrity", export_payload.data)

        employer_payload = self.client.get(f"/api/v1/evaluations/reports/{report.public_id}/export-employer-payload")
        self.assertEqual(employer_payload.status_code, 200)
        self.assertNotIn("candidate_id", employer_payload.data)
        self.assertNotIn("critical_failures", employer_payload.data)
        self.assertNotIn("api_schema_version", employer_payload.data)
        self.assertNotIn("legal_record_id", employer_payload.data)
        self.assertNotIn("assessment_framework_version", employer_payload.data)
        self.assertNotIn("role_profile_version", employer_payload.data)
        self.assertNotIn("rule_engine_version", employer_payload.data)
        self.assertNotIn("candidate_email", employer_payload.data["assessment_context"])
        self.assertNotIn("candidate_passport_id", employer_payload.data["assessment_context"])
        self.assertNotIn("assessment_session_id", employer_payload.data["assessment_context"])
        self.assertNotIn("role_profile_version", employer_payload.data["assessment_context"])
        self.assertNotIn("email", employer_payload.data["candidate_snapshot"])
        self.assertNotIn("passport_id", employer_payload.data["candidate_snapshot"])
        self.assertNotIn("internal_reason", employer_payload.data["executive_summary"]["readiness_reason"])
        self.assertNotIn("top_source", employer_payload.data["executive_summary"])
        self.assertNotIn("face_match_score", employer_payload.data["identity_verification"])
        self.assertNotIn("liveness_passed", employer_payload.data["identity_verification"])
        self.assertEqual(employer_payload.data["identity_verification"]["employer_status"], "Not Completed")

        export_pdf = self.client.get(f"/api/v1/evaluations/reports/{report.public_id}/export-pdf")
        self.assertEqual(export_pdf.status_code, 200)
        self.assertEqual(export_pdf["Content-Type"], "application/pdf")

        verify_response = self.client.get(f"/api/v1/evaluations/reports/verify/{report.report_number}")
        self.assertEqual(verify_response.status_code, 200)
        self.assertEqual(verify_response.json()["verification_status"], "Authentic")
        self.assertEqual(verify_response.json()["public_report_status"], "Active")
        self.assertEqual(verify_response.json()["sha256_hash"], report.pdf_hash)
        self.assertNotIn("rule_engine_version", verify_response.json())

        interview_report = self.client.get(f"/api/v1/interviews/{self.session.public_id}/report/")
        self.assertEqual(interview_report.status_code, 200)
        self.assertEqual(interview_report.data["id"], str(report.public_id))

        self.assertTrue(AuditLog.objects.filter(action=AuditLogAction.REPORT_GENERATION_STARTED).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                action=AuditLogAction.REPORT_EXPORT_PAYLOAD_REQUESTED,
                resource_id=report.id,
            ).exists()
        )

    def test_candidate_score_summary_endpoint_returns_report_metadata(self):
        self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        self._assert_not_held_for_review()
        report = EvaluationReport.objects.get(evaluation=self.evaluation, report_status=EvaluationReport.STATUS_ACTIVE)

        response = self.client.get("/api/v1/evaluations/candidate-scores")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        summary = response.data[0]
        self.assertEqual(summary["candidate_id"], str(self.candidate.public_id))
        self.assertEqual(summary["evaluation_id"], str(self.evaluation.public_id))
        self.assertEqual(summary["status"], "EVALUATED")
        self.assertEqual(summary["certificate"], None)
        self.assertEqual(summary["report"]["report_id"], str(report.public_id))
        self.assertEqual(summary["report"]["report_number"], report.report_number)
        self.assertEqual(summary["report"]["report_status"], EvaluationReport.STATUS_ACTIVE)
        self.assertTrue(summary["report"]["pdf_url"].endswith(".pdf"))
        self.assertEqual(summary["competencies"][0]["code"], "safety_awareness")

    def test_export_pdf_rebuilds_when_stored_file_is_missing(self):
        self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        self._assert_not_held_for_review()
        report = EvaluationReport.objects.get(evaluation=self.evaluation, report_status=EvaluationReport.STATUS_ACTIVE)
        self.assertTrue(report.employer_pdf.storage.exists(report.employer_pdf.name))

        report.employer_pdf.storage.delete(report.employer_pdf.name)
        self.assertFalse(report.employer_pdf.storage.exists(report.employer_pdf.name))

        response = self.client.get(f"/api/v1/evaluations/reports/{report.public_id}/export-pdf")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn(f'{report.report_number}.pdf', response["Content-Disposition"])
        self.assertTrue(b"".join(response.streaming_content).startswith(b"%PDF"))

    def test_documents_bundle_zip_contains_transcript_qa_and_score_files(self):
        self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        self._assert_not_held_for_review()
        report = EvaluationReport.objects.get(evaluation=self.evaluation, report_status=EvaluationReport.STATUS_ACTIVE)

        response = self.client.get(f"/api/v1/evaluations/reports/{report.public_id}/documents-bundle")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertIn(f"{report.report_number}-documents.zip", response["Content-Disposition"])

        zip_bytes = b"".join(response.streaming_content)
        archive = zipfile.ZipFile(BytesIO(zip_bytes))
        names = archive.namelist()
        # No certificate has been issued for this evaluation (Week6Scoring
        # alone doesn't issue one - see certificate_services.py) - the zip
        # must still succeed with the two documents that don't depend on
        # a certificate existing.
        self.assertEqual(
            set(names),
            {
                f"{report.report_number}-transcript.pdf",
                f"{report.report_number}-questions-answers-and-score.pdf",
            },
        )
        for name in names:
            self.assertTrue(archive.read(name).startswith(b"%PDF"), f"{name} is not a valid PDF")

        qa_and_score_pdf_bytes = archive.read(f"{report.report_number}-questions-answers-and-score.pdf")
        self.assertGreater(len(qa_and_score_pdf_bytes), 0)

    def test_ai_analysis_pdf_can_be_downloaded_individually(self):
        self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        self._assert_not_held_for_review()
        report = EvaluationReport.objects.get(evaluation=self.evaluation, report_status=EvaluationReport.STATUS_ACTIVE)

        response = self.client.get(
            f"/api/v1/evaluations/reports/{report.public_id}/ai-analysis-pdf"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn(f"{report.report_number}-ai-analysis.pdf", response["Content-Disposition"])
        self.assertTrue(b"".join(response.streaming_content).startswith(b"%PDF"))

    def test_interview_transcript_downloads_as_a_pdf_in_english_and_arabic(self):
        Evaluation.objects.filter(pk=self.evaluation.pk).update(status="COMPLETED")
        for lang in ("en", "ar"):
            with mock.patch(
                "api.reports.services.EvaluationReportService._render_html_to_pdf",
                wraps=EvaluationReportService._render_html_to_pdf,
            ) as render:
                response = self.client.get(
                    f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/transcript-pdf", {"lang": lang}
                )
            self.assertEqual(response.status_code, 200, getattr(response, "data", None))
            self.assertEqual(response["Content-Type"], "application/pdf")
            self.assertIn("-interview-transcript.pdf", response["Content-Disposition"])
            self.assertTrue(response.content.startswith(b"%PDF"))
            html = render.call_args.args[0]
            self.assertIn('dir="rtl"' if lang == "ar" else 'dir="ltr"', html)
            self.assertIn("نص المقابلة" if lang == "ar" else "Interview Transcript", html)
            self.assertIn(self.evaluation.session.questions.order_by("question_order").first().question_text, html)

    def test_interview_transcript_pdf_waits_for_completion(self):
        Evaluation.objects.filter(pk=self.evaluation.pk).update(status="IN_PROGRESS")
        response = self.client.get(f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/transcript-pdf")
        self.assertEqual(response.status_code, 409)

    def test_qa_and_score_rows_join_by_question_id_not_order(self):
        """_build_qa_and_score_rows must pair each answer with its own
        score by the question's stable public_id, never by question_order/
        array position - added as a second, differently-scored question so
        a positional mix-up (Q1's answer with Q2's score, or vice versa)
        would be caught rather than passing by coincidence with only one
        question in the fixture."""
        second_template = QuestionTemplate.objects.create(
            role_name="Housekeeper",
            role_code="domestic_worker",
            question_code="HK-SAF-004",
            question_version="1.0",
            question_status=QuestionLifecycleStatus.ACTIVE,
            domain="Safety & Hygiene",
            skill_tag="safety_awareness",
            skill="Safety Awareness",
            sequence_number=2,
            difficulty=QuestionDifficulty.MEDIUM,
            question_text="What do you do before letting a child near the stove?",
            question_type="safety",
            question_format="SCENARIO",
            language="EN",
            scoring_type="0/3/5",
            difficulty_score=2,
            estimated_time_seconds=60,
            expected_answer_type="multi_step",
            evaluation_tier=InterviewEvaluationTier.FULL,
            rubric_version="v2.0",
            question_set_version="v1.2",
            critical_question=False,
            is_active=True,
        )
        second_question = SessionQuestion.objects.create(
            session=self.session,
            question_template=second_template,
            question_text=second_template.question_text,
            domain=second_template.domain,
            skill=second_template.skill_tag,
            difficulty=second_template.difficulty,
            question_order=2,
            status="ANSWERED",
            is_mandatory=True,
            asked_at=timezone.now(),
            answered_at=timezone.now(),
        )
        second_response = CandidateResponse.objects.create(
            session=self.session,
            question=second_question,
            response_type=CandidateResponseType.TEXT,
            transcript="I turn off the stove and keep them at a safe distance.",
            text_response="I turn off the stove and keep them at a safe distance.",
            interpretation_status="COMPLETED",
            processing_status="RULE_INPUT_PREPARED",
        )
        EvaluationInputArtifact.objects.create(
            response=second_response,
            session=self.session,
            question=second_question,
            competency_code="safety_awareness",
            expected_indicators=["turn off stove", "keep distance"],
            observed_indicators=["turn off stove", "keep distance"],
            missing_indicators=[],
            risk_flags=[],
            source_interpretation_status="COMPLETED",
            requires_human_review=False,
            metadata={"source": "week5"},
        )
        ScoringRule.objects.create(
            rule_set=self.rule_set,
            competency_code="safety_awareness",
            competency_name="Safety Awareness",
            question_template=second_template,
            question_code="HK-SAF-004",
            expected_indicators=["turn off stove", "keep distance"],
            required_indicators=["turn off stove"],
            weighted_indicators={"turn off stove": "5", "keep distance": "5"},
            max_score="10.00",
            pass_threshold="6.00",
            scoring_method=ScoringRule.SCORING_METHOD_WEIGHTED_MATCH,
            is_active=True,
        )
        Week6ScoringService.run_for_evaluation(evaluation=self.evaluation, actor=self.user, rule_set=self.rule_set)

        self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report", {}, format="json",
        )
        report = EvaluationReport.objects.get(evaluation=self.evaluation, report_status=EvaluationReport.STATUS_ACTIVE)

        rows = EvaluationReportService._build_qa_and_score_rows(report)
        by_question_id = {row["question_id"]: row for row in rows}

        first_row = by_question_id[str(self.session_question.public_id)]
        second_row = by_question_id[str(second_question.public_id)]

        self.assertIn("dry the floor", first_row["answer_text"])
        self.assertEqual(float(first_row["score"]), 7.0)

        self.assertIn("stove", second_row["answer_text"])
        self.assertEqual(float(second_row["score"]), 10.0)

    def test_transcript_issue_text_is_normalized_for_employer_outputs(self):
        interpretation = CandidateResponseInterpretation.objects.get(response=self.response)
        interpretation.structured_output = {
            "transcript_issues": "T,h,e, ,r,e,s,p,o,n,s,e, ,n,e,e,d,s, ,r,e,v,i,e,w,.",
        }
        interpretation.save(update_fields=["structured_output"])

        self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        report = EvaluationReport.objects.get(evaluation=self.evaluation, report_status=EvaluationReport.STATUS_ACTIVE)

        transcript_flags = [
            flag["message"]
            for flag in report.human_review_flags
            if flag["flag_type"] == "transcript_issue"
        ]
        self.assertEqual(transcript_flags[0], "The response needs review.")
        # Management decision A1 (9 Dec 2026): the note is listed under the
        # competency of the answer it came from, never as an integrity finding.
        risks = report.report_payload["risk_indicators"]
        self.assertNotIn("The response needs review.", risks["integrity_risk"]["evidence"])
        self.assertTrue(any(
            "The response needs review." in (risks[key].get("evidence") or [])
            for key in ("safety_risk", "hygiene_risk", "communication_risk", "practical_tasks_risk")
        ))
        self.assertFalse(report.report_payload["assessment_context"]["human_review_required"])
        self.assertFalse(report.requires_human_review)
        # HR-02 (15 Dec 2026): nobody reviewed this result, and the report says so.
        self.assertEqual(
            report.report_payload["assessment_context"]["human_review_record"],
            {"code": "NOT_REVIEWED", "label": "Result Processing",
             "display": "Fully automatic AI-Led Assessment result.", "reviewer_name": "", "reviewed_on": ""},
        )
        # 17 Dec 2026: the AI-Led context row carries no Human Review wording.
        self.assertEqual(
            report.report_payload["assessment_context"]["result_processing"],
            {"label": "Result Processing", "display": "Fully automatic AI-Led Assessment result.",
             "technical_issue": False},
        )

    def test_incomplete_assessment_hides_overall_score_from_employer_view(self):
        summary = SessionEvaluationSummary.objects.get(evaluation=self.evaluation, rule_set=self.rule_set)
        summary.evaluated_response_count = 0
        summary.total_response_count = 1
        summary.save(update_fields=["evaluated_response_count", "total_response_count"])

        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["report_payload"]["executive_summary"]["overall_score_display"],
            "Not fully available",
        )
        self.assertFalse(response.data["report_payload"]["executive_summary"]["overall_score_available"])

    def test_evidence_summary_uses_employer_friendly_grammar(self):
        result = ResponseEvaluationResult.objects.get(evaluation=self.evaluation, rule_set=self.rule_set)
        result.matched_indicators = ["dry floor"]
        result.observed_indicators = ["dry floor"]
        result.missing_indicators = ["identify hazard"]
        result.save(update_fields=["matched_indicators", "observed_indicators", "missing_indicators"])

        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        findings = [item["finding"] for item in response.data["report_payload"]["evidence_summary"]]
        self.assertTrue(any("Additional evidence is needed to identify hazards." in finding for finding in findings))
        self.assertFalse(any("for identify hazard" in finding for finding in findings))

    def test_employer_text_and_strengths_do_not_contradict_reported_risks(self):
        self.assertEqual(
            EvaluationReportService._friendly_competency_name("unmapped", "Unmapped"),
            "Overall Workforce Readiness",
        )
        self.assertEqual(
            EvaluationReportService._normalize_text("Response interpretation requires manual review.,"),
            "Response interpretation requires manual review.",
        )
        self.assertEqual(
            EvaluationReportService._normalize_text("Additional evidence is needed for identify hazard."),
            "Additional evidence is needed to identify hazards.",
        )

        strengths, risks = EvaluationReportService._derive_top_strengths_and_risks(
            competency_breakdown=[
                {
                    "display_name": "Patient Safety Awareness",
                    "percentage": 35,
                    "pass_threshold": 70,
                    "max_score": 10,
                    "completed_response_count": 1,
                    "assessment_status": "BELOW_THRESHOLD",
                }
            ],
            critical_failures=[],
        )

        self.assertEqual(strengths, ["No significant strengths identified in this assessment."])
        self.assertEqual(risks, ["Readiness gap identified in patient safety awareness"])

    def test_critical_competency_status_always_includes_all_five_dimensions(self):
        """Regression test: Practical Tasks was structurally excluded from
        this hardcoded category list, so it could never appear in the
        Competency Overview even when described elsewhere in the report."""
        status = EvaluationReportService._build_critical_competency_status(
            competency_breakdown=[],
            risk_indicators={},
        )
        labels = [item["label"] for item in status]
        self.assertEqual(
            labels,
            ["Safety Awareness", "Hygiene & Standards", "Communication Ability", "Practical Task Execution", "Behavioral Indicators"],
        )

    def test_assessment_coverage_reflects_real_per_dimension_status(self):
        # Regression test: the Assessment Coverage panel used to be a fixed
        # 5-item list, always rendered with a green checkmark, regardless of
        # whether a dimension actually had any evidence - contradicting the
        # same dimension's "Not Assessed" status shown elsewhere.
        status = [
            {"label": "Safety", "tone": "good"},
            {"label": "Hygiene", "tone": "good"},
            {"label": "Communication", "tone": "good"},
            {"label": "Practical Tasks", "tone": "good"},
            {"label": "Behavioral Indicators", "tone": "neutral"},
        ]
        coverage = EvaluationReportService._derive_assessment_coverage(status)
        self.assertEqual(
            coverage,
            [
                {"label": "Safety", "covered": True, "not_applicable": False, "outside_scope": False},
                {"label": "Hygiene", "covered": True, "not_applicable": False, "outside_scope": False},
                {"label": "Communication", "covered": True, "not_applicable": False, "outside_scope": False},
                {"label": "Practical Tasks", "covered": True, "not_applicable": False, "outside_scope": False},
                {"label": "Behavioral Indicators", "covered": False, "not_applicable": False, "outside_scope": False},
            ],
        )

    def test_competency_status_follows_confirmed_gaps_not_the_risk_band(self):
        """Management decision A1 (9 Dec 2026): one status per competency.
        66.67% Practical Task is a Medium risk band; it reads Meets Standard
        unless the improvement plan holds a gap card for it, and then Gap
        Confirmed with that card's priority - never "Review Needed" next to
        "PASSED". A non-Low risk level always states its reason."""
        breakdown = [{"competency_code": "task_execution", "competency_name": "Practical Task Execution",
                      "display_name": "Practical Task Execution", "assessment_status": "ASSESSED", "status": "PASSED",
                      "score_display": "10.00/15.00", "percentage": 66.67, "score": 10, "max_score": 15}]
        risk = EvaluationReportService._risk_block(
            competency_item=breakdown[0], competency_percentage=66.67, has_critical_failure=False, fallback_evidence=[],
        )
        self.assertEqual(risk["level"], "Medium")
        self.assertEqual(risk["evidence"], [
            "Practical Task Execution scored 66.67%; scores from 40% to 70% carry a Medium risk level."])

        def practical(plan):
            status = EvaluationReportService._build_critical_competency_status(
                competency_breakdown=breakdown, risk_indicators={"practical_tasks_risk": risk}, improvement_plan=plan,
            )
            return {item["label"]: item for item in status}["Practical Task Execution"]

        no_gap = practical([])
        self.assertEqual((no_gap["status_label"], no_gap["tone"], no_gap["risk_level"]), ("Meets Standard", "good", "Medium"))
        gap = practical([{"dimension": "PRACTICAL_TASKS", "priority_display": "High"}])
        self.assertEqual((gap["status_label"], gap["tone"]), ("Gap Confirmed · High", "danger"))
        self.assertTrue(gap["gap_confirmed"])

    def test_gap_without_approved_training_still_gets_a_card(self):
        """Every confirmed gap gets a card; none is dropped for lack of
        approved training, and no training wording is invented."""
        from api.reports import training_recommendations as training

        with patch.object(training, "training_area", return_value=""):
            item = training.build_plan_item(
                dimension=training.PRACTICAL_TASKS, competency="Practical Task Execution", priority="High",
                critical=False, result="10.00/15.00", risk_score_display="33/100", risk_level="Medium",
                evidence=["Question 1: scored 0."], gap_detail="no expected action was given", role_code="driver",
            )
        self.assertEqual(item["status"], "NO_APPROVED_TRAINING")
        self.assertEqual(item["training_area"], "No approved training on file for this competency; a reviewer will assign it.")
        self.assertEqual(item["status_display"], "Training to be assigned")

    def test_screening_non_critical_competency_is_not_assessed_not_na(self):
        """Management decision A1 (9 Dec 2026). A Driver Screening covers
        Safety and Practical Task (Critical) only. Communication and
        Behavioral (Non-Critical in the role profile) are Not Assessed -
        outside this screening, not a gap, not zero - and only Hygiene (N/A
        in the profile) is Not Applicable. Neither counts as missing."""
        screening_config = {"SAFETY": "CRITICAL", "PRACTICAL_TASKS": "CRITICAL"}
        driver_marking = {"SAFETY": "CRITICAL", "PRACTICAL_TASKS": "CRITICAL", "COMMUNICATION": "NON_CRITICAL",
                          "BEHAVIORAL": "NON_CRITICAL", "HYGIENE": "NOT_APPLICABLE"}
        session = SimpleNamespace(question_set_version="GOV2.0-RC1", evaluation_tier="SCREENING")
        breakdown = [
            {"competency_code": "safety_awareness", "competency_name": "Safety Awareness", "assessment_status": "ASSESSED",
             "status": "PASSED", "score_display": "15.00/15.00", "percentage": 100, "score": 15, "max_score": 15},
            {"competency_code": "task_execution", "competency_name": "Practical Task Execution", "assessment_status": "ASSESSED",
             "status": "PASSED", "score_display": "10.00/15.00", "percentage": 66.67, "score": 10, "max_score": 15},
        ]
        with patch("api.evaluations.certificate_services.role_competency_config", return_value=screening_config), \
                patch("api.evaluations.certificate_services.role_dimension_criticality", return_value=driver_marking):
            for language, not_assessed, not_applicable in (("en", "Not Assessed", "N/A"), ("ar", "غير مقيَّم", "غير منطبق")):
                status = EvaluationReportService._build_critical_competency_status(
                    competency_breakdown=breakdown, risk_indicators={}, role_code="driver", session=session,
                    language=language,
                )
                by_dim = dict(zip(["SAFETY", "HYGIENE", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL"], status))
                for dim in ("COMMUNICATION", "BEHAVIORAL"):
                    self.assertEqual(by_dim[dim]["status_label"], not_assessed)
                    self.assertFalse(by_dim[dim]["not_applicable"])
                    self.assertTrue(by_dim[dim]["outside_scope"])
                    self.assertEqual(by_dim[dim]["score_display"], not_assessed)
                self.assertTrue(by_dim["HYGIENE"]["not_applicable"])
                self.assertEqual(by_dim["HYGIENE"]["status_label"], not_applicable)

                coverage = EvaluationReportService._build_required_competency_coverage(
                    role_code="driver", critical_competency_status=status, session=session, language=language,
                )
                self.assertEqual((coverage["assessed"], coverage["required"]), (2, 2))
                self.assertTrue(coverage["is_complete"])
                panel = EvaluationReportService._derive_assessment_coverage(status)
                self.assertEqual([p["outside_scope"] for p in panel], [False, False, True, False, True])

    def test_driver_hygiene_shows_not_applicable_not_not_assessed(self):
        """Driver is migrated onto ROLE_COMPETENCY_CONFIG, which excludes
        Hygiene & Standards entirely - it must read as Not Applicable, a
        deliberate exclusion, not Not Assessed, which implies a gap that
        should have been covered."""
        status = EvaluationReportService._build_critical_competency_status(
            competency_breakdown=[], risk_indicators={}, role_code="driver",
        )
        by_label = {item["label"]: item for item in status}
        self.assertTrue(by_label["Hygiene & Standards"]["not_applicable"])
        self.assertEqual(by_label["Hygiene & Standards"]["status_label"], "N/A")
        self.assertFalse(by_label["Safety Awareness"]["not_applicable"])

    def test_required_competency_coverage_excludes_na_from_denominator(self):
        """3 of Driver-v1.2's 4 Required competencies assessed (Communication
        Ability missing) must report as "3 of 4", never "3 of 5" - Hygiene &
        Standards (Not Applicable) must not count toward either the
        numerator or the denominator."""
        status = [
            {"label": "Safety Awareness", "tone": "good", "not_applicable": False, "score": 60, "max_score": 60},
            {"label": "Hygiene & Standards", "tone": "neutral", "not_applicable": True, "score": 0, "max_score": 0},
            {"label": "Communication Ability", "tone": "neutral", "not_applicable": False, "score": 0, "max_score": 0},
            {"label": "Practical Task Execution", "tone": "good", "not_applicable": False, "score": 40, "max_score": 40},
            {"label": "Behavioral Indicators", "tone": "good", "not_applicable": False, "score": 60, "max_score": 60},
        ]
        coverage = EvaluationReportService._build_required_competency_coverage(
            role_code="driver", critical_competency_status=status,
        )
        self.assertEqual(coverage["assessed"], 3)
        self.assertEqual(coverage["required"], 4)
        self.assertEqual(coverage["percentage"], 75.0)
        self.assertFalse(coverage["is_complete"])
        self.assertEqual(coverage["label"], "3 of 4 (75.0%)")
        self.assertEqual(coverage["not_applicable_labels"], ["Hygiene & Standards"])
        # Score on Assessed Competencies excludes both the N/A dimension and
        # the unassessed Communication Ability from its own denominator.
        self.assertEqual(coverage["score_on_assessed_competencies"], 100.0)

    def test_required_competency_coverage_is_none_for_unmigrated_roles(self):
        status = EvaluationReportService._build_critical_competency_status(
            competency_breakdown=[], risk_indicators={}, role_code="domestic_worker",
        )
        coverage = EvaluationReportService._build_required_competency_coverage(
            role_code="domestic_worker", critical_competency_status=status,
        )
        self.assertIsNone(coverage)

    def test_competency_coverage_counts_only_dimensions_with_evidence(self):
        status = [
            {"label": "Safety", "tone": "good"},
            {"label": "Hygiene", "tone": "neutral"},
            {"label": "Communication", "tone": "good"},
            {"label": "Practical Tasks", "tone": "warn"},
            {"label": "Integrity", "tone": "neutral"},
        ]
        self.assertEqual(EvaluationReportService._derive_competency_coverage(status), 3)

    def test_empty_competency_scores_are_reported_as_not_assessed(self):
        risks = EvaluationReportService._build_risk_indicators(
            competency_breakdown=[],
            response_evidence_summary=[],
            human_review_flags=[],
            critical_failures=[],
        )
        status = EvaluationReportService._build_critical_competency_status(
            competency_breakdown=[],
            risk_indicators=risks,
        )

        self.assertEqual(risks["hygiene_risk"]["risk_score_display"], "Not Assessed")
        self.assertEqual(risks["communication_risk"]["level"], "Not Assessed")
        self.assertEqual(status[1]["score_display"], "Not Assessed")
        self.assertEqual(status[2]["status_label"], "Not Assessed")

    def test_multi_sentence_evidence_does_not_produce_run_on_punctuation(self):
        risk_indicators = {
            "integrity_risk": {
                "level": "Medium",
                "risk_score": 40,
                "evidence": [
                    "Response interpretation requires manual review.",
                    "The response is unclear and does not relate to patient confidentiality or response protocol.",
                    "Insufficient detail to provide a comprehensive answer.",
                ],
            },
            "note": "unused",
        }
        status = EvaluationReportService._build_critical_competency_status(
            competency_breakdown=[],
            risk_indicators=risk_indicators,
        )
        integrity_summary = next(item for item in status if item["label"] == "Behavioral Indicators")["summary"]

        self.assertNotIn(".,", integrity_summary)
        self.assertEqual(
            integrity_summary,
            "Response interpretation requires manual review. The response is unclear and does not relate to "
            "patient confidentiality or response protocol. Insufficient detail to provide a comprehensive answer.",
        )

    def test_assessment_quality_requires_real_evidence_for_excellent(self):
        # Regression test: "Excellent" quality was reachable with zero real
        # evidence, because avg_stt silently defaulted to a passing 0.9 when
        # there were no STT-confidence scores to average - completeness and
        # duration alone were enough, with no check that any evidence exists.
        from types import SimpleNamespace
        self.session.started_at = timezone.now() - timezone.timedelta(minutes=45)
        self.session.ended_at = timezone.now()
        self.session.save(update_fields=["started_at", "ended_at"])
        summary = SimpleNamespace(total_response_count=1, evaluated_response_count=1)

        empty_evidence_quality = EvaluationReportService._derive_assessment_quality(
            session=self.session,
            summary=summary,
            human_review_flags=[],
            response_evidence_summary=[],
        )
        self.assertNotIn(empty_evidence_quality, ("Excellent", "Good"))

        real_evidence_quality = EvaluationReportService._derive_assessment_quality(
            session=self.session,
            summary=summary,
            human_review_flags=[],
            response_evidence_summary=[
                {"traceability": {"transcript_reference": {"confidence": "0.95"}}},
            ],
        )
        self.assertEqual(real_evidence_quality, "Excellent")

    def test_regenerate_report_marks_previous_one_stale_and_keeps_history(self):
        first = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        self._assert_not_held_for_review()
        first_report_id = first.data["id"]
        first_report = EvaluationReport.objects.get(public_id=first_report_id)

        regenerate = self.client.post(f"/api/v1/evaluations/reports/{first_report.public_id}/regenerate", {}, format="json")

        self.assertEqual(regenerate.status_code, 200)
        self.assertNotEqual(regenerate.data["id"], first.data["id"])
        first_report.refresh_from_db()
        self.assertEqual(first_report.report_status, EvaluationReport.STATUS_SUPERSEDED)
        self.assertEqual(EvaluationReport.objects.filter(evaluation=self.evaluation).count(), 2)
        self.assertTrue(AuditLog.objects.filter(action=AuditLogAction.PREVIOUS_REPORT_MARKED_STALE).exists())
        self.assertTrue(AuditLog.objects.filter(action=AuditLogAction.REPORT_REGENERATED).exists())

    def test_report_verify_reflects_stale_status_live(self):
        first = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        self._assert_not_held_for_review()
        first_report = EvaluationReport.objects.get(public_id=first.data["id"])

        before = self.client.get(f"/api/v1/evaluations/reports/verify/{first_report.report_number}")
        self.assertEqual(before.json()["verification_status"], "Authentic")

        self.client.post(f"/api/v1/evaluations/reports/{first_report.public_id}/regenerate", {}, format="json")

        after = self.client.get(f"/api/v1/evaluations/reports/verify/{first_report.report_number}")
        self.assertEqual(after.json()["verification_status"], "Superseded")

    def test_report_is_immutable_except_for_controlled_stale_transition(self):
        generate = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        report = EvaluationReport.objects.get(public_id=generate.data["id"])

        report.report_payload["tampered"] = True
        with self.assertRaises(ValidationError):
            report.save()

        with self.assertRaises(ValidationError):
            report.delete()

        with self.assertRaises(DatabaseError):
            EvaluationReport.objects.filter(pk=report.pk).update(
                readiness_reason="changed later",
            )

        with self.assertRaises(DatabaseError):
            EvaluationReport.objects.filter(pk=report.pk).delete()

    def test_generate_report_fails_when_consent_not_signed(self):
        self.session.candidate_consent_agreement = None
        self.session.save(update_fields=["candidate_consent_agreement"])

        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("consent", response.data["detail"].lower())
        self.assertFalse(EvaluationReport.objects.filter(evaluation=self.evaluation).exists())

    def test_generate_report_fails_when_scoring_summary_missing(self):
        new_session = InterviewSession.objects.create(
            candidate=self.candidate,
            organization=self.candidate.company,
            config=self.config,
            role_name=self.config.role_name,
            role_code=self.config.role_code,
            ui_language="EN",
            candidate_language="EN",
            tts_language_code="en-US",
            stt_language_code="en-US",
            total_questions=1,
            evaluation_tier=InterviewEvaluationTier.FULL,
            expires_at=InterviewSession.build_expiry(30),
            created_by=self.user,
        )
        new_evaluation = Evaluation.objects.create(
            session=new_session,
            candidate=self.candidate,
            evaluation_type=EvaluationType.INTERVIEW,
            scheduled_date=timezone.now() + timezone.timedelta(days=2),
            duration_minutes=45,
            created_by=self.user,
            status="COMPLETED",
            completed_at=timezone.now(),
        )
        new_consent_agreement = Agreement.objects.create(
            user=self.user,
            agreement_type=AgreementType.CANDIDATE_CONSENT,
            version="v1",
            method=AgreementMethod.CHECKBOX,
            status=AgreementStatus.SIGNED,
            accepted_at=timezone.now(),
        )
        new_session.status = "COMPLETED"
        new_session.ended_at = timezone.now()
        new_session.candidate_consent_agreement = new_consent_agreement
        new_session.save(update_fields=["status", "ended_at", "updated_at", "candidate_consent_agreement"])

        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{new_evaluation.public_id}/generate-report",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("scoring summary", response.data["detail"].lower())
        self.assertTrue(AuditLog.objects.filter(action=AuditLogAction.REPORT_GENERATION_FAILED).exists())

    def test_unauthorized_user_cannot_view_report(self):
        generate = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        report_id = generate.data["id"]

        self.client.force_authenticate(self.other_user)
        response = self.client.get(f"/api/v1/evaluations/reports/{report_id}")

        self.assertEqual(response.status_code, 404)

    def test_session_token_does_not_expose_interview_report(self):
        self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        anonymous = APIClient()
        response = anonymous.get(
            f"/api/v1/interviews/{self.session.public_id}/report/",
            HTTP_X_SESSION_TOKEN=self.session.access_token,
        )

        self.assertEqual(response.status_code, 403)

    def _add_full_competency_coverage(self):
        """Adds hygiene/communication/practical-task evidence on top of the
        single safety_awareness question setUp already builds, so the
        fixture clears MINIMUM_ASSESSED_COMPETENCIES (4) and can reach
        overall_score_available=True - required to exercise the
        scheduled-interview authoritative-score logic, which only kicks in
        once a headline score would otherwise be computable."""
        competencies = [
            ("hygiene_standards", "Hygiene Standards", "HK-HYG-001",
             ["clear surface", "apply sanitizer", "wipe dry"]),
            ("communication_ability", "Communication Ability", "HK-COM-001",
             ["listen first", "restate clearly", "confirm understanding"]),
            ("practical_task_execution", "Practical Task Execution", "HK-TASK-001",
             ["set temperature", "iron collar first", "hang immediately"]),
        ]
        for i, (code, name, question_code, indicators) in enumerate(competencies, start=2):
            template = QuestionTemplate.objects.create(
                role_name="Housekeeper", role_code="domestic_worker", question_code=question_code,
                question_version="1.0", question_status=QuestionLifecycleStatus.ACTIVE,
                domain="Household Operations", skill_tag=code, skill=name, sequence_number=i,
                difficulty=QuestionDifficulty.MEDIUM, question_text=f"Describe {name}.",
                question_type="scenario", question_format="SCENARIO", language="EN",
                scoring_type="0/3/5", difficulty_score=2, estimated_time_seconds=60,
                expected_answer_type="multi_step", evaluation_tier=InterviewEvaluationTier.FULL,
                rubric_version="v2.0", question_set_version="v1.2", critical_question=False, is_active=True,
            )
            session_question = SessionQuestion.objects.create(
                session=self.session, question_template=template, question_text=template.question_text,
                domain=template.domain, skill=template.skill_tag, difficulty=template.difficulty,
                question_order=i, status="ANSWERED", is_mandatory=True,
                asked_at=timezone.now(), answered_at=timezone.now(),
            )
            answer_text = f"I would {', '.join(indicators)}."
            response = CandidateResponse.objects.create(
                session=self.session, question=session_question, response_type=CandidateResponseType.TEXT,
                transcript=answer_text, original_transcript=answer_text, transcript_language="en",
                translated_transcript=answer_text, translation_status="COMPLETED", text_response=answer_text,
                interpretation_status="COMPLETED", processing_status="RULE_INPUT_PREPARED",
                stt_status="COMPLETED", stt_confidence="0.9500",
            )
            CandidateResponseTranslation.objects.create(
                response=response, session=self.session, question=session_question,
                source_language="EN", target_language="EN", original_transcript=answer_text,
                translated_transcript=answer_text, provider="fake-translate", provider_model="v1",
                status="COMPLETED",
            )
            CandidateResponseInterpretation.objects.create(
                response=response, session=self.session, question=session_question,
                provider="fake-interpret", model="v1", status="COMPLETED", confidence_score="0.950",
                structured_output={"transcript_issues": []},
            )
            EvaluationInputArtifact.objects.create(
                response=response, session=self.session, question=session_question,
                competency_code=code, expected_indicators=indicators, observed_indicators=indicators,
                missing_indicators=[], risk_flags=[], source_interpretation_status="COMPLETED",
                requires_human_review=False,
            )
            ScoringRule.objects.create(
                rule_set=self.rule_set, competency_code=code, competency_name=name,
                question_template=template, question_code=question_code, expected_indicators=indicators,
                required_indicators=indicators[:1], weighted_indicators={ind: "3" for ind in indicators},
                max_score="10.00", pass_threshold="7.00",
                scoring_method=ScoringRule.SCORING_METHOD_WEIGHTED_MATCH, is_active=True,
            )
        Week6ScoringService.run_for_evaluation(evaluation=self.evaluation, actor=self.user, rule_set=self.rule_set)

    def test_scheduled_interview_has_no_report_while_rating_pending(self):
        # GOV-02: the pending report used to carry a readiness label and the
        # AI's percentage on a result nobody had rated (seen on production
        # 20 Oct). The report now waits for the evaluator's rating.
        self._add_full_competency_coverage()
        self.session.scheduled_start_at = timezone.now() - timezone.timedelta(days=1)
        self.session.save(update_fields=["scheduled_start_at"])

        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.evaluation.reports.exists())

    def test_scheduled_interview_report_uses_evaluator_average_once_rated(self):
        self._add_full_competency_coverage()
        self.session.scheduled_start_at = timezone.now() - timezone.timedelta(days=1)
        self.session.save(update_fields=["scheduled_start_at"])
        EvaluatorRating.objects.create(
            evaluation=self.evaluation,
            safety_awareness=80, hygiene=75, communication=85, behavior_integrity=70, task_execution=60,
            rated_by=self.user,
        )

        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        summary = response.data["report_payload"]["executive_summary"]
        # The evaluator-led outcome is the four-field equal average; the
        # behavioral indicator remains a separate risk measure.
        expected = round((80 + 75 + 85 + 60) / 4)
        self.assertEqual(summary["overall_score"], expected)
        self.assertTrue(summary["overall_score_available"])
        self.assertEqual(summary["score_source"], "EVALUATOR_ASSESSMENT")
        self.assertIsNotNone(summary["secondary_score"])
        self.assertEqual(summary["secondary_score"]["source"], "AI_ASSESSMENT")
        self.assertEqual(response.data["report_payload"]["assessment_context"]["assessment_mode"], "Employer-led / Evaluator-rated")

    def test_ai_interview_report_score_source_unchanged(self):
        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        summary = response.data["report_payload"]["executive_summary"]
        self.assertEqual(summary["score_source"], "AI_ASSESSMENT")
        self.assertIsNone(summary["secondary_score"])
        self.assertEqual(summary["overall_score_display"], "Not fully available")
        self.assertFalse(summary["overall_score_available"])

    def test_assessment_mode_reflects_real_session_mode(self):
        default_response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        self.assertEqual(
            default_response.data["report_payload"]["assessment_context"]["assessment_mode"],
            "AI-Led Interview",
        )

        self.session.scheduled_start_at = timezone.now() - timezone.timedelta(days=1)
        self.session.save(update_fields=["scheduled_start_at"])
        scheduled_response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        # GOV-02: no report before the evaluator's rating exists.
        self.assertEqual(scheduled_response.status_code, 400)

        EvaluatorRating.objects.create(
            evaluation=self.evaluation, safety_awareness=35, hygiene=80, communication=75,
            task_execution=80, behavior_integrity=70, rated_by=self.user,
        )
        rated_response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )
        self.assertEqual(rated_response.status_code, 200, rated_response.data)
        payload = rated_response.data["report_payload"]
        self.assertEqual(payload["assessment_context"]["assessment_mode"], "Employer-led / Evaluator-rated")
        # HR-02: the evaluator's rating is the human review, named and dated.
        record = payload["assessment_context"]["human_review_record"]
        self.assertEqual(record["code"], "REVIEWED")
        self.assertEqual(record["reviewer_name"], self.user.get_full_name())
        self.assertTrue(record["display"].startswith(f"Reviewed by {self.user.get_full_name()} on "))
        # DOC-03 / DOC-04: a 35 Safety rating is a High risk with a plan item,
        # even though the four-field average still reads Ready.
        self.assertEqual(payload["readiness_status"], "READY")
        self.assertEqual(payload["risk_indicators"]["safety_risk"]["level"], "High")
        self.assertEqual(payload["risk_indicators"]["integrity_risk"]["level"], "Low")
        self.assertEqual([item["competency"] for item in payload["improvement_plan"]], ["Safety Awareness"])
        self.assertIn("Behavioral Indicators", [row["competency_name"] for row in payload["competency_breakdown"]])
        # The employer PDF sections are filled from the evaluator's ratings:
        # Top Risks, Competency Overview, evidence severity, assessment type,
        # session completeness and a plain date.
        summary = payload["executive_summary"]
        self.assertEqual(summary["top_risks"], ["Readiness gap identified in safety awareness"])
        self.assertNotIn("Strong safety awareness", summary["top_strengths"])
        status = {item["label"]: item for item in payload["critical_competency_status"]}
        self.assertEqual(status["Safety Awareness"]["tone"], "danger")
        self.assertEqual(status["Safety Awareness"]["score_display"], "35/100")
        self.assertEqual(status["Hygiene & Standards"]["tone"], "good")
        context = payload["assessment_context"]
        self.assertEqual(context["assessment_type"], "Pre-Employment Readiness")
        self.assertIsInstance(context["assessment_completeness"], int)
        self.assertRegex(context["assessment_date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertTrue(all("severity" in item for item in payload["evidence_summary"]))


class ReportArabicLanguageTests(TestCase):
    """A candidate who interviewed in Arabic (InterviewSession.candidate_language)
    gets an Arabic employer report - real RTL template, translated labels
    and dynamically-generated content - not the English one with the
    language silently ignored. Mirrors
    api.evaluations.tests.CertificateArabicLanguageTests."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_dir = tempfile.mkdtemp(prefix="report-ar-tests-")
        cls._override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="report-ar@example.com",
            password="testpass123",
            first_name="Report",
            last_name="Arabic",
            role=Roles.B2C,
            is_verified=True,
        )
        self.client.force_authenticate(self.user)
        self.candidate = Candidate.objects.create(
            first_name="Fatima",
            last_name="AlRashid",
            email="report-ar-candidate@example.com",
            passport_id="REPORTAR001",
            job_role="NA",
            core_skills="safety",
            preferred_language="AR",
            passport_document="candidates/documents/passport/test.pdf",
            created_by=self.user,
        )
        self.config = InterviewConfiguration.objects.create(
            role_name="Housekeeper",
            role_code="domestic_worker",
            language="AR",
            evaluation_tier=InterviewEvaluationTier.FULL,
            duration_minutes=45,
            total_questions=1,
            allow_retries=True,
            max_retries=1,
            enable_translation=True,
            rubric_version="v2.0",
            question_set_version="v1.2",
        )
        self.session = InterviewSession.objects.create(
            candidate=self.candidate,
            organization=self.candidate.company,
            config=self.config,
            role_name=self.config.role_name,
            role_code=self.config.role_code,
            ui_language="AR",
            candidate_language="AR",
            tts_language_code="ar-SA",
            stt_language_code="ar-SA",
            translation_target="EN",
            total_questions=1,
            evaluation_tier=InterviewEvaluationTier.FULL,
            package_code="premium",
            package_name="Premium",
            rubric_version="v2.0",
            question_set_version="v1.2",
            started_at=timezone.now(),
            ended_at=timezone.now(),
            expires_at=InterviewSession.build_expiry(30),
            created_by=self.user,
            status="COMPLETED",
        )
        consent_agreement = Agreement.objects.create(
            user=self.user,
            agreement_type=AgreementType.CANDIDATE_CONSENT,
            version="v1",
            method=AgreementMethod.CHECKBOX,
            status=AgreementStatus.SIGNED,
            accepted_at=timezone.now(),
        )
        self.session.candidate_consent_agreement = consent_agreement
        self.session.save(update_fields=["candidate_consent_agreement"])
        self.template = QuestionTemplate.objects.create(
            role_name="Housekeeper",
            role_code="domestic_worker",
            question_code="HK-SAF-AR-003",
            question_version="1.0",
            question_status=QuestionLifecycleStatus.ACTIVE,
            domain="Safety & Hygiene",
            skill_tag="safety_awareness",
            skill="Safety Awareness",
            sequence_number=1,
            difficulty=QuestionDifficulty.MEDIUM,
            question_text="What do you do when a child slips near a spill?",
            question_type="safety",
            question_format="SCENARIO",
            language="AR",
            scoring_type="0/3/5",
            difficulty_score=2,
            estimated_time_seconds=60,
            expected_answer_type="multi_step",
            evaluation_tier=InterviewEvaluationTier.FULL,
            rubric_version="v2.0",
            question_set_version="v1.2",
            critical_question=False,
            is_active=True,
        )
        self.session_question = SessionQuestion.objects.create(
            session=self.session,
            question_template=self.template,
            question_text=self.template.question_text,
            domain=self.template.domain,
            skill=self.template.skill_tag,
            difficulty=self.template.difficulty,
            question_order=1,
            status="ANSWERED",
            is_mandatory=True,
            asked_at=timezone.now(),
            answered_at=timezone.now(),
        )
        self.response = CandidateResponse.objects.create(
            session=self.session,
            question=self.session_question,
            response_type=CandidateResponseType.TEXT,
            transcript="I would move the child away, dry the floor, and warn others.",
            original_transcript="سأبعد الطفل وأنشف الأرض وأنبه الآخرين",
            transcript_language="ar",
            translated_transcript="I would move the child away, dry the floor, and warn others.",
            translation_status="COMPLETED",
            text_response="I would move the child away, dry the floor, and warn others.",
            interpretation_status="COMPLETED",
            processing_status="RULE_INPUT_PREPARED",
            stt_status="COMPLETED",
            stt_confidence="0.9100",
        )
        CandidateResponseTranslation.objects.create(
            response=self.response,
            session=self.session,
            question=self.session_question,
            source_language="AR",
            target_language="EN",
            original_transcript=self.response.original_transcript,
            translated_transcript=self.response.translated_transcript,
            provider="fake-translate",
            provider_model="v1",
            status="COMPLETED",
        )
        # Scoring reads the interpreted answer; without this the response is
        # never scored and report generation is refused.
        CandidateResponseInterpretation.objects.create(
            response=self.response,
            session=self.session,
            question=self.session_question,
            provider="fake-interpret",
            model="v1",
            status="COMPLETED",
            confidence_score="0.920",
            structured_output={},
        )
        EvaluationInputArtifact.objects.create(
            response=self.response,
            session=self.session,
            question=self.session_question,
            competency_code="safety_awareness",
            expected_indicators=["move child away", "dry floor", "warn others"],
            observed_indicators=["move child away", "dry floor"],
            missing_indicators=["warn others"],
            risk_flags=[],
            source_interpretation_status="COMPLETED",
            requires_human_review=False,
            metadata={"source": "report-ar"},
        )
        self.evaluation = Evaluation.objects.create(
            session=self.session,
            candidate=self.candidate,
            evaluation_type=EvaluationType.INTERVIEW,
            scheduled_date=timezone.now() + timezone.timedelta(days=1),
            duration_minutes=45,
            created_by=self.user,
            status="COMPLETED",
            completed_at=timezone.now(),
        )
        self.rule_set = ScoringRuleSet.objects.create(
            name="Report AR Default",
            version="report-ar-v1",
            role_code="domestic_worker",
            role_name="Housekeeper",
            evaluation_tier=InterviewEvaluationTier.FULL,
            is_active=True,
            created_by=self.user,
        )
        ScoringRule.objects.create(
            rule_set=self.rule_set,
            competency_code="safety_awareness",
            competency_name="Safety Awareness",
            question_template=self.template,
            question_code="HK-SAF-AR-003",
            expected_indicators=["move child away", "dry floor", "warn others"],
            required_indicators=["move child away"],
            weighted_indicators={
                "move child away": "4",
                "dry floor": "3",
                "warn others": "3",
            },
            max_score="10.00",
            pass_threshold="8.00",
            scoring_method=ScoringRule.SCORING_METHOD_WEIGHTED_MATCH,
            is_active=True,
        )
        Week6ScoringService.run_for_evaluation(
            evaluation=self.evaluation,
            actor=self.user,
            rule_set=self.rule_set,
        )

    def test_arabic_interview_produces_a_real_arabic_pdf(self):
        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["report_payload"]["language"], "ar")
        report = EvaluationReport.objects.get(evaluation=self.evaluation)
        pdf_bytes = report.employer_pdf.read()
        self.assertTrue(pdf_bytes.startswith(b"%PDF"))
        # A real, non-trivial multi-page PDF - not an empty/broken render.
        self.assertGreater(len(pdf_bytes), 20000)

    def test_arabic_report_uses_the_arabic_template_and_font_context(self):
        from unittest.mock import patch

        with patch("api.reports.services.render_to_string") as mock_render:
            mock_render.return_value = "<html></html>"
            self.client.post(
                f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
                {},
                format="json",
            )

        template_name, context = mock_render.call_args[0]
        self.assertEqual(template_name, "reports/employer_report_ar.html")
        self.assertIn("arabic_font_regular_uri", context)
        self.assertEqual(context["report"]["language"], "ar")

    def test_arabic_report_translates_dynamic_payload_content(self):
        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {},
            format="json",
        )

        payload = response.data["report_payload"]
        self.assertEqual(payload["assessment_context"]["assessment_status"], "مكتمل")
        self.assertEqual(payload["classification"], EvaluationReportService.CLASSIFICATION_AR)
        self.assertIn(
            payload["assessment_context"]["assessment_quality"],
            ("ممتازة", "جيدة", "محدودة"),
        )
        self.assertIn(
            payload["executive_summary"]["evaluation_reliability"],
            ("مرتفعة", "متوسطة", "منخفضة"),
        )

    def test_english_interview_still_uses_the_english_template(self):
        self.session.candidate_language = "EN"
        self.session.save(update_fields=["candidate_language"])

        from unittest.mock import patch

        with patch("api.reports.services.render_to_string") as mock_render:
            mock_render.return_value = "<html></html>"
            self.client.post(
                f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
                {},
                format="json",
            )

        template_name, context = mock_render.call_args[0]
        self.assertEqual(template_name, "reports/employer_report.html")
        self.assertNotIn("arabic_font_regular_uri", context)
        self.assertEqual(context["report"]["language"], "en")


class TopStrengthsAndRisksTests(TestCase):
    """A competency can never appear as both a "strength" and a risk/gap in
    the same report - a strength must have actually met its own configured
    pass_threshold, not just ranked highest among several failing
    competencies."""

    def test_highest_scoring_competency_is_not_a_strength_if_it_failed_its_own_threshold(self):
        competency_breakdown = [
            {
                "display_name": "Patient Safety Awareness",
                "percentage": 40,
                "pass_threshold": 70,
                "max_score": 10,
                "completed_response_count": 2,
                "assessment_status": "BELOW_THRESHOLD",
            },
            {
                "display_name": "Hygiene Standards",
                "percentage": 10,
                "pass_threshold": 70,
                "max_score": 10,
                "completed_response_count": 2,
                "assessment_status": "BELOW_THRESHOLD",
            },
        ]

        strengths, risks = EvaluationReportService._derive_top_strengths_and_risks(
            competency_breakdown=competency_breakdown,
            critical_failures=[],
        )

        self.assertEqual(strengths, ["No significant strengths identified in this assessment."])
        self.assertIn("Readiness gap identified in patient safety awareness", risks)

    def test_a_competency_that_actually_passed_its_threshold_is_a_strength(self):
        competency_breakdown = [
            {
                "display_name": "Patient Safety Awareness",
                "percentage": 90,
                "pass_threshold": 70,
                "max_score": 10,
                "completed_response_count": 2,
                "assessment_status": "MEETS_THRESHOLD",
            },
            {
                "display_name": "Hygiene Standards",
                "percentage": 10,
                "pass_threshold": 70,
                "max_score": 10,
                "completed_response_count": 2,
                "assessment_status": "BELOW_THRESHOLD",
            },
        ]

        strengths, risks = EvaluationReportService._derive_top_strengths_and_risks(
            competency_breakdown=competency_breakdown,
            critical_failures=[],
        )

        self.assertIn("Strong patient safety awareness", strengths)
        self.assertNotIn("Readiness gap identified in patient safety awareness", risks)


class CompetencyRowMergeTests(TestCase):
    """behavior_integrity and psych_professional both display as
    "Behavioral Indicators" (see _friendly_competency_name), so
    _build_competency_breakdown merges same-named rows instead of
    showing two rows with the same label and different scores."""

    def _row(self, *, score, max_score, assessment_status, competency_code, pass_threshold=70):
        completed = 1 if max_score else 0
        return {
            "competency_code": competency_code,
            "competency_name": competency_code,
            "display_name": "Behavioral Indicators",
            "score": score,
            "max_score": max_score,
            "percentage": round(score / max_score * 100, 2) if max_score else 0,
            "status": assessment_status,
            "assessment_status": assessment_status,
            "score_display": f"{score}/{max_score}",
            "response_count": 1,
            "completed_response_count": completed,
            "incomplete_response_count": 0,
            "pass_threshold": pass_threshold,
            "explanation": "",
        }

    def test_two_passing_rows_merge_into_one_summed_row(self):
        rows = [
            self._row(score=8, max_score=10, assessment_status="MEETS_THRESHOLD", competency_code="behavior_integrity"),
            self._row(score=9, max_score=10, assessment_status="MEETS_THRESHOLD", competency_code="psych_professional"),
        ]

        merged = EvaluationReportService._merge_rows_by_display_name(rows, language="en")

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["display_name"], "Behavioral Indicators")
        self.assertEqual(merged[0]["score"], 17)
        self.assertEqual(merged[0]["max_score"], 20)
        self.assertEqual(merged[0]["assessment_status"], "MEETS_THRESHOLD")

    def test_below_threshold_row_wins_even_when_the_other_passed(self):
        rows = [
            self._row(score=2, max_score=10, assessment_status="BELOW_THRESHOLD", competency_code="behavior_integrity"),
            self._row(score=9, max_score=10, assessment_status="MEETS_THRESHOLD", competency_code="psych_professional"),
        ]

        merged = EvaluationReportService._merge_rows_by_display_name(rows, language="en")

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["assessment_status"], "BELOW_THRESHOLD")

    def test_two_below_threshold_rows_merge_without_crashing(self):
        # Regression: the first version of this merge crashed with
        # StopIteration when every row in the group already matched a
        # severity case (nothing left to fall back to).
        rows = [
            self._row(score=1, max_score=10, assessment_status="BELOW_THRESHOLD", competency_code="behavior_integrity"),
            self._row(score=2, max_score=10, assessment_status="BELOW_THRESHOLD", competency_code="psych_professional"),
        ]

        merged = EvaluationReportService._merge_rows_by_display_name(rows, language="en")

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["assessment_status"], "BELOW_THRESHOLD")
        self.assertEqual(merged[0]["score"], 3)

    def test_row_with_no_collision_passes_through_unchanged(self):
        rows = [
            {**self._row(score=8, max_score=10, assessment_status="MEETS_THRESHOLD", competency_code="safety_awareness"), "display_name": "Safety Awareness"},
        ]

        merged = EvaluationReportService._merge_rows_by_display_name(rows, language="en")

        self.assertEqual(merged, rows)


class EmployerPayloadFaceMatchScoreTests(TestCase):
    """face_match_score is an internal biometric confidence score, not an
    assessment result - exposing the exact number in a document an
    employer receives risks letting the underlying acceptance/rejection
    threshold be inferred over time, and it's sensitive biometric detail
    about the candidate with no operational need to be shown.
    _sanitize_employer_payload must always strip it; only the pass/fail
    employer_status ("Completed"/"Not Completed") is employer-facing."""

    def test_face_match_score_is_stripped_from_employer_payload(self):
        payload = {
            "identity_verification": {
                "employer_status": "Completed",
                "face_match_score": 92.5,
                "method": "SESSION_IDENTITY_VERIFICATION",
                "liveness_passed": True,
            },
        }

        sanitized = EvaluationReportService._sanitize_employer_payload(payload)

        self.assertNotIn("face_match_score", sanitized["identity_verification"])
        self.assertNotIn("method", sanitized["identity_verification"])
        self.assertNotIn("liveness_passed", sanitized["identity_verification"])
        self.assertEqual(sanitized["identity_verification"]["employer_status"], "Completed")


class ReportViewerLanguageTests(TestCase):
    """An employer viewing in Arabic sees an English-interview report in
    Arabic (its rendition), with the same scores and readiness, while the
    report itself stays as written."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_dir = tempfile.mkdtemp(prefix="report-viewer-lang-tests-")
        cls._override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)
        super().tearDownClass()

    setUp = EvaluationReportApiTests.setUp

    def _english_report(self):
        response = self.client.post(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/generate-report",
            {}, format="json", HTTP_ACCEPT_LANGUAGE="en",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.evaluation.refresh_from_db()
        if self.evaluation.review_status == "REQUIRED":
            self.evaluation.review_status = "APPROVED"
            self.evaluation.save(update_fields=["review_status"])
        report = EvaluationReport.objects.get(evaluation=self.evaluation, report_status="ACTIVE")
        self.assertEqual(report.report_payload["language"], "en")
        return report

    def _get_report(self, language):
        return self.client.get(
            f"/api/v1/evaluations/evaluations/{self.evaluation.public_id}/report",
            HTTP_ACCEPT_LANGUAGE=language,
        )

    def test_arabic_viewer_gets_the_report_in_arabic_with_the_same_outcome(self):
        report = self._english_report()
        original = copy.deepcopy(report.report_payload)

        response = self._get_report("ar")

        self.assertEqual(response.status_code, 200)
        data = response.data
        payload = data["report_payload"]
        self.assertEqual(data["language"], "ar")
        self.assertEqual(data["source_language"], "en")
        self.assertEqual(payload["language"], "ar")
        self.assertEqual(payload["legal_disclaimer"], EvaluationReportService.LEGAL_DISCLAIMER_AR)
        self.assertEqual(payload["classification"], EvaluationReportService.CLASSIFICATION_AR)
        for item in payload["assessment_context"]["assessment_coverage"]:
            self.assertIn(item["label"], EvaluationReportService.CANONICAL_COMPETENCY_DIMENSIONS_AR)
        # Same result, only reworded.
        self.assertEqual(
            payload["executive_summary"]["readiness_indicator"]["code"],
            original["executive_summary"]["readiness_indicator"]["code"],
        )
        self.assertEqual(payload["executive_summary"]["overall_score"], original["executive_summary"]["overall_score"])
        self.assertEqual(payload["generated_at"], original["generated_at"])
        # The report itself is unchanged.
        report.refresh_from_db()
        self.assertEqual(report.report_payload, original)
        self.assertEqual(report.renditions.count(), 1)

    def test_rendition_is_built_once_and_reused(self):
        self._english_report()
        first = self._get_report("ar").data["report_payload"]
        second = self._get_report("ar").data["report_payload"]
        self.assertEqual(first, second)
        self.assertEqual(EvaluationReport.objects.get(evaluation=self.evaluation).renditions.count(), 1)

    def test_english_viewer_gets_the_report_as_written(self):
        report = self._english_report()
        data = self._get_report("en").data
        self.assertEqual(data["language"], "en")
        self.assertEqual(data["report_payload"], report.report_payload)
        self.assertFalse(report.renditions.exists())

    def test_arabic_pdf_download_and_verification_hashes(self):
        report = self._english_report()
        response = self.client.get(
            f"/api/v1/evaluations/reports/{report.public_id}/export-pdf", HTTP_ACCEPT_LANGUAGE="ar",
        )
        self.assertEqual(response.status_code, 200)
        pdf_bytes = b"".join(response.streaming_content)
        self.assertTrue(pdf_bytes.startswith(b"%PDF"))
        rendition = report.renditions.get(language="ar")
        self.assertEqual(rendition.pdf_hash, hashlib.sha256(pdf_bytes).hexdigest())
        self.assertIn(f"{report.report_number}-ar.pdf", response["Content-Disposition"])

        verification = self.client.get(
            f"/api/v1/evaluations/reports/verify/{report.report_number}", HTTP_ACCEPT_LANGUAGE="ar",
        ).json()
        hashes = {item["language"]: item["sha256_hash"] for item in verification["language_versions"]}
        self.assertEqual(hashes, {"en": report.pdf_hash, "ar": rendition.pdf_hash})
        self.assertEqual(verification["verification_status"], "Authentic")
        self.assertEqual(verification["public_report_status"], "نشط")

    def test_english_pdf_download_is_the_original_file(self):
        report = self._english_report()
        response = self.client.get(
            f"/api/v1/evaluations/reports/{report.public_id}/export-pdf", HTTP_ACCEPT_LANGUAGE="en",
        )
        pdf_bytes = b"".join(response.streaming_content)
        self.assertEqual(hashlib.sha256(pdf_bytes).hexdigest(), report.pdf_hash)

    def test_superseded_report_is_not_rendered_again(self):
        report = self._english_report()
        report.report_status = EvaluationReport.STATUS_SUPERSEDED
        report.save()
        self.assertIsNone(EvaluationReportService.rendition_for(report, "ar"))

    def test_a_changed_result_is_never_shown_as_a_rendition(self):
        report = self._english_report()
        from unittest.mock import patch

        with patch.object(EvaluationReportService, "_same_outcome", return_value=False):
            self.assertIsNone(EvaluationReportService.rendition_for(report, "ar"))
        self.assertFalse(report.renditions.exists())


class EvaluatorReportViewerLanguageTests(ReportViewerLanguageTests):
    """The same for an employer-led (evaluator-rated) report."""

    def _english_report(self):
        self._add_full_competency_coverage()
        self.session.scheduled_start_at = timezone.now() - timezone.timedelta(days=1)
        self.session.save(update_fields=["scheduled_start_at"])
        EvaluatorRating.objects.create(
            evaluation=self.evaluation,
            safety_awareness=80, hygiene=75, communication=85, behavior_integrity=70, task_execution=55,
            rated_by=self.user,
        )
        return super()._english_report()

    _add_full_competency_coverage = EvaluationReportApiTests._add_full_competency_coverage

    def test_evaluator_rendition_names_dimensions_and_risks_in_arabic(self):
        report = self._english_report()
        self.assertEqual(report.metadata.get("assessment_source"), "EMPLOYER_EVALUATOR")
        payload = self._get_report("ar").data["report_payload"]
        names = [item["competency_name"] for item in payload["competency_breakdown"]]
        self.assertEqual(names, list(EvaluationReportService.CANONICAL_COMPETENCY_DIMENSIONS_AR))
        self.assertEqual(payload["executive_summary"]["readiness_indicator"]["code"], report.readiness_status)
        self.assertEqual(payload["readiness_label"], EvaluationReportService.EVALUATOR_READINESS_LABELS[report.readiness_status][1])
        self.assertEqual(payload["executive_summary"]["secondary_score"]["label"], "درجة تقييم الذكاء الاصطناعي (مرجعية)")
        self.assertEqual(payload["assessment_context"]["assessment_mode"], "بقيادة صاحب العمل / تقييم المقيّم")
        # Task execution was rated 55: its improvement item is in Arabic.
        plan = {item["competency"]: item for item in payload["improvement_plan"]}
        self.assertIn("تنفيذ المهام العملية", plan)
        item = plan["تنفيذ المهام العملية"]
        from api.reports import training_recommendations as training

        expected_area = training.training_area("PRACTICAL_TASKS", self.session.role_code, "ar")
        self.assertEqual(item["training_area"], expected_area)
        self.assertEqual(item["recommended_action"], expected_area)
        self.assertEqual(item["finding"], "قيّم المقيّم تنفيذ المهام العملية بدرجة 55/100.")
        self.assertIn("إعادة تقييم", item["reassessment"])
        self.assertEqual(item["status"], "RECOMMENDED")
        self.assertTrue(payload["improvement_plan_note"])


class ImprovementPlanTrainingRecommendationTests(TestCase):
    """Improvement Plan spec (28 Nov 2026), section 12 test cases: one card
    per confirmed gap, built only from the recorded assessment output, with
    the approved wording - and never a claim that training was completed."""

    STANDARD_EN = ": The candidate's assessment result was below the level expected for this role."
    CRITICAL_EN = ": A critical requirement was not met in this assessment."

    def _risks(self, **levels):
        risks = {"note": "n"}
        for key in ("safety_risk", "hygiene_risk", "communication_risk", "practical_tasks_risk", "integrity_risk"):
            risks[key] = {"level": levels.get(key, "Low"), "evidence": [], "risk_score": 20, "risk_score_display": "20"}
        return risks

    def _row(self, code, name, status="PASS", score_display="8/10 (80.0%)", percentage=80.0):
        return {"competency_code": code, "competency_name": name, "status": status,
                "assessment_status": status, "score_display": score_display, "percentage": percentage}

    def _breakdown(self, safety="BELOW_THRESHOLD"):
        return [
            self._row("safety_awareness", "Safety Awareness", safety, "7/20 (35.0%)", 35.0),
            self._row("communication", "Communication"),
            self._row("practical_tasks", "Practical Tasks"),
            self._row("behavior_integrity", "Behavior Integrity"),
        ]

    def _evidence(self, **extra):
        item = {"competency_code": "safety_awareness", "competency_name": "Safety Awareness", "question_order": 4,
                "missing_indicators": ["keep child away from pool"], "critical_failure": False,
                "critical_indicators_detected": []}
        item.update(extra)
        return [item]

    def _plan(self, *, role_code="child_caregiver", language="en", readiness="PARTIALLY_READY", breakdown=None,
              risks=None, critical_failures=(), evidence=None):
        if risks is None:
            risks = self._risks(safety_risk="High")
            risks["safety_risk"].update({"risk_score": 65, "risk_score_display": "65"})
        return EvaluationReportService._build_improvement_plan(
            readiness_indicator={"code": readiness},
            competency_breakdown=self._breakdown() if breakdown is None else breakdown,
            risk_indicators=risks,
            critical_failures=list(critical_failures),
            language=language,
            role_code=role_code,
            response_evidence_summary=self._evidence() if evidence is None else evidence,
        )

    # Case 1 - confirmed standard gap with evidence and a relevant recommendation.
    def test_standard_gap_card_follows_the_approved_structure(self):
        (card,) = self._plan()
        self.assertTrue(card["gap"].endswith(self.STANDARD_EN))
        self.assertFalse(card["critical"])
        self.assertEqual(card["result"], "7/20 (35.0%)")
        self.assertEqual(card["risk_score_display"], "65/100")
        self.assertEqual(card["risk_level_display"], "High")
        self.assertEqual(card["priority_display"], "High")
        self.assertEqual(
            card["evidence"],
            ['Question 4: the answer did not include these expected points: "keep child away from pool".'],
        )
        self.assertEqual(
            card["training_area"],
            "Specialized child-safety training (supervision, home hazards and first aid for children)",
        )
        self.assertEqual(
            card["rationale"],
            'This recommendation addresses the identified gap: the candidate\'s answers did not include '
            '"keep child away from pool". The recommended training focuses on the child-safety skills '
            "(supervision, home hazards and first aid for children) required for this role.",
        )
        self.assertTrue(card["reassessment"].startswith("Reassess "))
        self.assertTrue(card["reassessment"].endswith(
            "after the recommended training is completed, to measure any actual improvement."
        ))
        self.assertEqual(card["status_display"], "Recommended – Not Yet Completed")

    # Case 2 - critical failure: critical wording, its evidence, risk level, High priority.
    def test_critical_failure_card(self):
        risks = self._risks(safety_risk="High")
        risks["safety_risk"].update({"risk_score": 10, "risk_score_display": "10"})
        (card,) = self._plan(
            breakdown=self._breakdown(safety="PASS"),
            risks=risks,
            critical_failures=[{"competency_code": "safety_awareness", "competency_name": "Safety Awareness"}],
            evidence=self._evidence(critical_failure=True, critical_indicators_detected=["leaves child alone"],
                                    missing_indicators=[]),
        )
        self.assertTrue(card["critical"])
        self.assertTrue(card["gap"].endswith(self.CRITICAL_EN))
        self.assertEqual(card["priority"], "High")
        self.assertEqual(card["risk_level_display"], "High")
        self.assertEqual(card["risk_score_display"], "10/100")
        self.assertEqual(
            card["evidence"], ['Question 4: the answer included a critical failure point: "leaves child alone".'],
        )
        self.assertIn("critical failure point: leaves child alone", card["rationale"])

    def test_critical_hits_are_read_from_the_scoring_explanation(self):
        self.assertEqual(
            EvaluationReportService._critical_hits_from_explanation(
                "Matched indicators: a. Critical failure indicators detected: leaves child alone, ignores fire. "
                "Human review is still required for this response."
            ),
            ["leaves child alone", "ignores fire"],
        )

    def _limits(self, breakdown, risks, role_code="child_caregiver", critical_failures=(), language="en"):
        return EvaluationReportService._build_improvement_evidence_limits(
            competency_breakdown=breakdown, risk_indicators=risks,
            critical_failures=list(critical_failures), role_code=role_code, language=language,
        )

    # Cases 3 and 4 - insufficient evidence / not assessed: no recommendation.
    def test_insufficient_evidence_and_not_assessed_are_not_gaps(self):
        breakdown = [self._row("safety_awareness", "Safety Awareness", "INSUFFICIENT_EVIDENCE", "Insufficient Evidence")]
        risks = self._risks()
        for key in ("safety_risk", "practical_tasks_risk", "hygiene_risk"):
            risks[key]["level"] = "Not Assessed"
        plan = self._plan(readiness="INCOMPLETE", breakdown=breakdown, risks=risks, evidence=[])
        self.assertEqual(plan, [])
        limits = {item["dimension"]: item for item in self._limits(breakdown, risks)}
        # Hygiene is not required for child_caregiver, so it is not listed.
        self.assertEqual(set(limits), {"SAFETY", "PRACTICAL_TASKS"})
        self.assertEqual(limits["SAFETY"]["status_display"], "Insufficient Evidence")
        self.assertTrue(limits["SAFETY"]["explanation"].startswith(
            "This assessment did not provide enough completed evidence to determine the candidate's level in "
        ))
        self.assertEqual(limits["PRACTICAL_TASKS"]["status_display"], "Not Assessed")
        self.assertTrue(limits["PRACTICAL_TASKS"]["explanation"].endswith(
            "was not assessed in this assessment, although it is required for this role."
        ))
        self.assertEqual(
            limits["PRACTICAL_TASKS"]["next_step"],
            "Complete the assessment of this competency before deciding whether training is needed.",
        )
        for item in limits.values():
            self.assertNotIn("training_area", item)
        self.assertTrue(training_limits_note("en").endswith("so no training is recommended at this stage."))

    # Case 5 - inconclusive evidence that needs human review.
    def test_low_interpretation_confidence_alone_is_evidence_not_conclusive(self):
        breakdown = [self._row("communication", "Communication", "PASS", "17/20 (85.0%)", 85.0)]
        risks = self._risks(communication_risk="Medium")
        self.assertEqual(self._plan(breakdown=breakdown, risks=risks, evidence=[]), [])
        (limit,) = self._limits(breakdown, risks)
        self.assertEqual(limit["status_display"], "Evidence Not Conclusive")
        self.assertEqual(
            limit["next_step"], "These answers were scored on what they clearly show. Check this competency at onboarding or in a reassessment before deciding on training.",
        )

    def test_communication_below_threshold_stays_a_gap(self):
        breakdown = [self._row("communication", "Communication", "BELOW_THRESHOLD", "10/20 (50.0%)", 50.0)]
        risks = self._risks(communication_risk="Medium")
        plan = self._plan(breakdown=breakdown, risks=risks, evidence=[])
        self.assertEqual([item["dimension"] for item in plan], ["COMMUNICATION"])
        self.assertEqual(self._limits(breakdown, risks), [])

    # Case 6 - role-specific wording, and General only as a fallback.
    def test_role_group_wording_and_general_fallback(self):
        breakdown = [self._row("behavior_integrity", "Behavior Integrity", "BELOW_THRESHOLD", "5/20 (25.0%)", 25.0)]
        risks = self._risks(integrity_risk="High")
        evidence = [{"competency_code": "behavior_integrity", "question_order": 7, "missing_indicators": ["reports to supervisor"]}]
        (security,) = self._plan(role_code="security_guard", breakdown=breakdown, risks=risks, evidence=evidence)
        self.assertEqual(security["training_area"], "Integrity and professional conduct training for security staff")
        # General applies only where a group has no wording (driver: no Hygiene wording).
        from api.reports import training_recommendations as training

        self.assertEqual(training.training_area("HYGIENE", "driver"), "Hygiene and cleanliness standards training")

    # Final adjustment 3 (29 Nov 2026): Household has its own Behavioral wording.
    def test_household_behavioral_wording_is_specific_to_domestic_workers(self):
        breakdown = [self._row("behavior_integrity", "Behavior Integrity", "BELOW_THRESHOLD", "5/20 (25.0%)", 25.0)]
        risks = self._risks(integrity_risk="High")
        evidence = [{"competency_code": "behavior_integrity", "question_order": 7, "missing_indicators": ["reports to supervisor"]}]
        (card,) = self._plan(role_code="domestic_worker", breakdown=breakdown, risks=risks, evidence=evidence)
        self.assertEqual(
            card["training_area"],
            "Professional conduct training for domestic workers (honesty and trustworthiness, respect for the "
            "family's privacy and property, and following household rules and instructions)",
        )
        self.assertIn("the professional conduct standards for domestic workers", card["rationale"])
        with patch(
            "api.translation.services.TranslationService.translate_indicator_phrase",
            side_effect=lambda phrase: {"reports to supervisor": "إبلاغ صاحب العمل"}.get(phrase, phrase),
        ):
            (card_ar,) = self._plan(
                role_code="domestic_worker", breakdown=breakdown, risks=risks, evidence=evidence, language="ar",
            )
        self.assertTrue(card_ar["training_area"].startswith("تدريب على السلوك المهني للعاملة المنزلية"))
        self.assertIn("معايير السلوك المهني للعاملة المنزلية", card_ar["rationale"])
        for key in ("training_area", "rationale", "evidence", "gap"):
            self.assertIsNone(re.search(r"[A-Za-z]", str(card_ar[key])), key)

    # Final adjustment 2: approved Arabic role term.
    def test_domestic_worker_arabic_role_name(self):
        from api.evaluations.certificate_services import ROLE_NAME_AR

        self.assertEqual(ROLE_NAME_AR["domestic_worker"], "عاملة منزلية")

    # Final adjustment 1: every confirmed gap shows High, Medium or Low priority.
    def test_every_confirmed_gap_has_a_training_priority(self):
        from api.reports import training_recommendations as training

        for level, expected in (("High", "High"), ("Medium", "Medium"), ("Low", "Low"), ("", "Medium"),
                                ("Not Assessed", "Medium")):
            breakdown = [self._row("practical_tasks", "Practical Tasks", "BELOW_THRESHOLD", "9/20 (45.0%)", 45.0)]
            risks = self._risks(practical_tasks_risk=level)
            (card,) = self._plan(breakdown=breakdown, risks=risks, evidence=[])
            self.assertFalse(card["critical"])
            self.assertEqual(card["priority"], expected, level)
            self.assertEqual(card["priority_display"], expected)
            (card_ar,) = self._plan(breakdown=breakdown, risks=risks, evidence=[], language="ar")
            self.assertEqual(card_ar["priority_display"], training.priority_display(expected, "ar"))
        self.assertEqual(training.training_priority(critical=True, risk_level="Low"), "High")

    def test_low_priority_card_renders_a_priority_label(self):
        from django.template.loader import render_to_string

        breakdown = [self._row("practical_tasks", "Practical Tasks", "BELOW_THRESHOLD", "9/20 (45.0%)", 45.0)]
        for language, template, label in (
            ("en", "reports/_improvement_plan_card.html", "Low Priority"),
            ("ar", "reports/_improvement_plan_card_ar.html", "أولوية منخفضة"),
        ):
            (card,) = self._plan(breakdown=breakdown, risks=self._risks(practical_tasks_risk="Low"), evidence=[],
                                 language=language)
            html = render_to_string(template, {"item": card})
            self.assertIn(label, html)
            self.assertNotIn("&#10003;", html)

    # Final adjustment 2: an Arabic report never falls back to English
    # evidence when the translation service cannot translate a phrase.
    def test_arabic_evidence_never_falls_back_to_english(self):
        with patch(
            "api.translation.services.TranslationService.translate_indicator_phrase",
            side_effect=lambda phrase: phrase,  # translation unavailable
        ):
            (card,) = self._plan(language="ar")
            critical_risks = self._risks(safety_risk="High")
            (critical,) = self._plan(
                language="ar", breakdown=self._breakdown(safety="PASS"), risks=critical_risks,
                critical_failures=[{"competency_code": "safety_awareness", "competency_name": "Safety Awareness"}],
                evidence=self._evidence(critical_failure=True, critical_indicators_detected=["leaves child alone"]),
            )
            finding = EvaluationReportService._employer_evidence_finding(
                {"missing_indicators": ["keep child away from pool"], "matched_indicators": ["checks the gate"]},
                language="ar",
            )
            explanation_only = EvaluationReportService._employer_evidence_finding(
                {"explanation": "مؤشرات إخفاق حرج مرصودة: leaves child alone."}, language="ar",
            )
        self.assertEqual(card["evidence"], ["السؤال 4: لم تتضمن الإجابة بعض النقاط المتوقعة."])
        self.assertEqual(
            critical["evidence"],
            ["السؤال 4: لم يُستوفَ متطلب أساسي في هذه الإجابة.", "السؤال 4: لم تتضمن الإجابة بعض النقاط المتوقعة."],
        )
        for item in (card, critical):
            for key in ("gap", "rationale", "evidence", "training_area", "reassessment"):
                self.assertIsNone(re.search(r"[A-Za-z]", str(item[key])), key)
        self.assertIsNone(re.search(r"[A-Za-z]", finding))
        self.assertIsNone(re.search(r"[A-Za-z]", explanation_only))

    def test_partially_translated_evidence_keeps_only_arabic(self):
        with patch(
            "api.translation.services.TranslationService.translate_indicator_phrase",
            side_effect=lambda phrase: {"keep child away from pool": "إبعاد الطفل عن المسبح"}.get(phrase, phrase),
        ):
            (card,) = self._plan(language="ar", evidence=self._evidence(
                missing_indicators=["keep child away from pool", "lock the gate"],
            ))
        self.assertEqual(
            card["evidence"], ["السؤال 4: لم تتضمن الإجابة النقاط المتوقعة التالية: «إبعاد الطفل عن المسبح» وغيرها."],
        )

    def test_every_measured_gap_gets_a_card_unless_not_applicable(self):
        # Manager's requirement (30 Nov 2026): no confirmed gap is left
        # without a recommendation. Only a competency the session's role
        # profile marks Not Applicable is left out.
        breakdown = [self._row("hygiene", "Hygiene", "BELOW_THRESHOLD", "3/10 (30.0%)", 30.0)]
        risks = self._risks(hygiene_risk="High")
        for role_code in ("child_caregiver", "domestic_worker", "restaurant_staff"):
            (card,) = self._plan(role_code=role_code, breakdown=breakdown, risks=risks, evidence=[])
            self.assertEqual(card["dimension"], "HYGIENE")
            self.assertTrue(card["training_area"])

        session = SimpleNamespace(role_code="security_guard")
        with patch.object(EvaluationReportService, "_role_profile_dimensions",
                          return_value={"SAFETY", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL"}):
            plan = EvaluationReportService._build_improvement_plan(
                readiness_indicator={"code": "PARTIALLY_READY"}, competency_breakdown=breakdown,
                risk_indicators=risks, critical_failures=[], role_code="security_guard",
                response_evidence_summary=[], session=session,
            )
        self.assertEqual(plan, [])

    def test_arabic_report_translates_evaluator_notes_and_labels_them(self):
        note = "Misses cross-contamination controls."
        with patch("api.translation.services.TranslationService.translate",
                   return_value={"translated_text": "يغفل ضوابط منع انتقال التلوث."}) as translate:
            render = EvaluationReportService._evaluator_note_renderer("ar")
            self.assertEqual(
                render(note), f"يغفل ضوابط منع انتقال التلوث. {EvaluationReportService.EVALUATOR_NOTE_TRANSLATED_AR}",
            )
            render(note)
            self.assertEqual(translate.call_count, 1)  # each note is translated once
            self.assertEqual(render("ملاحظة مكتوبة بالعربية"), "ملاحظة مكتوبة بالعربية")
        # No translation available: the original is labelled, never passed off as Arabic.
        with patch("api.translation.services.TranslationService.translate", side_effect=RuntimeError("down")):
            self.assertEqual(
                EvaluationReportService._evaluator_note_renderer("ar")(note),
                f"{EvaluationReportService.EVALUATOR_NOTE_ORIGINAL_AR} {note}",
            )
        # English reports keep the note exactly as written.
        self.assertEqual(EvaluationReportService._evaluator_note_renderer("en")(note), note)

    def test_every_applicable_combination_has_role_specific_wording(self):
        # Coverage review, 30 Nov 2026: every competency a GOV2.0 role
        # profile assesses has role-specific wording in both languages.
        import json
        from pathlib import Path
        from api.reports import training_recommendations as training

        bank = json.loads(
            (Path(__file__).resolve().parents[1] / "interviews/fixtures/question_bank/governance_v2_0.json")
            .read_text(encoding="utf-8")
        )
        codes = {"safety_awareness": training.SAFETY, "hygiene_standards": training.HYGIENE,
                 "communication_ability": training.COMMUNICATION, "task_execution": training.PRACTICAL_TASKS,
                 "behavior_integrity": training.BEHAVIORAL}
        for profile in bank["role_profiles"]:
            role = bank["role_code_map"][profile["role"]]
            group = training.role_group(role)
            for code, level in profile["criticality"].items():
                if level == "N/A":
                    continue
                self.assertIn(codes[code], training.ROLE_GROUP_TRAINING_AREAS[group], f"{role} {code}")
                self.assertIn(codes[code], training.ROLE_GROUP_TRAINING_FOCUS[group], f"{role} {code}")

    def test_household_hygiene_and_communication_have_role_specific_wording(self):
        from api.reports import training_recommendations as training

        for dimension in (training.HYGIENE, training.COMMUNICATION):
            for language in ("en", "ar"):
                area = training.training_area(dimension, "domestic_worker", language)
                self.assertNotEqual(area, training._pick(training.DEFAULT_TRAINING_AREAS[dimension], language))

    def test_all_21_roles_map_to_the_11_role_groups(self):
        from api.evaluations.certificate_services import REQUIRED_DIMENSIONS_BY_ROLE
        from api.reports import training_recommendations as training

        self.assertEqual(set(training.ROLE_GROUPS), set(REQUIRED_DIMENSIONS_BY_ROLE))
        # 21 live roles plus Cooking (Household), which joins "household".
        self.assertEqual(len(training.ROLE_GROUPS), 22)
        self.assertEqual(len(set(training.ROLE_GROUPS.values())), 11)
        self.assertEqual(set(training.ROLE_GROUP_TRAINING_AREAS), set(training.ROLE_GROUPS.values()))
        self.assertEqual(set(training.ROLE_GROUP_TRAINING_FOCUS), set(training.ROLE_GROUPS.values()))
        for group, areas in training.ROLE_GROUP_TRAINING_AREAS.items():
            self.assertEqual(set(areas), set(training.ROLE_GROUP_TRAINING_FOCUS[group]), group)
        for role_code in REQUIRED_DIMENSIONS_BY_ROLE:
            for dimension in training.DEFAULT_TRAINING_AREAS:
                for language in ("en", "ar"):
                    self.assertTrue(training.training_area(dimension, role_code, language))
                    self.assertTrue(training.training_focus(dimension, role_code, language))

    # Case 7 - Arabic: every fixed and dynamic line is Arabic.
    def test_arabic_card(self):
        with patch(
            "api.translation.services.TranslationService.translate_indicator_phrase",
            side_effect=lambda phrase: {"keep child away from pool": "إبعاد الطفل عن المسبح"}.get(phrase, phrase),
        ):
            (card,) = self._plan(language="ar")
        self.assertTrue(card["gap"].endswith(": جاءت نتيجة تقييم المرشح دون المستوى المتوقع لهذه الوظيفة."))
        self.assertEqual(card["evidence"], ["السؤال 4: لم تتضمن الإجابة النقاط المتوقعة التالية: «إبعاد الطفل عن المسبح»."])
        self.assertEqual(card["risk_level_display"], "مرتفع")
        self.assertEqual(card["priority_display"], "مرتفعة")
        self.assertEqual(
            card["training_area"],
            "تدريب متخصص على سلامة الأطفال (الإشراف، ومخاطر المنزل، والإسعافات الأولية للأطفال)",
        )
        self.assertTrue(card["rationale"].startswith("تهدف هذه التوصية إلى معالجة الفجوة المحددة، وهي: "))
        self.assertTrue(card["reassessment"].startswith("إعادة تقييم "))
        self.assertEqual(card["status_display"], "موصى به – لم يُنفَّذ بعد")
        for key in ("gap", "rationale", "reassessment", "status_display", "training_area", "risk_level_display",
                    "priority_display", "evidence"):
            self.assertIsNone(re.search(r"[A-Za-z]", str(card[key])), key)

    # Case 8 - healthcare and care roles carry the safeguard notice.
    def test_care_notice_only_for_care_role_groups(self):
        from api.reports import training_recommendations as training

        for role_code in ("child_caregiver", "elderly_caregiver", "special_needs_caregiver", "nursing_assistant"):
            self.assertTrue(training.care_notice(role_code, "en").startswith(
                "These recommendations identify suggested development areas only."
            ))
            self.assertTrue(training.care_notice(role_code, "ar"))
        for role_code in ("driver", "security_guard", "farm_worker"):
            self.assertEqual(training.care_notice(role_code, "en"), "")
        medication = training.training_area("PRACTICAL_TASKS", "elderly_medical_support", "en")
        self.assertIn("supporting medication routines in accordance with care plans", medication)

    # Case 10 - no confirmed gap: no recommendations at all.
    def test_no_confirmed_gap_means_no_recommendations(self):
        breakdown = self._breakdown(safety="PASS")
        risks = self._risks(safety_risk="Medium")  # risk level alone is not a confirmed gap
        self.assertEqual(self._plan(breakdown=breakdown, risks=risks, evidence=[]), [])
        self.assertEqual(self._plan(readiness="READY", breakdown=breakdown, risks=risks, evidence=[]), [])

    def test_confirmed_gap_gets_its_card_whatever_the_readiness(self):
        """Management review, 10 Dec 2026: a confirmed gap is never hidden
        behind "No Improvement Plan Required" (e.g. a Ready result scored
        before OUT-07)."""
        plan = self._plan(readiness="READY")
        self.assertEqual([item["dimension"] for item in plan], ["SAFETY"])
        self.assertTrue(plan[0]["training_area"])

    def test_no_wording_claims_training_completed_or_skills_improved(self):
        for language in ("en", "ar"):
            for item in self._plan(language=language):
                text = " ".join(str(value) for value in item.values()).lower()
                for phrase in ("has completed", "completed training", "has improved", "now ready", "certified"):
                    self.assertNotIn(phrase, text)
        self.assertEqual(
            training_note("en"),
            "These recommendations are based only on the results of this assessment. They do not mean that any "
            "training has been completed or that the candidate's skills have changed. Any improvement can only "
            "be confirmed through a new assessment after training.",
        )


def training_note(language):
    from api.reports import training_recommendations as training

    return training.plan_note(language)


def training_limits_note(language):
    from api.reports import training_recommendations as training

    return training.evidence_limits_note(language)


class GapSpecificTrainingTests(TestCase):
    """Management review, 12 Dec 2026: every confirmed gap's training is
    built from the exact question(s) that fell short - that question's
    task and approved procedure (bank Must Include) - not from a generic
    competency module (Driver refuelling, Housekeeper floor mopping)."""

    REFUEL_EN = ["Stop engine", "No smoking/ignition", "Use correct fuel", "Follow station/site procedure",
                 "Avoid overfill/spill", "Secure cap", "Report spill"]
    REFUEL_AR = ["إيقاف المحرك", "عدم التدخين أو وجود مصدر اشتعال", "استخدام الوقود الصحيح",
                 "اتباع إجراءات المحطة أو الموقع", "تجنب الملء الزائد أو الانسكاب", "إحكام غطاء الخزان",
                 "الإبلاغ عن الانسكاب"]

    def _template(self, *, code, role_code, language, text, steps):
        return QuestionTemplate.objects.create(
            role_name="Driver", role_code=role_code, question_code=code, question_version="1.0",
            question_status=QuestionLifecycleStatus.ACTIVE, domain="Practical", skill_tag="task_execution",
            skill="Practical Task Execution", sequence_number=1, difficulty=QuestionDifficulty.MEDIUM,
            question_text=text, question_type="task", question_format="SCENARIO", language=language,
            scoring_type="0/3/5", difficulty_score=2, estimated_time_seconds=60, expected_answer_type="multi_step",
            evaluation_tier=InterviewEvaluationTier.SCREENING, rubric_version="v2.0",
            question_set_version="GOV2.0-RC1", critical_question=True, expected_steps=steps,
        )

    def setUp(self):
        self._template(code="DRV-TSK-014", role_code="driver", language="EN",
                       text="Describe how you would refuel a vehicle safely and correctly.", steps=self.REFUEL_EN)
        self._template(code="DRV-TSK-014", role_code="driver", language="AR",
                       text="اشرح كيف يمكنك تزويد المركبة بالوقود بأمان وبشكل صحيح.", steps=self.REFUEL_AR)
        self.session = SimpleNamespace(role_code="driver", question_set_version="GOV2.0-RC1")

    def _row(self, *, order=1, score=0, missing=None, code="DRV-TSK-014", critical_failure=False):
        return {
            "question_order": order, "question_code": code, "competency_code": "task_execution",
            "competency_name": "Practical Task Execution", "score": score, "max_score": 5,
            "question_text": "Describe how you would refuel a vehicle safely and correctly.",
            "missing_indicators": [p.lower() for p in self.REFUEL_EN] if missing is None else missing,
            "matched_indicators": [], "critical_failure": critical_failure, "critical_indicators_detected": [],
        }

    def _targeted(self, rows, language="en", critical=True):
        return EvaluationReportService._targeted_training(
            risk_key="practical_tasks_risk", response_evidence_summary=rows, session=self.session,
            card_priority="High", critical_competency=critical, language=language,
        )

    def test_zero_scored_refuelling_answer_gets_refuelling_training(self):
        (item,) = self._targeted([self._row()])
        self.assertEqual(item["question_code"], "DRV-TSK-014")
        self.assertEqual(item["task"], "Describe how you would refuel a vehicle safely and correctly.")
        self.assertEqual([c["point"] for c in item["covers"]], self.REFUEL_EN)
        self.assertTrue(all(c["demonstrated"] is False for c in item["covers"]))
        self.assertEqual(item["priority"], "High")
        for point in self.REFUEL_EN:
            self.assertIn(point, item["summary"])
        self.assertEqual(item["outcome"], "The answer included none of the approved procedure steps.")

    def test_answers_that_met_the_standard_get_no_training(self):
        self.assertEqual(self._targeted([self._row(score=5, missing=[])]), [])

    def test_partial_answer_marks_exactly_the_missed_points(self):
        (item,) = self._targeted([self._row(score=3, missing=["secure cap"])], critical=False)
        marked = [c["point"] for c in item["covers"] if c["demonstrated"] is False]
        self.assertEqual(marked, ["Secure cap"])
        self.assertEqual(item["priority"], "High")  # the card's priority (Critical competency gap)
        self.assertEqual(item["outcome"], "Not demonstrated in the answer: Secure cap.")

    def test_arabic_report_uses_the_arabic_bank_task_and_points(self):
        (item,) = self._targeted([self._row(score=3, missing=["secure cap"])], language="ar")
        self.assertEqual(item["task"], "اشرح كيف يمكنك تزويد المركبة بالوقود بأمان وبشكل صحيح.")
        self.assertEqual([c["point"] for c in item["covers"] if c["demonstrated"] is False], ["إحكام غطاء الخزان"])
        self.assertIn("السؤال 1", item["title"])

    def test_arabic_points_are_not_guessed_when_lists_differ(self):
        QuestionTemplate.objects.filter(language="AR").update(expected_steps=self.REFUEL_AR[:5])
        (item,) = self._targeted([self._row(score=3, missing=["secure cap"])], language="ar")
        self.assertTrue(all(c["demonstrated"] is None for c in item["covers"]))
        self.assertIn("انظر دليل التقييم", item["outcome"])

    def test_plan_card_names_the_task_and_keeps_generic_module_only_as_broader(self):
        risks = {key: {"level": "Low", "evidence": [], "risk_score": 20} for key in (
            "safety_risk", "hygiene_risk", "communication_risk", "practical_tasks_risk", "integrity_risk")}
        risks["practical_tasks_risk"] = {"level": "High", "evidence": [], "risk_score": 67}
        with patch.object(EvaluationReportService, "_plan_dimensions", return_value=None):
            (card,) = EvaluationReportService._build_improvement_plan(
                readiness_indicator={"code": "PARTIALLY_READY"},
                competency_breakdown=[{"competency_code": "task_execution", "competency_name": "Practical Task Execution",
                                       "status": "MEETS_THRESHOLD", "assessment_status": "MEETS_THRESHOLD",
                                       "score_display": "10.0/15.0 (66.67%)"}],
                risk_indicators=risks, critical_failures=[], language="en", role_code="driver",
                response_evidence_summary=[self._row()], session=self.session,
                zero_scored_critical=[{"competency_code": "task_execution", "question_order": 1}],
            )
        self.assertIn("refuel a vehicle safely and correctly", card["training_area"])
        self.assertIn("Stop engine; No smoking/ignition; Use correct fuel", card["training_area"])
        self.assertNotIn("route planning", card["training_area"])
        self.assertIn("route planning", card["related_training_area"])
        self.assertEqual(card["priority"], "High")
        self.assertIn("Question 1", card["rationale"])
        # Every missed point is in the evidence, not only the first four.
        self.assertIn('"report spill"', card["evidence"][0])

    def test_without_bank_record_the_scoring_points_are_the_procedure(self):
        (item,) = EvaluationReportService._targeted_training(
            risk_key="practical_tasks_risk", response_evidence_summary=[self._row(code="")], session=None,
            card_priority="Medium", critical_competency=False, language="en",
        )
        self.assertEqual(len(item["covers"]), 7)

    def test_top_risks_name_the_task_and_strengths_are_scoped(self):
        card = {"competency": "Practical Task Execution", "priority": "High", "priority_display": "High",
                "targeted_training": [{"question_order": 1,
                                       "task": "Describe how you would refuel a vehicle safely and correctly."}]}
        risks, note = EvaluationReportService._gap_specific_risks(
            improvement_plan=[card], top_strengths=["Strong safety awareness"],
            top_risks=["Readiness gap identified in practical task execution"],
        )
        self.assertEqual(risks, [
            "Practical Task Execution – confirmed gap (High priority): Question 1: "
            "“Describe how you would refuel a vehicle safely and correctly.”"
        ])
        self.assertIn("applies only to the competency it names", note)
        self.assertIn("Practical Task Execution", note)

    def test_arabic_report_never_quotes_an_english_question(self):
        QuestionTemplate.objects.filter(language="AR").delete()
        (item,) = EvaluationReportService._targeted_training(
            risk_key="practical_tasks_risk", response_evidence_summary=[self._row()],
            session=SimpleNamespace(role_code="driver", question_set_version="GOV2.0-RC1"),
            card_priority="High", critical_competency=True, language="ar",
        )
        self.assertEqual(item["task"], "")
        self.assertIsNone(re.search(r"[A-Za-z]", item["title"] + item["summary"] + item["outcome"]))


class DurationAndReliabilityDisplayTests(TestCase):
    """Management review, 12 Dec 2026, points 4 and 5."""

    def _session(self, seconds):
        start = timezone.now()
        return SimpleNamespace(started_at=start, ended_at=start + datetime.timedelta(seconds=seconds),
                               package_session_config=None, config=SimpleNamespace(duration_minutes=30))

    def test_duration_is_shown_to_the_second_with_time_per_answer(self):
        self.assertEqual(
            EvaluationReportService._duration_display(self._session(70), answered=7),
            "1 min 10 s (7 answers, about 10 s per answer)",
        )
        self.assertEqual(EvaluationReportService._duration_display(self._session(45), answered=0), "45 s")

    def test_a_content_note_on_a_typed_answer_does_not_lower_reliability(self):
        summary = SimpleNamespace(total_response_count=7, evaluated_response_count=7)
        evidence = [{"candidate_response_id": "r1", "question_order": 1, "traceability": {}}]
        flags = [{"flag_type": "transcript_issue", "candidate_response_id": "r1",
                  "message": "Candidate did not articulate any steps for refueling safely."}]
        level, factors = EvaluationReportService._derive_evaluation_reliability(
            session=None, summary=summary, human_review_flags=flags, response_evidence_summary=evidence,
        )
        self.assertEqual(level, "High")
        self.assertIn("Typed answers; no audio captured", factors)

    def test_an_interpretation_concern_lowers_reliability_and_names_the_question(self):
        summary = SimpleNamespace(total_response_count=7, evaluated_response_count=7)
        evidence = [{"candidate_response_id": "r3", "question_order": 3, "traceability": {}}]
        flags = [{"flag_type": "low_confidence_interpretation", "candidate_response_id": "r3"}]
        level, factors = EvaluationReportService._derive_evaluation_reliability(
            session=None, summary=summary, human_review_flags=flags, response_evidence_summary=evidence,
        )
        self.assertEqual(level, "Medium")
        self.assertIn("Some answers could not be interpreted with full confidence (Question 3)", factors)
