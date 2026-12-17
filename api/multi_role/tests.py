"""Multi-Role Suitability Assessment (Option D, approved 8 Dec 2026).

Runs on the real GOV2.0-RC1 bank (imported and activated as on production)
through the production session, entitlement and scoring code; the LLM is the
only thing replaced (controlled extractor, as in the launch-safeguard suite).
"""
import json
import random
from collections import Counter
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from api.accounts.models import User
from api.audit.models import AuditLog
from api.candidates.models import Candidate
from api.core.constants import InterviewEvaluationTier, InterviewSessionStatus, Roles
from api.evaluations.scoring_services import Week6ScoringService
from api.evaluations.tests_launch_safeguards import Extractor
from api.interviews.question_allocation import SCREENING, QuestionCandidate, critical_competencies, select_questions
from api.payments.models import PackageBalance, SlotReservation
from api.sessions.models import CandidateResponse, InterviewSession
from api.translation.services import AIProcessingOrchestrationService, ResponseInterpretationService

from . import services
from .models import MultiRoleAssessment

BANK = Path(__file__).resolve().parents[1] / "interviews" / "fixtures" / "question_bank"
V2 = json.loads((BANK / "governance_v2_0.json").read_text(encoding="utf-8"))
REGISTER = json.loads((BANK / "cross_role_overlap_v1.json").read_text(encoding="utf-8"))
ROLE_NAME = {code: name for name, code in V2["role_code_map"].items()}
DRAFT = "GOV2.0-RC1"


def _profile(role_code):
    return next(p for p in V2["role_profiles"] if p["role"] == ROLE_NAME[role_code])


def _pool(role_code, language="EN"):
    return [QuestionCandidate.from_fixture(q, language) for q in V2["questions"] if q["role"] == ROLE_NAME[role_code]]


class OverlapRegisterTests(SimpleTestCase):
    def test_register_documents_rule_and_pairs_only_different_roles(self):
        self.assertEqual(REGISTER["register_version"], "MR-OVERLAP-1.0")
        self.assertIn("same situation", REGISTER["rule"])
        screening = {q["question_code"]: q for q in V2["questions"] if q["screening_eligible"]}
        seen = set()
        for pair in REGISTER["pairs"]:
            a, b = pair["a"], pair["b"]
            self.assertNotEqual(pair["roles"][0], pair["roles"][1], (a, b))
            self.assertNotIn((a, b), seen)
            seen.add((a, b))
            for code in (a, b):
                # GOV2.0 codes must be Screening-eligible; COK- codes belong
                # to the inactive Cooking bank (documented in advance).
                self.assertTrue(code in screening or code.startswith("COK-"), code)

    def test_reviewed_rejections_are_not_in_the_register(self):
        accepted = {(p["a"], p["b"]) for p in REGISTER["pairs"]} | {(p["b"], p["a"]) for p in REGISTER["pairs"]}
        for item in REGISTER["reviewed_not_overlap"]:
            self.assertNotIn((item["a"], item["b"]), accepted)


class SelectorAvoidanceTests(SimpleTestCase):
    def _select(self, role_code, **kwargs):
        profile = _profile(role_code)
        params = dict(pool=_pool(role_code), allocation=profile["allocation"][SCREENING],
                      critical=critical_competencies(profile), tier=SCREENING, role_code=role_code,
                      language="EN", rng=random.Random(7))
        params.update(kwargs)
        return select_questions(**params)

    def test_empty_avoid_set_leaves_every_role_selection_unchanged(self):
        for role_code in V2["role_code_map"].values():
            before = self._select(role_code)
            after = self._select(role_code, avoid_codes=(), rng=random.Random(7))
            self.assertEqual([q.code for q in before.questions], [q.code for q in after.questions], role_code)
            self.assertEqual(after.overlap_kept_codes, [])

    def test_avoidance_never_changes_count_or_allocation(self):
        for role_code in V2["role_code_map"].values():
            pool_codes = [q.code for q in _pool(role_code) if q.screening_eligible]
            # Worst case: every eligible question of the role "overlaps".
            result = self._select(role_code, avoid_codes=pool_codes)
            self.assertEqual(len(result.questions), 7, role_code)
            self.assertEqual(Counter(q.competency_code for q in result.questions),
                             Counter(_profile(role_code)["allocation"][SCREENING]), role_code)
            self.assertEqual(sorted(result.overlap_kept_codes), sorted(q.code for q in result.questions))

    def test_overlapping_questions_are_avoided_when_alternatives_exist(self):
        first = self._select("nursing_assistant")
        avoid = services.overlapping_codes([q.code for q in first.questions])
        second = self._select("elderly_medical_support", avoid_codes=avoid)
        chosen = {q.code for q in second.questions}
        self.assertEqual(chosen & avoid, set(second.overlap_kept_codes))
        # Elderly Medical Support has enough eligible questions per
        # competency to avoid every overlap with this draw.
        self.assertEqual(second.overlap_kept_codes, [])


class _BankMixin:
    @classmethod
    def setUpTestData(cls):
        call_command("import_governance_question_bank", verbosity=0)
        call_command("import_question_bank_draft", verbosity=0)
        call_command("activate_question_bank_version", DRAFT, verbosity=0)
        cls.owner = User.objects.create_user(email="mr-owner@example.com", password="x", first_name="M",
                                             last_name="Owner", role=Roles.B2C, is_verified=True)
        cls.other = User.objects.create_user(email="mr-other@example.com", password="x", first_name="O",
                                             last_name="Ther", role=Roles.B2C, is_verified=True)

    def setUp(self):
        self.balance = PackageBalance.objects.create(owner_user=self.owner, balance_type=PackageBalance.SLOTS,
                                                     fixed_amount=5, current_balance=5)
        self.candidate = Candidate.objects.create(
            first_name="Multi", last_name="Role", email="mr-candidate@example.com", passport_id="MR-1",
            job_role="OT", core_skills="", preferred_language="EN",
            passport_document="candidates/documents/passport/t.pdf", created_by=self.owner,
        )

    def _create(self, roles, **kwargs):
        return services.create_assessment(candidate=self.candidate, role_codes=roles, language=kwargs.pop("language", "EN"),
                                          created_by=self.owner, **kwargs)


class CreationTests(_BankMixin, TestCase):
    def test_three_roles_three_screening_sessions_three_credits(self):
        roles = ["nursing_assistant", "driver", "domestic_worker"]
        assessment = self._create(roles)
        entries = list(assessment.roles.select_related("session").order_by("position"))
        self.assertEqual([e.role_code for e in entries], roles)
        for entry in entries:
            session = entry.session
            self.assertEqual(session.evaluation_tier, InterviewEvaluationTier.SCREENING)
            self.assertFalse(session.certificate_enabled)
            self.assertEqual(session.question_set_version, DRAFT)
            comps = Counter(session.questions.values_list("question_template__skill_id", flat=True))
            self.assertEqual(sum(comps.values()), 7, entry.role_code)
            self.assertEqual(comps, Counter(_profile(entry.role_code)["allocation"][SCREENING]), entry.role_code)
            for comp in critical_competencies(_profile(entry.role_code)):
                self.assertGreaterEqual(comps[comp], 1, (entry.role_code, comp))
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.current_balance, 2)
        self.assertEqual(SlotReservation.objects.filter(session__multi_role_entry__assessment=assessment,
                                                        status=SlotReservation.RESERVED).count(), 3)
        log = AuditLog.objects.get(action="MULTI_ROLE_ASSESSMENT_CREATED")
        self.assertEqual(log.data["roles"], roles)
        self.assertEqual(log.data["overlap_register_version"], "MR-OVERLAP-1.0")

    def test_later_roles_avoid_genuine_overlaps(self):
        assessment = self._create(["nursing_assistant", "elderly_medical_support", "basic_patient_support"])
        asked = set()
        for entry in assessment.roles.select_related("session").order_by("position"):
            codes = set(entry.session.questions.values_list("question_template__question_code", flat=True))
            overlaps = codes & services.overlapping_codes(asked)
            self.assertEqual(overlaps, set(entry.overlap_kept_codes), entry.role_code)
            asked |= codes

    def test_insufficient_credits_creates_nothing(self):
        self.balance.current_balance = 2
        self.balance.save(update_fields=["current_balance"])
        with self.assertRaisesMessage(services.MultiRoleError, "needs 3 Screening credits"):
            self._create(["nursing_assistant", "driver", "domestic_worker"])
        self.assertFalse(MultiRoleAssessment.objects.exists())
        self.assertFalse(InterviewSession.objects.exists())
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.current_balance, 2)

    def test_failure_on_a_later_role_rolls_everything_back(self):
        from api.sessions.services import InterviewSessionService

        real = InterviewSessionService.create_session
        calls = {"n": 0}

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise ValueError("boom")
            return real(**kwargs)

        with mock.patch.object(InterviewSessionService, "create_session", side_effect=flaky):
            with self.assertRaises(ValueError):
                self._create(["nursing_assistant", "driver"])
        self.assertFalse(MultiRoleAssessment.objects.exists())
        self.assertFalse(InterviewSession.objects.exists())
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.current_balance, 5)

    def test_role_count_duplicates_and_unavailable_roles_are_refused(self):
        for roles, message in (
            (["driver"], "between 2 and 4"),
            (["driver", "nursing_assistant", "domestic_worker", "farm_worker", "security_guard"], "between 2 and 4"),
            (["driver", "driver"], "only once"),
            (["driver", "domestic_worker_cooking"], "not available"),
        ):
            with self.assertRaisesMessage(services.MultiRoleError, message):
                self._create(roles)
        self.assertFalse(InterviewSession.objects.exists())

    def test_arabic_assessment_uses_arabic_sets(self):
        assessment = self._create(["driver", "security_guard"], language="AR")
        for entry in assessment.roles.select_related("session"):
            self.assertEqual(entry.session.candidate_language, "AR")
            self.assertEqual(set(entry.session.questions.values_list("question_template__language", flat=True)), {"AR"})

    def test_cooking_is_not_offered_while_inactive(self):
        codes = {r["role_code"] for r in services.available_roles("EN")}
        self.assertEqual(codes, set(V2["role_code_map"].values()))
        self.assertNotIn("domestic_worker_cooking", codes)

    def test_cancel_releases_unstarted_slots(self):
        assessment = self._create(["nursing_assistant", "driver"])
        services.cancel_assessment(assessment, reason="test", actor=self.owner)
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.current_balance, 5)
        summary = services.assessment_summary(assessment, viewer=self.owner)
        self.assertEqual(summary["status"], "CANCELLED")
        self.assertEqual({r["state"] for r in summary["roles"]}, {services.CANCELLED})

    def test_trial_data_clear_removes_multi_role_assessments(self):
        # The role entries hold their sessions through PROTECT; the clear
        # must remove the Multi-Role assessment before the sessions.
        import tempfile
        from io import StringIO

        from api.evaluations.models import Evaluation

        assessment = self._create(["nursing_assistant", "driver"])
        tmp = Path(tempfile.mkdtemp())
        accounts = tmp / "accounts.json"
        accounts.write_text(json.dumps([self.owner.email]), encoding="utf-8")
        backup = tmp / "backup.sql"
        backup.write_text("-- backup", encoding="utf-8")

        out = StringIO()
        call_command("clear_trial_data", "--accounts", str(accounts), stdout=out)
        self.assertIn("1  multi_role.multiroleassessment", out.getvalue())
        evaluations = Evaluation.objects.filter(created_by=self.owner).count()
        call_command("clear_trial_data", "--accounts", str(accounts), "--execute", "--backup-file", str(backup),
                     "--confirm-evaluations", str(evaluations), stdout=StringIO())
        self.assertFalse(MultiRoleAssessment.objects.filter(pk=assessment.pk).exists())
        self.assertFalse(InterviewSession.objects.filter(created_by=self.owner).exists())

    def test_next_session_runs_roles_in_order(self):
        assessment = self._create(["nursing_assistant", "driver", "domestic_worker"])
        s1, s2, s3 = [e.session for e in assessment.roles.select_related("session").order_by("position")]
        self.assertEqual(services.next_session(s1), s2)
        self.assertEqual(services.next_session(s2), s3)
        self.assertIsNone(services.next_session(s3))
        s2.status = InterviewSessionStatus.EXPIRED
        s2.save(update_fields=["status"])
        self.assertEqual(services.next_session(s1), s3)


class ResultTests(_BankMixin, TestCase):
    def _answer(self, session, *, skip_competencies=(), mode="complete", blank_question_ids=(), blank_mode="none"):
        """Answers the session's questions (except those of skipped
        competencies) and scores it, as the interview flow would. Questions
        in `blank_question_ids` get an answer with none of the expected
        points (scores 0, no critical failure)."""
        evaluation = session.linked_evaluation
        for q in session.questions.select_related("question_template"):
            if q.question_template.skill_id in skip_competencies:
                continue
            r = CandidateResponse.objects.create(session=session, question=q, transcript="(answer)",
                                                 original_transcript="(answer)", transcript_language="en")
            extractor = Extractor(blank_mode if q.pk in blank_question_ids else mode)
            with mock.patch.object(ResponseInterpretationService, "get_provider", return_value=extractor):
                AIProcessingOrchestrationService.interpret_response(response=r)
                r.refresh_from_db()
                AIProcessingOrchestrationService.prepare_evaluation_input(response=r)
        session.status = InterviewSessionStatus.COMPLETED
        session.ended_at = timezone.now()
        session.save(update_fields=["status", "ended_at"])
        evaluation.status = "COMPLETED"
        evaluation.save(update_fields=["status"])
        Week6ScoringService.run_for_evaluation(evaluation=evaluation)

    def test_zero_scored_critical_answer_caps_ready_and_becomes_a_gap(self):
        """OUT-07 (manager decision 8 Dec 2026): one Driver Practical Task
        answer with none of the expected actions. The competency still meets
        its pass mark (2 of 3 answers), but the role is Partially Ready, not
        Ready, and the plan lists the gap with its training. The other role,
        answered fully, stays Ready."""
        from api.evaluations.models import SessionEvaluationSummary
        from api.reports.services import EvaluationReportService

        assessment = self._create(["driver", "security_guard"])
        s1, s2 = [e.session for e in assessment.roles.select_related("session").order_by("position")]
        blank = s1.questions.filter(question_template__skill_id="task_execution").order_by("question_order").first()
        self._answer(s1, blank_question_ids={blank.pk})
        self._answer(s2)
        from api.sessions.identity_services import InterviewSessionPrecheckService

        for session in (s1, s2):
            InterviewSessionPrecheckService.record_candidate_consent(
                session, ip_address="127.0.0.1", user_agent="test", actor=None, display_language="EN",
            )
            EvaluationReportService.generate_for_evaluation(evaluation=session.linked_evaluation, actor=self.owner)

        driver_summary = SessionEvaluationSummary.objects.get(evaluation=s1.linked_evaluation)
        zero = driver_summary.metadata["zero_scored_critical_answers"]
        self.assertEqual([z["question_id"] for z in zero], [str(blank.public_id)])
        self.assertEqual(driver_summary.critical_failures, [])

        summary = services.assessment_summary(assessment, viewer=self.owner)
        driver, guard = summary["roles"]
        task = next(c for c in driver["competencies"] if c["competency_code"] == "task_execution")
        self.assertNotEqual(task["assessment_status"], "BELOW_THRESHOLD")
        self.assertEqual(driver["readiness_status"], "PARTIALLY_READY")
        s1.linked_evaluation.refresh_from_db()
        self.assertIn("Critical question scored 0", s1.linked_evaluation.readiness_override_reason)
        self.assertEqual(len(driver["gaps"]), 1)
        self.assertEqual(driver["gaps"][0]["priority"], "High")
        self.assertTrue(driver["gaps"][0]["training_area"])
        self.assertTrue(driver["gaps"][0]["zero_scored_critical"])
        self.assertIn("scored 0 under the approved scoring rule", driver["gaps"][0]["gap"])
        self.assertEqual(guard["readiness_status"], "READY")
        self.assertEqual(guard["gaps"], [])

        # Consolidated report (decision A1, 9 Dec 2026): four states per
        # competency, no overall verdict, real review status, next step.
        states = {row["competency_code"]: row["state"] for row in driver["competency_matrix"]}
        self.assertEqual(states, {
            "safety_awareness": services.MEETS_STANDARD,
            "hygiene_standards": services.NOT_APPLICABLE,
            "communication_ability": services.NOT_ASSESSED,
            "task_execution": services.GAP_CONFIRMED,
            "behavior_integrity": services.NOT_ASSESSED,
        })
        task_row = next(r for r in driver["competency_matrix"] if r["competency_code"] == "task_execution")
        self.assertEqual(task_row["priority"], "High")
        self.assertEqual(driver["strengths"], ["Safety Awareness"])
        self.assertEqual((driver["critical_met"], driver["critical_total"]), (1, 2))
        self.assertEqual(driver["next_step"], "TRAIN_THEN_REASSESS")
        self.assertFalse(driver["held_for_human_review"])
        self.assertIsNone(driver["earlier_rule_note"])  # scored under OUT-07
        self.assertEqual(guard["next_step"], "PROCEED")
        self.assertNotIn(services.GAP_CONFIRMED, [r["state"] for r in guard["competency_matrix"]])
        self.assertEqual(summary["counts"], {"roles": 2, "with_result": 2, "ready": 1, "partially_ready": 1,
                                             "not_ready": 0})
        self.assertNotIn("overall_readiness", summary)

        ar_driver = services.assessment_summary(assessment, viewer=self.owner, language="ar")["roles"][0]
        self.assertEqual(ar_driver["competency_matrix"][0]["label"], "الوعي بالسلامة")

        # A result scored before OUT-07 went live keeps its stored outcome;
        # the report only notes what the current rule would give.
        with mock.patch.object(services, "OUT07_LIVE_AT", timezone.now() + timedelta(days=1)), \
                mock.patch("api.evaluations.readiness_record_services.EvaluationReadinessRecordService"
                           ".current_readiness_status", return_value="READY"):
            old = services.assessment_summary(assessment, viewer=self.owner)["roles"][0]
        self.assertEqual(old["readiness_status"], "READY")
        self.assertEqual(old["earlier_rule_note"]["rule"], "OUT-07")
        self.assertEqual(old["earlier_rule_note"]["current_rule_outcome"], "PARTIALLY_READY")
        self.assertEqual(old["earlier_rule_note"]["zero_scored_critical_answers"], 1)

    def test_i_dont_know_answer_with_zero_confidence_scores_zero_not_incomplete(self):
        """Decision A6 (9 Dec 2026), seen live on 10 Dec: "I am not sure." on a
        Driver Practical Task question. The interpreter found nothing and
        reported 0 confidence; that used to leave the answer unscored and
        the role "Incomplete". It scores 0, is not held, and OUT-07 applies:
        Partially Ready with a High gap and its training."""
        from api.evaluations.models import SessionEvaluationSummary

        assessment = self._create(["driver", "security_guard"])
        s1 = assessment.roles.get(position=1).session
        blank = s1.questions.filter(question_template__skill_id="task_execution").order_by("question_order").first()
        self._answer(s1, blank_question_ids={blank.pk}, blank_mode="non_answer")
        summary = SessionEvaluationSummary.objects.get(evaluation=s1.linked_evaluation)
        self.assertEqual([z["question_id"] for z in summary.metadata["zero_scored_critical_answers"]],
                         [str(blank.public_id)])
        result = s1.linked_evaluation.response_results.get(question=blank)
        self.assertEqual(result.score, 0)
        self.assertFalse(result.requires_human_review)
        s1.linked_evaluation.refresh_from_db()
        self.assertEqual(s1.linked_evaluation.readiness_status, "PARTIALLY_READY")
        self.assertFalse(s1.linked_evaluation.is_held_for_review)

    def test_ready_result_scored_before_out07_shows_one_consistent_gap(self):
        """Management review, 10 Dec 2026 (the 8 Dec Driver report): a Ready
        result scored before OUT-07 with a zero-scored Critical answer keeps
        its stored outcome, and every indicator agrees with the gap - Gap
        Confirmed (High) with its training, High risk with its reason, not a
        strength, no "No Improvement Plan", held for review only if it really
        is, identity shown apart from readiness."""
        from api.evaluations.models import SessionEvaluationSummary
        from api.reports.services import EvaluationReportService
        from api.sessions.identity_services import InterviewSessionPrecheckService

        assessment = self._create(["driver", "security_guard"])
        s1 = assessment.roles.get(position=1).session
        blank = s1.questions.filter(question_template__skill_id="task_execution").order_by("question_order").first()
        self._answer(s1, blank_question_ids={blank.pk})
        InterviewSessionPrecheckService.record_candidate_consent(
            s1, ip_address="127.0.0.1", user_agent="test", actor=None, display_language="EN",
        )
        # As scored on 8 Dec before 14:35 UTC: no OUT-07 record, stored Ready.
        summary = SessionEvaluationSummary.objects.get(evaluation=s1.linked_evaluation)
        summary.metadata.pop("zero_scored_critical_answers", None)
        summary.save(update_fields=["metadata"])
        future = timezone.now() + timedelta(days=1)
        ready = {"code": "READY", "value": "Ready", "display": "Ready"}
        with mock.patch.object(EvaluationReportService, "OUT07_LIVE_AT", future), \
                mock.patch.object(EvaluationReportService, "_resolve_readiness_indicator", return_value=ready):
            report = EvaluationReportService.generate_for_evaluation(evaluation=s1.linked_evaluation, actor=self.owner)
        payload = report.report_payload

        self.assertEqual(payload["executive_summary"]["readiness_indicator"]["code"], "READY")  # unchanged
        plan = payload["improvement_plan"]
        self.assertEqual([(c["dimension"], c["priority"]) for c in plan], [("PRACTICAL_TASKS", "High")])
        self.assertTrue(plan[0]["training_area"])
        self.assertEqual(payload["risk_indicators"]["practical_tasks_risk"]["level"], "High")
        self.assertIn("scored 0", payload["risk_indicators"]["practical_tasks_risk"]["evidence"][0])
        task_row = next(r for r in payload["competency_breakdown"] if r["competency_code"] == "task_execution")
        self.assertTrue(task_row["gap_confirmed"])
        task_status = next(i for i in payload["critical_competency_status"] if i["label"] == "Practical Task Execution")
        self.assertTrue(task_status["status_label"].startswith("Gap Confirmed"))
        self.assertFalse(any("practical" in s.lower() for s in payload["executive_summary"]["top_strengths"]))
        self.assertTrue(any("practical" in s.lower() for s in payload["executive_summary"]["top_risks"]))
        self.assertEqual(payload["executive_summary"]["suggested_action"], "PROCEED_WITH_TRAINING")
        self.assertEqual(payload["executive_summary"]["earlier_rule_note"]["current_rule_outcome"], "PARTIALLY_READY")
        self.assertFalse(payload["assessment_context"]["human_review_required"])
        self.assertEqual(payload["executive_summary"]["identity_status"], "Not verified")
        self.assertIn("separate control", payload["executive_summary"]["identity_note"])
        # No card for Not Assessed / Not Applicable competencies.
        self.assertFalse({c["dimension"] for c in plan} & {"HYGIENE", "COMMUNICATION", "BEHAVIORAL"})

        with mock.patch("api.evaluations.readiness_record_services.EvaluationReadinessRecordService"
                        ".current_readiness_status", return_value="READY"):
            driver = services.assessment_summary(assessment, viewer=self.owner)["roles"][0]
        self.assertEqual(driver["readiness_status"], "READY")
        self.assertEqual(driver["next_step"], "PROCEED_WITH_TRAINING")
        self.assertEqual([g["priority"] for g in driver["gaps"]], ["High"])
        row = next(r for r in driver["competency_matrix"] if r["competency_code"] == "task_execution")
        self.assertEqual((row["state"], row["assessed"], row["priority"]), (services.GAP_CONFIRMED, True, "High"))
        self.assertTrue(row["training_area"])
        self.assertEqual(driver["assessed_labels"], ["Safety Awareness", "Practical Task Execution"])
        self.assertEqual(driver["not_assessed_labels"], ["Communication Ability", "Behavioral Indicators"])
        self.assertEqual(driver["not_applicable_labels"], ["Hygiene & Standards"])
        self.assertEqual(driver["strengths"], ["Safety Awareness"])
        self.assertFalse(driver["identity_verified"])

    def test_gap_in_a_critical_competency_below_its_pass_mark_is_high_priority(self):
        """Manager decision, 8 Dec 2026: every gap in a Critical competency is
        High priority, not only one with a zero-scored answer. Two blank
        Driver Practical Task answers put the competency below its pass mark."""
        from api.reports.services import EvaluationReportService
        from api.sessions.identity_services import InterviewSessionPrecheckService

        assessment = self._create(["driver", "security_guard"])
        s1 = assessment.roles.get(position=1).session
        blanks = list(s1.questions.filter(question_template__skill_id="task_execution")
                      .order_by("question_order").values_list("pk", flat=True)[:2])
        self._answer(s1, blank_question_ids=set(blanks))
        InterviewSessionPrecheckService.record_candidate_consent(
            s1, ip_address="127.0.0.1", user_agent="test", actor=None, display_language="EN",
        )
        EvaluationReportService.generate_for_evaluation(evaluation=s1.linked_evaluation, actor=self.owner)

        driver = services.assessment_summary(assessment, viewer=self.owner)["roles"][0]
        task = next(c for c in driver["competencies"] if c["competency_code"] == "task_execution")
        self.assertEqual(task["assessment_status"], "BELOW_THRESHOLD")
        self.assertEqual([g["priority"] for g in driver["gaps"]], ["High"])
        self.assertFalse(driver["gaps"][0]["zero_scored_critical"])  # the standard below-level wording

    def test_readiness_report_page_data_and_pdf(self):
        """Design approved 11 Dec 2026: reference, report date and a QR per
        role on the page; the PDF shows each role's own readiness with no
        overall verdict, in English and Arabic."""
        from rest_framework.test import APIClient

        from api.multi_role.pdf import build_context
        from api.multi_role.serializers import assessment_payload
        from api.reports.services import EvaluationReportService
        from api.sessions.identity_services import InterviewSessionPrecheckService

        assessment = self._create(["driver", "security_guard"])
        s1, s2 = [e.session for e in assessment.roles.select_related("session").order_by("position")]
        blank = s1.questions.filter(question_template__skill_id="task_execution").order_by("question_order").first()
        self._answer(s1, blank_question_ids={blank.pk})
        self._answer(s2)
        for session in (s1, s2):
            InterviewSessionPrecheckService.record_candidate_consent(
                session, ip_address="127.0.0.1", user_agent="test", actor=None, display_language="EN",
            )
            EvaluationReportService.generate_for_evaluation(evaluation=session.linked_evaluation, actor=self.owner)

        client = APIClient()
        client.force_authenticate(self.owner)
        detail = client.get(f"/api/v1/multi-role/assessments/{assessment.public_id}/?locale=en").data
        self.assertEqual(detail["reference"], f"ML-MR-{assessment.created_at.year}-{assessment.public_id.hex[:8].upper()}")
        for role in detail["roles"]:
            self.assertTrue(role["report_number"])
            self.assertIn(f"verify-report?id={role['report_number']}", role["verification_url"])
            self.assertTrue(role["verification_qr"].startswith("data:image/png;base64,"))
            self.assertTrue(role["report_generated_at"])
        # The list stays light: no QR images there.
        listed = client.get("/api/v1/multi-role/assessments/").data[0]
        self.assertNotIn("verification_qr", listed["roles"][0])

        context = build_context(detail, {}, language="en")
        self.assertEqual([(s["name"], s["pill"]) for s in context["summary"]],
                         [("Driver", "Partially Ready"), ("Security Guard", "Ready")])
        driver = context["roles"][0]
        self.assertEqual((driver["score"], driver["assessed_text"]), (f"{detail['roles'][0]['overall_percentage']:.2f}%", "2 of 2"))
        self.assertEqual([g["role"] for g in context["gaps"]], ["Driver"])
        self.assertTrue(context["gaps"][0]["priority_text"].startswith("High"))
        self.assertEqual(context["human_review"], "Fully automatic AI-Led Assessment for every role")
        self.assertEqual(len(context["verify_roles"]), 2)
        task = next(r for r in context["rows"] if r["code"] == "task_execution")
        self.assertEqual(task["cells"][0]["css"], "gap")
        ar = build_context(client.get(f"/api/v1/multi-role/assessments/{assessment.public_id}/?locale=ar").data,
                           {"driver": "سائق"}, language="ar")
        self.assertEqual((ar["dir"], ar["summary"][0]["pill"], ar["summary"][0]["name"]), ("rtl", "جاهز جزئيًا", "سائق"))

        with mock.patch.object(EvaluationReportService, "_render_html_to_pdf", return_value=b"%PDF-1.7 test") as render:
            response = client.get(f"/api/v1/multi-role/assessments/{assessment.public_id}/pdf/?locale=ar")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn(f'{detail["reference"]}.pdf', response["Content-Disposition"])
        html = render.call_args.args[0]
        self.assertIn('dir="rtl"', html)
        self.assertIn("الجاهزية حسب الدور", html)
        self.assertNotIn("Overall Readiness", html)

    def test_side_by_side_states_and_no_certificate_or_ranking(self):
        assessment = self._create(["nursing_assistant", "driver", "domestic_worker"])
        s1, s2, s3 = [e.session for e in assessment.roles.select_related("session").order_by("position")]
        summary = services.assessment_summary(assessment, viewer=self.owner)
        self.assertEqual(summary["status"], services.NOT_STARTED)
        # Screening scope: Critical competencies only; the rest "Not assessed".
        driver = summary["roles"][1]
        self.assertEqual(driver["scope"], "CRITICAL_COMPETENCIES_ONLY")
        self.assertEqual(set(driver["assessed_competencies"]), {"safety_awareness", "task_execution"})
        self.assertEqual(set(driver["not_assessed_competencies"]), {"communication_ability", "behavior_integrity"})
        self.assertNotIn("hygiene_standards", driver["not_assessed_competencies"])  # not in Driver's profile

        self._answer(s1)
        # The candidate answers Driver, but no question of one Critical
        # competency (e.g. the session ended early / answers were void).
        skipped = sorted(critical_competencies(_profile("driver")))[0]
        self._answer(s2, skip_competencies={skipped})
        s3.expires_at = timezone.now() - timedelta(minutes=1)
        s3.save(update_fields=["expires_at"])

        summary = services.assessment_summary(assessment, viewer=self.owner)
        states = {r["role_code"]: r for r in summary["roles"]}
        self.assertEqual(states["nursing_assistant"]["state"], services.RESULT)
        self.assertIsNotNone(states["nursing_assistant"]["readiness_status"])
        self.assertIsNotNone(states["nursing_assistant"]["overall_percentage"])
        self.assertEqual(states["driver"]["state"], services.INSUFFICIENT_EVIDENCE)
        self.assertEqual(states["driver"]["insufficient_competencies"], [skipped])
        self.assertEqual(states["domestic_worker"]["state"], services.INCOMPLETE)
        self.assertEqual(summary["incomplete_roles"], ["domestic_worker"])
        self.assertEqual(summary["status"], "COMPLETED_WITH_INCOMPLETE_ROLES")
        self.assertIsNone(summary["certificate"])
        self.assertIsNone(summary["ranking"])
        for session in (s1, s2):
            session.linked_evaluation.refresh_from_db()
            self.assertFalse(session.linked_evaluation.certificate_enabled)

    def test_each_role_is_scored_independently(self):
        """Same answers, two roles: each role's result comes only from its
        own session; the other role's evidence is never counted."""
        assessment = self._create(["security_guard", "event_security"])
        s1, s2 = [e.session for e in assessment.roles.select_related("session").order_by("position")]
        self._answer(s1)
        summary = services.assessment_summary(assessment, viewer=self.owner)
        r1, r2 = summary["roles"]
        self.assertEqual(r1["state"], services.RESULT)
        self.assertEqual(r1["answered_questions"], 7)
        self.assertEqual(r2["state"], services.NOT_STARTED)
        self.assertFalse(CandidateResponse.objects.filter(session=s2).exists())


class ApiTests(_BankMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def test_available_roles_create_retrieve_and_candidate_continuation(self):
        response = self.client.get("/api/v1/multi-role/assessments/available-roles/?language=EN")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["roles"]), 21)
        self.assertEqual(response.data["credits_per_role"], 1)

        response = self.client.post("/api/v1/multi-role/assessments/?locale=en", {
            "candidate_id": str(self.candidate.public_id),
            "role_codes": ["nursing_assistant", "driver"],
            "language": "EN",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["screening_credits"], 2)
        self.assertIn("token=", response.data["interview_link"])
        assessment_id = response.data["id"]

        detail = self.client.get(f"/api/v1/multi-role/assessments/{assessment_id}/")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual([r["role_code"] for r in detail.data["roles"]], ["nursing_assistant", "driver"])

        assessment = MultiRoleAssessment.objects.get(public_id=assessment_id)
        s1, s2 = [e.session for e in assessment.roles.select_related("session").order_by("position")]
        anon = APIClient()
        progress = anon.get(f"/api/v1/multi-role/assessments/candidate-progress/?session_id={s1.public_id}&token={s1.access_token}")
        self.assertEqual(progress.status_code, 200)
        self.assertEqual(progress.data["total_roles"], 2)
        self.assertEqual(progress.data["next"]["session_id"], str(s2.public_id))
        self.assertEqual(progress.data["next"]["token"], s2.access_token)
        self.assertNotIn("readiness_status", json.dumps(progress.data, default=str))

        denied = anon.get(f"/api/v1/multi-role/assessments/candidate-progress/?session_id={s1.public_id}&token=wrong")
        self.assertEqual(denied.status_code, 403)

    def test_candidate_progress_role_names_in_candidate_language(self):
        from django.core.cache import cache

        from api.evaluations.certificate_services import ROLE_NAME_AR
        from api.interviews.question_language import TranslationUnavailable

        cache.clear()
        assessment = self._create(["nursing_assistant", "driver"])
        s1 = assessment.roles.get(position=1).session
        anon = APIClient()
        url = f"/api/v1/multi-role/assessments/candidate-progress/?session_id={s1.public_id}&token={s1.access_token}"

        ar = anon.get(url + "&language=ar").data
        self.assertEqual(ar["next"]["role_name"], "Driver")
        self.assertEqual(ar["next"]["role_name_display"], ROLE_NAME_AR["driver"])

        # The reviewed table wins; machine translation is not called.
        with mock.patch("api.interviews.question_language.display_translate") as tr:
            am = anon.get(url + "&language=am").data
            mg = anon.get(url + "&language=mg").data
        self.assertEqual(am["next"]["role_name_display"], "ሹፌር")
        self.assertEqual(mg["next"]["role_name_display"], "Mpamily")
        tr.assert_not_called()

        # A role the table doesn't cover: cached display translation, then English.
        with mock.patch("api.multi_role.services.role_name_table", return_value={}):
            with mock.patch("api.interviews.question_language.display_translate", return_value=("ሹፌር-T", "STUB")) as tr:
                am = anon.get(url + "&language=am").data
            self.assertEqual(am["next"]["role_name_display"], "ሹፌር-T")
            self.assertEqual(tr.call_args.args[1:], ("EN", "AM"))
            cache.clear()
            with mock.patch("api.interviews.question_language.display_translate", side_effect=TranslationUnavailable("down")):
                so = anon.get(url + "&language=so").data
            self.assertEqual(so["next"]["role_name_display"], "Driver")
        self.assertEqual(anon.get(url).data["next"]["role_name_display"], "Driver")

    def test_role_name_table_covers_every_active_role_and_language(self):
        """MR-ROLENAMES-1.0: 24 candidate languages x every live role, no
        blanks, no known machine-translation errors (9 Dec validation)."""
        from api.multi_role.services import role_name_table

        table = role_name_table()
        live_roles = set(next(iter(table.values())))
        self.assertEqual(len(table), 24)
        self.assertEqual(len(live_roles), 21)
        for lang, names in table.items():
            self.assertEqual(set(names), live_roles, lang)
            for code, name in names.items():
                self.assertTrue(name.strip(), f"{lang}:{code}")
                self.assertEqual(name, name.strip(), f"{lang}:{code}")
                self.assertFalse(name.endswith("።"), f"{lang}:{code}")
        self.assertEqual(table["ZH"]["industrial_cleaner"], "工业清洁工")
        self.assertEqual(table["VI"]["industrial_cleaner"], "Nhân viên vệ sinh công nghiệp")
        self.assertEqual(table["AM"]["domestic_worker"], "የቤት ሰራተኛ")
        self.assertEqual(table["MG"]["domestic_worker"], "Mpiasa an-trano")
        self.assertNotEqual(table["UR"]["domestic_worker"], "نوکرانی")
        self.assertTrue(all(n[:1].isupper() for n in table["AA"].values()))

    def test_evaluations_list_marks_multi_role_roles(self):
        assessment = self._create(["nursing_assistant", "driver"])
        rows = self.client.get("/api/v1/evaluations/evaluations").data
        rows = rows.get("results", rows) if isinstance(rows, dict) else rows
        tagged = [row["multi_role"] for row in rows if row.get("multi_role")]
        self.assertEqual(sorted(t["position"] for t in tagged), [1, 2])
        self.assertTrue(all(t["id"] == str(assessment.public_id) and t["total_roles"] == 2 for t in tagged))

    def test_other_accounts_cannot_see_or_cancel(self):
        assessment = self._create(["nursing_assistant", "driver"])
        other = APIClient()
        other.force_authenticate(self.other)
        self.assertEqual(other.get(f"/api/v1/multi-role/assessments/{assessment.public_id}/").status_code, 404)
        self.assertEqual(other.post(f"/api/v1/multi-role/assessments/{assessment.public_id}/cancel/").status_code, 404)
        self.assertEqual(other.get(f"/api/v1/multi-role/assessments/{assessment.public_id}/pdf/").status_code, 404)
        self.assertEqual(other.get("/api/v1/multi-role/assessments/").data, [])

    def test_create_reports_credit_shortfall(self):
        self.balance.current_balance = 1
        self.balance.save(update_fields=["current_balance"])
        response = self.client.post("/api/v1/multi-role/assessments/", {
            "candidate_id": str(self.candidate.public_id), "role_codes": ["nursing_assistant", "driver"],
        }, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("needs 2 Screening credits", str(response.data))
