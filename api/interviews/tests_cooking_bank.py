"""Cooking (Household) bank COOK1.0 (C3, 8 Dec 2026).

The bank is built from the SME review workbook by
scripts/question_bank/cooking/build_cook_package.py and stays INACTIVE: the
committed package is a pre-review build for staging tests, and activation
refuses any bank without a recorded SME and bilingual sign-off.
"""
import json
import random
import re
from collections import Counter
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from api.accounts.models import Company, CompanyEmployerProfile, User
from api.candidates.models import Candidate
from api.contracts.models import Agreement
from api.core.constants import (
    AgreementMethod, AgreementType, EvaluationType, InterviewEvaluationTier, ReadinessStatus, Roles,
)
from api.evaluations import rubric_specs
from api.evaluations.models import Evaluation, ScoringRuleSet
from api.evaluations.scoring_services import Week6ScoringService
from api.evaluations.tests_launch_safeguards import Extractor
from api.interviews.management.commands.import_question_bank_draft import Command as DraftImport
from api.interviews.models import InterviewConfiguration, InterviewRubric, QuestionBankVersion, RolePackageCoverage
from api.interviews.question_allocation import (
    FULL, SCREENING, QuestionCandidate, critical_competencies, select_questions,
)
from api.multi_role.services import available_roles
from api.questions.models import QuestionTemplate
from api.reports import training_recommendations as training
from api.sessions.models import CandidateResponse, InterviewSession
from api.sessions.services import QuestionGenerationService
from api.translation.services import AIProcessingOrchestrationService, ResponseInterpretationService

BANK = Path(__file__).resolve().parent / "fixtures" / "question_bank"
PACKAGE_PATH = BANK / "cooking_v1_0.json"
PACKAGE = json.loads(PACKAGE_PATH.read_text(encoding="utf-8"))
VERSION = "COOK1.0"
ROLE = "domestic_worker_cooking"
PROFILE = PACKAGE["role_profiles"][0]
# Second-person feminine forms the handoff used (not nouns such as تسخين).
FEMININE = re.compile(r"(?:متأكدة|استخدمتِ|كنتِ|تعرفين|تفهمين|تشمين|تشمّين|تريدين|تحتاجين|تستطيعين|تجدين|تلاحظين)")


def _pool(language="EN"):
    return [QuestionCandidate.from_fixture(q, language) for q in PACKAGE["questions"]]


def _select(tier, seed, groups=None, previous=()):
    return select_questions(
        pool=_pool(), allocation=PROFILE["allocation"][tier], critical=critical_competencies(PROFILE), tier=tier,
        role_code=ROLE, language="EN", previous_codes=previous, rng=random.Random(seed),
        exclusion_groups=PROFILE["exclusion_groups"] if groups is None else groups,
    )


class CookingPackageTests(SimpleTestCase):
    def test_package_carries_the_management_authorisation(self):
        """Management instruction, 10 Dec 2026: activate Cooking without the
        SME and bilingual review. The package records that authorisation as
        its sign-off; the content is the reviewed C1 proposals."""
        self.assertEqual(PACKAGE["version"], VERSION)
        self.assertTrue(PACKAGE["status"].startswith("DRAFT - AUTHORISED"))
        self.assertTrue(PROFILE["requires_sign_off"])
        self.assertEqual(PROFILE["sign_off"]["type"], "MANAGEMENT_AUTHORISATION")
        self.assertEqual(PROFILE["sign_off"]["authorised_on"], "2026-12-10")
        self.assertEqual({q["review_status"] for q in PACKAGE["questions"]}, {"MGMT_AUTHORISED"})
        self.assertTrue(PROFILE["new_role"])
        DraftImport.validate(PACKAGE)  # the importer accepts it

    def test_questions_match_the_role_profile_and_both_languages(self):
        questions = PACKAGE["questions"]
        self.assertEqual(len(questions), 100)
        self.assertEqual(len({q["question_code"] for q in questions}), 100)
        for q in questions:
            self.assertEqual(q["criticality"], PROFILE["criticality"][q["competency_code"]], q["question_code"])
            en = [p for p in re.split(r";", q["must_include_en"]) if p.strip(" .")]
            ar = [p for p in re.split(r"[;؛]", q["must_include_ar"]) if p.strip(" .")]
            self.assertEqual(len(en), len(ar), q["question_code"])
            self.assertFalse(FEMININE.search(q["question_ar"]), q["question_code"])
            self.assertTrue(q["question_en"].endswith(("?", ".")), q["question_code"])
        # Proposed retags applied; 40 Screening-eligible, as on live roles.
        by_code = {q["question_code"]: q for q in questions}
        self.assertEqual(by_code["COK-BEH-011"]["competency_code"], "hygiene_standards")
        self.assertEqual(sum(q["screening_eligible"] for q in questions), 40)

    def test_every_question_has_a_complete_acceptance_tested_rule(self):
        self.assertTrue(rubric_specs.selection_gate_active(VERSION))
        incomplete = [q["question_code"] for q in PACKAGE["questions"]
                      if not rubric_specs.rule_complete(VERSION, q["question_code"])]
        self.assertEqual(incomplete, [])
        # GOV2.0 scoring is untouched by the second spec file.
        self.assertTrue(rubric_specs.spec_for("GOV2.0-RC1", "HK-SAF-002")[0].startswith("GOV2.0-RC1-rubrics"))

    def test_selection_meets_allocation_and_exclusion_groups_on_every_draw(self):
        groups = [set(g) for g in PROFILE["exclusion_groups"]]
        self.assertEqual(len(groups), 9)
        unguarded_overlaps = 0
        for seed in range(1500):
            for tier, n in ((FULL, 21), (SCREENING, 7)):
                result = _select(tier, seed)
                codes = {q.code for q in result.questions}
                self.assertEqual(len(codes), n)
                self.assertEqual(Counter(q.competency_code for q in result.questions),
                                 Counter({k: v for k, v in PROFILE["allocation"][tier].items() if v}))
                self.assertTrue(critical_competencies(PROFILE) <= {q.competency_code for q in result.questions})
                for group in groups:
                    self.assertLessEqual(len(codes & group), 1, (seed, tier, sorted(codes & group)))
                if tier == SCREENING:
                    self.assertTrue(all(q.screening_eligible for q in result.questions))
            plain = {q.code for q in _select(FULL, seed, groups=()).questions}
            unguarded_overlaps += any(len(plain & g) > 1 for g in groups)
        # Without the groups, near-duplicates would meet in many sessions.
        self.assertGreater(unguarded_overlaps, 100)

    def test_full_retake_is_fresh(self):
        first = _select(FULL, 1)
        retake = _select(FULL, 2, previous=[q.code for q in first.questions])
        self.assertEqual(retake.reused_codes, [])

    def test_training_wording_and_arabic_role_name(self):
        from api.evaluations.certificate_services import ROLE_NAME_AR

        self.assertEqual(training.training_area(training.SAFETY, ROLE),
                         "Kitchen Safety Awareness: Gas, Fire, Electrical Appliances & Burns")
        self.assertIn("نظافة الغذاء", training.training_area(training.HYGIENE, ROLE, "ar"))
        self.assertEqual(training.role_group(ROLE), "household")
        self.assertEqual(ROLE_NAME_AR[ROLE], "الطبخ المنزلي")


class CookingImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.configs_before = list(InterviewConfiguration.objects.order_by("id").values())
        call_command("import_question_bank_draft", str(PACKAGE_PATH), verbosity=0)

    def test_import_is_inactive_and_not_offered(self):
        templates = QuestionTemplate.objects.filter(question_set_version=VERSION)
        self.assertEqual(templates.count(), 200)
        self.assertFalse(templates.filter(is_active=True).exists())
        self.assertFalse(ScoringRuleSet.objects.filter(question_set_version=VERSION, is_active=True).exists())
        self.assertFalse(InterviewRubric.objects.filter(rubric_version=VERSION, is_active=True).exists())
        configs = InterviewConfiguration.objects.filter(role_code=ROLE)
        self.assertEqual(configs.count(), 4)
        self.assertFalse(configs.filter(is_active=True).exists())
        self.assertEqual(QuestionBankVersion.objects.get(version=VERSION).status, QuestionBankVersion.STATUS_DRAFT)
        for language in ("EN", "AR"):
            self.assertNotIn(ROLE, {r["role_code"] for r in available_roles(language)})

    def test_activation_refused_without_sign_off(self):
        # The guard itself: the same bank with no recorded sign-off.
        bank = QuestionBankVersion.objects.get(version=VERSION)
        bank.role_profiles = [{**profile, "sign_off": None} for profile in bank.role_profiles]
        bank.save(update_fields=["role_profiles"])
        with self.assertRaisesMessage(CommandError, "no recorded SME and bilingual sign-off"):
            call_command("activate_question_bank_version", VERSION, verbosity=0)
        self.assertFalse(InterviewConfiguration.objects.filter(role_code=ROLE, is_active=True).exists())
        self.assertFalse(QuestionTemplate.objects.filter(question_set_version=VERSION, is_active=True).exists())

    def test_reimport_never_creates_second_configurations(self):
        call_command("import_question_bank_draft", str(PACKAGE_PATH), verbosity=0)
        self.assertEqual(InterviewConfiguration.objects.filter(role_code=ROLE).count(), 4)


class CookingSignedActivationTests(TestCase):
    """The path after the review: a signed package activates, assessments
    are generated and scored on COOK1.0, and rollback switches it off."""

    @classmethod
    def setUpTestData(cls):
        # The committed package, as authorised by management on 10 Dec 2026.
        call_command("import_question_bank_draft", str(PACKAGE_PATH), verbosity=0)
        RolePackageCoverage.objects.create(role_name="Domestic Worker (Housekeeper)", role_code="domestic_worker",
                                           package_code="growth", package_name="Growth", coverage_level="FULL",
                                           evaluation_tier="FULL", readiness_indicator_enabled=True,
                                           certificate_enabled=True)
        cls.owner = User.objects.create_user(email="cook@example.com", password="x", first_name="C", last_name="K",
                                             role=Roles.B2B, is_verified=True)
        cls.company = Company.objects.create(name="Cook Co", registration_number="CK-1", company_size="11-50",
                                             phone_number="+1", country="X", city="Y", admin_user=cls.owner)
        CompanyEmployerProfile.objects.create(user=cls.owner, company_name=cls.company.name, company=cls.company,
                                              company_registration_number="CK-1", company_size="11-50")

    def _session(self, lang, tier):
        config = InterviewConfiguration.objects.filter(role_code=ROLE, language=lang, evaluation_tier=tier).first()
        consent = Agreement.objects.create(user=self.owner, agreement_type=AgreementType.CANDIDATE_CONSENT, version="1",
                                           method=AgreementMethod.CHECKBOX, status="SIGNED", accepted_at=timezone.now())
        candidate = Candidate.objects.create(
            first_name="C", last_name=lang + tier, email=f"cook-{lang}-{tier}@example.com".lower(),
            passport_id=f"CK{lang}{tier}", job_role="OT", core_skills="", preferred_language=lang,
            passport_document="candidates/documents/passport/t.pdf", created_by=self.owner, company=self.company)
        full = tier == InterviewEvaluationTier.FULL
        return InterviewSession.objects.create(
            candidate=candidate, organization=self.company, config=config, role_name=config.role_name, role_code=ROLE,
            ui_language="EN", candidate_language=lang, tts_language_code="en-US",
            stt_language_code="en-US" if lang == "EN" else "ar-SA", evaluation_tier=tier,
            readiness_indicator_enabled=full, certificate_enabled=full, rubric_version=config.rubric_version,
            question_set_version=config.question_set_version, identity_verified=True,
            candidate_consent_agreement=consent, status="COMPLETED", ended_at=timezone.now(),
            expires_at=InterviewSession.build_expiry(30), created_by=self.owner)

    def _score(self, session, questions):
        full = session.evaluation_tier == InterviewEvaluationTier.FULL
        evaluation = Evaluation.objects.create(
            session=session, candidate=session.candidate, evaluation_type=EvaluationType.INTERVIEW, status="COMPLETED",
            scheduled_date=timezone.now(), duration_minutes=45, created_by=self.owner, company=self.company,
            evaluation_tier=session.evaluation_tier, readiness_indicator_enabled=full, certificate_enabled=full)
        with mock.patch.object(ResponseInterpretationService, "get_provider", return_value=Extractor("complete")):
            for q in questions:
                r = CandidateResponse.objects.create(session=session, question=q, transcript="(answer)",
                                                     original_transcript="(answer)",
                                                     transcript_language=session.candidate_language.lower())
                AIProcessingOrchestrationService.interpret_response(response=r)
                r.refresh_from_db()
                AIProcessingOrchestrationService.prepare_evaluation_input(response=r)
        summary = Week6ScoringService.run_for_evaluation(evaluation=evaluation)
        evaluation.refresh_from_db()
        return evaluation, summary

    def test_signed_bank_activates_generates_scores_and_rolls_back(self):
        self.assertFalse(RolePackageCoverage.objects.filter(role_code=ROLE).exists())
        call_command("activate_question_bank_version", VERSION, verbosity=0)
        self.assertEqual(InterviewConfiguration.objects.filter(role_code=ROLE, is_active=True).count(), 4)
        # Offered in the employer's role picker with the Housekeeper's coverage.
        coverage = RolePackageCoverage.objects.get(role_code=ROLE, package_code="growth")
        self.assertTrue(coverage.is_active)
        self.assertEqual((coverage.role_name, coverage.coverage_level), ("Cooking (Household)", "FULL"))
        self.assertIn(ROLE, {r["role_code"] for r in available_roles("EN")})
        groups = [set(g) for g in PROFILE["exclusion_groups"]]
        for lang in ("EN", "AR"):
            for tier, n in ((InterviewEvaluationTier.FULL, 21), (InterviewEvaluationTier.SCREENING, 7)):
                session = self._session(lang, tier)
                questions = QuestionGenerationService.generate_questions(session)
                self.assertEqual(len(questions), n, (lang, tier))
                codes = {q.question_template.question_code for q in questions}
                self.assertTrue(all(len(codes & g) <= 1 for g in groups), (lang, tier))
                self.assertEqual({q.question_template.question_set_version for q in questions}, {VERSION})
                evaluation, summary = self._score(session, questions)
                self.assertEqual(summary.overall_percentage, 100, (lang, tier))
                if tier == InterviewEvaluationTier.FULL:
                    self.assertEqual(evaluation.readiness_status, ReadinessStatus.READY, (lang, tier))
        call_command("activate_question_bank_version", VERSION, "--rollback", verbosity=0)
        self.assertFalse(InterviewConfiguration.objects.filter(role_code=ROLE, is_active=True).exists())
        self.assertFalse(RolePackageCoverage.objects.filter(role_code=ROLE, is_active=True).exists())
        self.assertNotIn(ROLE, {r["role_code"] for r in available_roles("EN")})
