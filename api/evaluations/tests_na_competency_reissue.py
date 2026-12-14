"""Full-system review (Dec 2026) fixes on the evaluator-led path.

SCH-02: a competency the role profile marks Not Applicable (Hygiene for a
Driver) is not rated, not averaged, and not shown as a score or a gap.
CER-04: a re-issued certificate gets a new QR verification id; the earlier
one verifies as Superseded.
"""
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from api.accounts.models import Company, CompanyEmployerProfile, User
from api.candidates.models import Candidate
from api.contracts.models import Agreement
from api.core.constants import AgreementMethod, AgreementType, EvaluationType, InterviewEvaluationTier, Roles
from api.evaluations.certificate_services import _readiness_gaps, certificate_eligibility, generate_certificate
from api.evaluations.evaluator_rating_services import (
    evaluator_outcome, not_applicable_score_fields, submit_evaluator_rating,
)
from api.evaluations.models import Evaluation, EvaluatorRating, RetiredCertificateVerification
from api.evaluations.serializers import EvaluatorRatingSerializer, EvaluatorRatingWriteSerializer
from api.interviews.models import InterviewConfiguration
from api.sessions.models import InterviewSession

VERSION = "GOV2.0-RC1"
ALL_NOTES = {key: "Observed in the interview." for key in
             ("safety_awareness", "hygiene", "communication", "task_execution", "behavior_integrity")}


class ScheduledNotApplicableAndReissueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("import_governance_question_bank", verbosity=0)
        call_command("load_indicator_registry", verbosity=0)
        call_command("import_question_bank_draft", verbosity=0)
        call_command("activate_question_bank_version", VERSION, verbosity=0)
        cls.owner = User.objects.create_user(email="na-owner@example.com", password="x", first_name="N", last_name="A",
                                             role=Roles.B2B, is_verified=True)
        cls.company = Company.objects.create(name="NA Co", registration_number="NA-1", company_size="11-50",
                                             phone_number="+1", country="X", city="Y", admin_user=cls.owner)
        CompanyEmployerProfile.objects.create(user=cls.owner, company_name=cls.company.name, company=cls.company,
                                              company_registration_number="NA-1", company_size="11-50")
        cls.admin = User.objects.create_user(email="na-admin@example.com", password="x", first_name="A",
                                             last_name="D", role=Roles.ADMIN, is_verified=True)

    def setUp(self):
        self.seq = 0

    def _scheduled(self, role_code):
        self.seq += 1
        tier = InterviewEvaluationTier.FULL
        config = InterviewConfiguration.objects.get(role_code=role_code, language="EN", evaluation_tier=tier,
                                                   question_set_version=VERSION)
        cand = Candidate.objects.create(first_name="Na", last_name=f"Test{self.seq}", email=f"na-{self.seq}@example.com",
                                        passport_id=f"NA{self.seq}", job_role="OT", core_skills="", preferred_language="EN",
                                        passport_document="candidates/documents/passport/test.pdf",
                                        created_by=self.owner, company=self.company)
        consent = Agreement.objects.create(user=self.owner, agreement_type=AgreementType.CANDIDATE_CONSENT, version="1",
                                           method=AgreementMethod.CHECKBOX, status="SIGNED", accepted_at=timezone.now())
        session = InterviewSession.objects.create(
            candidate=cand, organization=self.company, config=config, role_name=config.role_name, role_code=role_code,
            ui_language="EN", candidate_language="EN", tts_language_code="en-US", stt_language_code="en-US",
            evaluation_tier=tier, readiness_indicator_enabled=True, certificate_enabled=True, rubric_version=VERSION,
            question_set_version=VERSION, identity_verified=True, candidate_consent_agreement=consent,
            scheduled_start_at=timezone.now() - timezone.timedelta(hours=1),
            status="COMPLETED", ended_at=timezone.now(), expires_at=InterviewSession.build_expiry(30), created_by=self.owner)
        return Evaluation.objects.create(
            session=session, candidate=cand, evaluation_type=EvaluationType.INTERVIEW, status="COMPLETED",
            scheduled_date=timezone.now(), duration_minutes=45, created_by=self.owner, company=self.company,
            evaluation_tier=tier, readiness_indicator_enabled=True, certificate_enabled=True)

    def _write(self, evaluation, data):
        return EvaluatorRatingWriteSerializer(data=data, context={
            "not_applicable": not_applicable_score_fields(evaluation.session),
        })

    # SCH-02 -------------------------------------------------------------

    def test_driver_hygiene_is_not_applicable_but_housekeeper_hygiene_is(self):
        self.assertEqual(not_applicable_score_fields(self._scheduled("driver").session), frozenset({"hygiene"}))
        self.assertEqual(not_applicable_score_fields(self._scheduled("domestic_worker").session), frozenset())

    def test_driver_scorecard_needs_no_hygiene_and_ignores_one_sent(self):
        evaluation = self._scheduled("driver")
        without = self._write(evaluation, {"safety_awareness": 70, "communication": 70, "task_execution": 70,
                                           "behavior_integrity": 70})
        self.assertTrue(without.is_valid(), without.errors)
        self.assertIsNone(without.validated_data["hygiene"])

        sent = self._write(evaluation, {"safety_awareness": 70, "hygiene": 0, "communication": 70,
                                        "task_execution": 70, "behavior_integrity": 70, "competency_notes": ALL_NOTES})
        self.assertTrue(sent.is_valid(), sent.errors)
        rating, _ = submit_evaluator_rating(evaluation, ratings=sent.validated_data, actor=self.owner)
        rating.refresh_from_db()
        self.assertIsNone(rating.hygiene)
        self.assertNotIn("hygiene", rating.competency_notes)

    def test_housekeeper_scorecard_still_requires_hygiene(self):
        evaluation = self._scheduled("domestic_worker")
        serializer = self._write(evaluation, {"safety_awareness": 70, "communication": 70, "task_execution": 70,
                                              "behavior_integrity": 70})
        self.assertFalse(serializer.is_valid())
        self.assertIn("hygiene", serializer.errors)

    def test_driver_outcome_report_and_certificate_leave_hygiene_out(self):
        # The review case: others at 70 used to give Partially Ready (52.5)
        # with Hygiene 0; Hygiene now does not count at all.
        evaluation = self._scheduled("driver")
        submit_evaluator_rating(evaluation, ratings={
            "safety_awareness": 70, "hygiene": None, "communication": 70, "task_execution": 70,
            "behavior_integrity": 70, "competency_notes": ALL_NOTES}, actor=self.owner)
        evaluation.refresh_from_db()
        self.assertEqual(evaluation.score, Decimal("70.00"))
        self.assertEqual(evaluation.readiness_status, "READY")
        self.assertEqual(certificate_eligibility(evaluation, None), (True, "READY"))

        payload = evaluation.reports.get(report_status="ACTIVE").report_payload
        hygiene = next(item for item in payload["competency_breakdown"] if item["competency_code"] == "HYGIENE")
        self.assertTrue(hygiene["not_applicable"])
        self.assertEqual(hygiene["score_display"], "N/A")
        coverage = {item["label"]: item for item in payload["assessment_context"]["assessment_coverage"]}
        self.assertTrue(coverage["Hygiene & Standards"]["not_applicable"])
        self.assertEqual(payload["assessment_context"]["competencies_required_count"], 4)
        self.assertNotIn("hygiene_risk", payload["risk_indicators"])
        self.assertFalse(any("Hygiene" in str(item.get("competency")) for item in payload["improvement_plan"]))
        self.assertIsNone(payload["evaluator_rating"]["hygiene"])

    def test_older_driver_rating_with_a_stored_hygiene_value_ignores_it(self):
        # Production holds Driver ratings entered before this fix (Hygiene 75
        # on each); a stored value must not count, show or become a gap.
        evaluation = self._scheduled("driver")
        rating = EvaluatorRating.objects.create(evaluation=evaluation, safety_awareness=50, hygiene=10,
                                                communication=50, task_execution=50, behavior_integrity=50,
                                                rated_by=self.owner)
        evaluation.refresh_from_db()
        self.assertEqual(evaluator_outcome(evaluation), (Decimal("50.00"), "PARTIALLY_READY"))
        gaps = _readiness_gaps(evaluation, None, "en")
        self.assertNotIn("Hygiene & Standards", gaps)
        self.assertIn("Safety Awareness", gaps)
        data = EvaluatorRatingSerializer(rating).data
        self.assertIsNone(data["hygiene"])
        self.assertEqual(data["not_applicable_fields"], ["hygiene"])
        self.assertEqual(data["overall_score"], 50.0)

    def test_correction_through_the_api_without_hygiene_for_a_driver(self):
        evaluation = self._scheduled("driver")
        submit_evaluator_rating(evaluation, ratings={
            "safety_awareness": 50, "hygiene": None, "communication": 50, "task_execution": 50,
            "behavior_integrity": 50, "competency_notes": ALL_NOTES}, actor=self.owner)
        client = APIClient()
        client.force_authenticate(self.admin)
        response = client.post(
            f"/api/v1/evaluations/evaluations/{evaluation.public_id}/evaluator-rating/correct",
            {"safety_awareness": 80, "communication": 80, "task_execution": 80, "behavior_integrity": 80,
             "reason": "Scores entered on the wrong scale."},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        evaluation.refresh_from_db()
        self.assertEqual((evaluation.score, evaluation.readiness_status), (Decimal("80.00"), "READY"))

    # CER-04 -------------------------------------------------------------

    def test_reissued_certificate_gets_a_new_qr_and_the_old_one_reads_superseded(self):
        evaluation = self._scheduled("domestic_worker")
        submit_evaluator_rating(evaluation, ratings={
            "safety_awareness": 50, "hygiene": 50, "communication": 50, "task_execution": 50,
            "behavior_integrity": 50, "competency_notes": ALL_NOTES}, actor=self.owner)
        evaluation.refresh_from_db()
        first = evaluation.certificate
        old_id, old_hash = first.verification_id, first.pdf_hash

        reissued = generate_certificate(evaluation, None)
        self.assertEqual(reissued.certificate_id, first.certificate_id)
        self.assertNotEqual(reissued.verification_id, old_id)
        retired = RetiredCertificateVerification.objects.get(verification_id=old_id)
        self.assertEqual(retired.pdf_hash, old_hash)

        client = APIClient()
        old = client.get(f"/api/v1/evaluations/certificates/verify/{old_id}")
        self.assertEqual(old.status_code, 200)
        self.assertEqual(old.data["status"], "SUPERSEDED")
        self.assertEqual(old.data["pdf_hash"], old_hash)
        self.assertIsNotNone(old.data["replaced_at"])
        new = client.get(f"/api/v1/evaluations/certificates/verify/{reissued.verification_id}")
        self.assertEqual(new.data["status"], "VALID")
        self.assertEqual(new.data["pdf_hash"], reissued.pdf_hash)

    def test_template_only_reissue_keeps_the_qr(self):
        # regenerate_certificate (layout refresh of an unchanged result).
        evaluation = self._scheduled("domestic_worker")
        submit_evaluator_rating(evaluation, ratings={
            "safety_awareness": 80, "hygiene": 80, "communication": 80, "task_execution": 80,
            "behavior_integrity": 80, "competency_notes": ALL_NOTES}, actor=self.owner)
        evaluation.refresh_from_db()
        old_id = evaluation.certificate.verification_id
        call_command("regenerate_certificate", evaluation.certificate.certificate_id, verbosity=0)
        evaluation.certificate.refresh_from_db()
        self.assertEqual(evaluation.certificate.verification_id, old_id)
        self.assertFalse(RetiredCertificateVerification.objects.filter(verification_id=old_id).exists())
        response = APIClient().get(f"/api/v1/evaluations/certificates/verify/{old_id}")
        self.assertEqual(response.data["status"], "VALID")

    def test_first_issue_retires_nothing(self):
        evaluation = self._scheduled("domestic_worker")
        submit_evaluator_rating(evaluation, ratings={
            "safety_awareness": 80, "hygiene": 80, "communication": 80, "task_execution": 80,
            "behavior_integrity": 80, "competency_notes": ALL_NOTES}, actor=self.owner)
        self.assertFalse(RetiredCertificateVerification.objects.filter(
            certificate__evaluation=evaluation).exists())
