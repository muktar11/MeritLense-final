from decimal import Decimal

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from api.accounts.models import Company, CompanyEmployerProfile, IndividualEmployerProfile, TeamMemberProfile, User
from api.candidates.models import Candidate
from api.core.constants import CompanyTeamPermissions, EvaluationType, InterviewEvaluationTier, Roles
from api.dashboard.dashboard_layout import B2C_DEFAULT_WIDGETS, B2C_WIDGET_IDS, DEFAULT_WIDGETS
from api.dashboard.comparison_services import (
    build_full_comparison,
    competency_comparison_rows,
    compute_key_differences,
    get_comparable_roles,
    get_eligible_candidates,
)
from api.evaluations.models import (
    Evaluation,
    EvaluationReadinessCorrection,
    ScoringRuleSet,
    SessionEvaluationSummary,
)
from api.interviews.models import InterviewConfiguration
from api.payments.models import Customer, Invoice, Payment, Price, Subscription
from api.reports.models import EvaluationReport
from api.sessions.models import InterviewSession


class CandidateComparisonApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def _make_summary(self, *, candidate, created_by, company, overall_percentage, competencies):
        """Real SessionEvaluationSummary fixture - the actual, currently-
        populated scoring pipeline output the comparison endpoint reads
        from, not the legacy ScoreSet/CandidateScore models."""
        config = InterviewConfiguration.objects.create(
            role_name="Housekeeper",
            role_code="domestic_worker",
            language="EN",
            evaluation_tier=InterviewEvaluationTier.FULL,
            duration_minutes=45,
            total_questions=1,
            allow_retries=True,
            max_retries=1,
            rubric_version="v2.0",
            question_set_version="v1.2",
        )
        session = InterviewSession.objects.create(
            candidate=candidate,
            organization=company,
            config=config,
            role_name=config.role_name,
            role_code=config.role_code,
            ui_language="EN",
            candidate_language="EN",
            tts_language_code="en-US",
            stt_language_code="en-US",
            total_questions=1,
            evaluation_tier=InterviewEvaluationTier.FULL,
            rubric_version="v2.0",
            question_set_version="v1.2",
            expires_at=InterviewSession.build_expiry(30),
            created_by=created_by,
        )
        evaluation = Evaluation.objects.create(
            session=session,
            candidate=candidate,
            evaluation_type=EvaluationType.INTERVIEW,
            scheduled_date=timezone.now() + timezone.timedelta(days=1),
            duration_minutes=45,
            created_by=created_by,
        )
        rule_set = ScoringRuleSet.objects.create(
            name=f"Compare Rules {candidate.pk}",
            version="v1",
            role_code="domestic_worker",
            role_name="Housekeeper",
            evaluation_tier=InterviewEvaluationTier.FULL,
            is_active=True,
            created_by=created_by,
            company=company,
        )
        competencies_summary = [
            {
                "competency_code": code,
                "competency_name": code,
                "percentage": value,
                "status": "EVALUATED",
                "response_count": 1,
                "completed_response_count": 1,
            }
            for code, value in competencies.items()
        ]
        return SessionEvaluationSummary.objects.create(
            evaluation=evaluation,
            session=session,
            candidate=candidate,
            rule_set=rule_set,
            total_score=Decimal(str(overall_percentage)),
            max_score=Decimal("100"),
            overall_percentage=Decimal(str(overall_percentage)),
            competencies_summary=competencies_summary,
            status=SessionEvaluationSummary.STATUS_EVALUATED,
        )

    def test_b2c_comparison_with_candidate_ids_returns_exactly_those_candidates_including_unscored(self):
        user = User.objects.create_user(
            email="b2c-compare@example.com",
            password="testpass123",
            first_name="B2C",
            last_name="User",
            role=Roles.B2C,
            is_verified=True,
        )
        self.client.force_authenticate(user)

        scored = Candidate.objects.create(
            first_name="Scored",
            last_name="Candidate",
            email="scored@example.com",
            passport_id="CMP-001",
            job_role="NA",
            core_skills="care",
            preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf",
            created_by=user,
        )
        unscored = Candidate.objects.create(
            first_name="Unscored",
            last_name="Candidate",
            email="unscored@example.com",
            passport_id="CMP-002",
            job_role="NA",
            core_skills="care",
            preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf",
            created_by=user,
        )
        # A third candidate that exists but is NOT requested - must not appear.
        Candidate.objects.create(
            first_name="Other",
            last_name="Candidate",
            email="other@example.com",
            passport_id="CMP-003",
            job_role="NA",
            core_skills="care",
            preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf",
            created_by=user,
        )

        self._make_summary(
            candidate=scored,
            created_by=user,
            company=None,
            overall_percentage=Decimal("82.50"),
            competencies={"communication": 90, "reliability": 75},
        )

        scored_id, unscored_id = str(scored.public_id), str(unscored.public_id)
        response = self.client.get(
            "/api/v1/dashboard/b2c/candidate-comparison",
            {"candidate_ids": f"{scored_id},{unscored_id}"},
        )

        self.assertEqual(response.status_code, 200)
        by_id = {item["candidate_id"]: item for item in response.data}
        self.assertEqual(set(by_id.keys()), {scored_id, unscored_id})
        self.assertEqual(by_id[scored_id]["average_score"], 82.5)
        self.assertEqual(by_id[scored_id]["scores_by_area"]["Communication Ability"], 90.0)
        # Unscored candidate must still be present, not silently dropped.
        self.assertEqual(by_id[unscored_id]["average_score"], 0)
        self.assertEqual(by_id[unscored_id]["scores_by_area"], {})

    def test_b2c_comparison_without_candidate_ids_keeps_original_leaderboard_behavior(self):
        user = User.objects.create_user(
            email="b2c-leaderboard@example.com",
            password="testpass123",
            first_name="B2C",
            last_name="User",
            role=Roles.B2C,
            is_verified=True,
        )
        self.client.force_authenticate(user)

        scored = Candidate.objects.create(
            first_name="Scored",
            last_name="Candidate",
            email="scored2@example.com",
            passport_id="CMP-004",
            job_role="NA",
            core_skills="care",
            preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf",
            created_by=user,
        )
        unscored = Candidate.objects.create(
            first_name="Unscored",
            last_name="Candidate",
            email="unscored2@example.com",
            passport_id="CMP-005",
            job_role="NA",
            core_skills="care",
            preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf",
            created_by=user,
        )
        self._make_summary(
            candidate=scored,
            created_by=user,
            company=None,
            overall_percentage=Decimal("60.00"),
            competencies={"communication": 60},
        )

        response = self.client.get("/api/v1/dashboard/b2c/candidate-comparison")

        self.assertEqual(response.status_code, 200)
        ids = [item["candidate_id"] for item in response.data]
        self.assertIn(str(scored.public_id), ids)
        # Original behavior: unscored candidates are excluded entirely.
        self.assertNotIn(str(unscored.public_id), ids)

    def test_b2b_comparison_with_candidate_ids_scopes_to_company_and_includes_unscored(self):
        user = User.objects.create_user(
            email="b2b-compare@example.com",
            password="testpass123",
            first_name="B2B",
            last_name="User",
            role=Roles.B2B,
            is_verified=True,
        )
        company = Company.objects.create(
            name="Compare Co",
            registration_number="COMPARE-001",
            company_size="11-50",
            industry="Care",
            phone_number="+251900000099",
            country="Ethiopia",
            city="Addis Ababa",
            admin_user=user,
        )
        CompanyEmployerProfile.objects.create(
            user=user,
            company_name=company.name,
            company_registration_number=company.registration_number,
            company_size=company.company_size,
            company=company,
        )
        self.client.force_authenticate(user)

        scored = Candidate.objects.create(
            first_name="Scored",
            last_name="Candidate",
            email="b2b-scored@example.com",
            passport_id="CMP-006",
            job_role="NA",
            core_skills="care",
            preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf",
            created_by=user,
            company=company,
        )
        unscored = Candidate.objects.create(
            first_name="Unscored",
            last_name="Candidate",
            email="b2b-unscored@example.com",
            passport_id="CMP-007",
            job_role="NA",
            core_skills="care",
            preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf",
            created_by=user,
            company=company,
        )
        self._make_summary(
            candidate=scored,
            created_by=user,
            company=company,
            overall_percentage=Decimal("77.00"),
            competencies={"teamwork": 77},
        )

        scored_id, unscored_id = str(scored.public_id), str(unscored.public_id)
        response = self.client.get(
            "/api/v1/dashboard/b2b/candidate-comparison",
            {"candidate_ids": f"{scored_id},{unscored_id}"},
        )

        self.assertEqual(response.status_code, 200)
        by_id = {item["candidate_id"]: item for item in response.data}
        self.assertEqual(set(by_id.keys()), {scored_id, unscored_id})
        self.assertEqual(by_id[scored_id]["scores_by_area"]["Teamwork"], 77.0)


DIMENSION_ORDER = ("SAFETY", "HYGIENE", "COMMUNICATION", "PRACTICAL_TASKS", "BEHAVIORAL")
DIMENSION_LABELS = {
    "SAFETY": "Safety Awareness",
    "HYGIENE": "Hygiene & Cleanliness",
    "COMMUNICATION": "Communication Ability",
    "PRACTICAL_TASKS": "Practical Task Execution",
    "BEHAVIORAL": "Behavioral Indicators",
}


class CandidateComparisonFullFlowApiTests(TestCase):
    """The new role-based Candidate Comparison flow (Select Job Role ->
    Select 2-4 Eligible Candidates -> Compare), distinct from the older
    leaderboard-widget comparison covered by CandidateComparisonApiTests
    above, which this module leaves untouched."""

    def setUp(self):
        self.client = APIClient()

    def _make_candidate(self, *, created_by, company, suffix):
        return Candidate.objects.create(
            first_name=f"Cand{suffix}",
            last_name="Test",
            email=f"cand{suffix}@example.com",
            passport_id=f"CMPF-{suffix}",
            job_role="NA",
            core_skills="care",
            preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf",
            created_by=created_by,
            company=company,
        )

    def _make_scored_candidate(
        self, *, created_by, company, suffix, role_code, dimension_percentages,
        readiness_status="READY", requires_human_review=False, assessed=5, required=5,
        not_applicable=None, rule_set=None, human_review_flags=None, report_extra=None,
    ):
        """Builds a full SessionEvaluationSummary plus an ACTIVE
        EvaluationReport with a hand-crafted report_payload in the exact
        shape EvaluationReportService._build_critical_competency_status
        produces, so build_full_comparison can be exercised end-to-end
        without re-running the full scoring/report-generation pipeline.

        `rule_set`: pass the SAME ScoringRuleSet instance across multiple
        candidates meant to be comparable (the real-world default - one
        active rule set per role) - comparison now only treats candidates
        scored under the current rule set for that role as eligible (see
        _current_rule_set_id), so two independently-created rule sets for
        the same role_code, as this helper used to always do, are
        deliberately treated as two incompatible versions and would make
        the earlier-created candidate silently ineligible."""
        candidate = self._make_candidate(created_by=created_by, company=company, suffix=suffix)
        not_applicable = not_applicable or set()
        config = InterviewConfiguration.objects.create(
            role_name=role_code.replace("_", " ").title(),
            role_code=role_code,
            language="EN",
            evaluation_tier=InterviewEvaluationTier.FULL,
            duration_minutes=45,
            total_questions=1,
            allow_retries=True,
            max_retries=1,
            rubric_version="v2.0",
            question_set_version="v1.2",
        )
        session = InterviewSession.objects.create(
            candidate=candidate,
            organization=company,
            config=config,
            role_name=config.role_name,
            role_code=config.role_code,
            ui_language="EN",
            candidate_language="EN",
            tts_language_code="en-US",
            stt_language_code="en-US",
            total_questions=1,
            evaluation_tier=InterviewEvaluationTier.FULL,
            rubric_version="v2.0",
            question_set_version="v1.2",
            expires_at=InterviewSession.build_expiry(30),
            created_by=created_by,
        )
        evaluation = Evaluation.objects.create(
            session=session,
            candidate=candidate,
            evaluation_type=EvaluationType.INTERVIEW,
            scheduled_date=timezone.now() + timezone.timedelta(days=1),
            duration_minutes=45,
            created_by=created_by,
        )
        if rule_set is None:
            rule_set = ScoringRuleSet.objects.create(
                name=f"Compare Rules {candidate.pk}",
                version="v1",
                role_code=role_code,
                role_name=config.role_name,
                evaluation_tier=InterviewEvaluationTier.FULL,
                is_active=True,
                created_by=created_by,
                company=company,
            )
        competencies_summary = [
            {
                "competency_code": dim,
                "competency_name": DIMENSION_LABELS[dim],
                "percentage": pct,
                "status": "EVALUATED",
                "response_count": 1,
                "completed_response_count": 1,
            }
            for dim, pct in dimension_percentages.items()
        ]
        summary = SessionEvaluationSummary.objects.create(
            evaluation=evaluation,
            session=session,
            candidate=candidate,
            rule_set=rule_set,
            total_score=Decimal("0"),
            max_score=Decimal("100"),
            overall_percentage=Decimal("0"),
            competencies_summary=competencies_summary,
            status=SessionEvaluationSummary.STATUS_EVALUATED,
        )
        critical_competency_status = []
        for dim in DIMENSION_ORDER:
            if dim in not_applicable:
                critical_competency_status.append({
                    "label": DIMENSION_LABELS[dim],
                    "status_label": "N/A",
                    "tone": "neutral",
                    "not_applicable": True,
                    "percentage": 0,
                })
            else:
                critical_competency_status.append({
                    "label": DIMENSION_LABELS[dim],
                    "status_label": "Evaluated",
                    "tone": "positive",
                    "not_applicable": False,
                    "percentage": dimension_percentages.get(dim, 0),
                })
        EvaluationReport.objects.create(
            evaluation=evaluation,
            session=session,
            candidate=candidate,
            report_number=f"RPT-TEST-{candidate.pk}",
            report_status=EvaluationReport.STATUS_ACTIVE,
            readiness_status=readiness_status,
            requires_human_review=requires_human_review,
            human_review_flags=human_review_flags or [],
            report_payload={
                "assessment_context": {
                    "competencies_assessed_count": assessed,
                    "competencies_required_count": required,
                },
                "critical_competency_status": critical_competency_status,
                **(report_extra or {}),
            },
        )
        return candidate, summary

    def _make_rule_set(self, *, created_by, company, role_code):
        """One shared, current ScoringRuleSet for candidates in a test that
        are meant to be comparable - pass its result as `rule_set=` to each
        _make_scored_candidate call for that role."""
        return ScoringRuleSet.objects.create(
            name=f"Compare Rules {role_code} {created_by.pk}",
            version="v1",
            role_code=role_code,
            role_name=role_code.replace("_", " ").title(),
            evaluation_tier=InterviewEvaluationTier.FULL,
            is_active=True,
            created_by=created_by,
            company=company,
        )

    # -- get_comparable_roles / get_eligible_candidates --------------------

    def test_full_assessment_candidates_stay_comparable_when_a_screening_rule_set_exists(self):
        """The approved question bank creates a role's Full rule set and
        then its Screening rule set. Comparison used to treat only the
        newest one per role (Screening) as current, so every Full
        Assessment candidate was silently excluded."""
        from api.dashboard.comparison_services import (
            build_full_comparison, get_comparable_roles, get_eligible_candidates,
        )

        user = User.objects.create_user(
            email="tiers-b2c@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        full_rules = self._make_rule_set(created_by=user, company=None, role_code="driver")
        screening_rules = ScoringRuleSet.objects.create(
            name="Driver Screening", version="v1", role_code="driver", role_name="Driver",
            evaluation_tier=InterviewEvaluationTier.SCREENING, is_active=True, created_by=user,
        )
        a, _ = self._make_scored_candidate(created_by=user, company=None, suffix="tier-a", role_code="driver",
                                           dimension_percentages={"SAFETY": 80}, rule_set=full_rules)
        b, _ = self._make_scored_candidate(created_by=user, company=None, suffix="tier-b", role_code="driver",
                                           dimension_percentages={"SAFETY": 60}, rule_set=full_rules)
        c, _ = self._make_scored_candidate(created_by=user, company=None, suffix="tier-c", role_code="driver",
                                           dimension_percentages={"SAFETY": 70}, rule_set=screening_rules)

        self.assertEqual(get_comparable_roles(owner_type="USER", owner=user)[0]["candidate_count"], 3)
        eligible = {row["candidate_id"] for row in get_eligible_candidates(owner_type="USER", owner=user, role_code="driver")}
        self.assertEqual(eligible, {str(a.public_id), str(b.public_id), str(c.public_id)})

        entries = build_full_comparison(owner_type="USER", owner=user, role_code="driver",
                                        candidate_ids=[str(a.public_id), str(b.public_id)], language="en", actor=user)
        self.assertEqual([e["evaluation_tier"] for e in entries], ["FULL", "FULL"])

    def test_get_comparable_roles_groups_by_role_and_counts_distinct_candidates(self):
        user = User.objects.create_user(
            email="roles-b2c@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        driver_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        self._make_scored_candidate(
            created_by=user, company=None, suffix="r1", role_code="driver",
            dimension_percentages={"SAFETY": 80}, not_applicable={"HYGIENE"}, rule_set=driver_rule_set,
        )
        self._make_scored_candidate(
            created_by=user, company=None, suffix="r2", role_code="driver",
            dimension_percentages={"SAFETY": 70}, not_applicable={"HYGIENE"}, rule_set=driver_rule_set,
        )
        self._make_scored_candidate(
            created_by=user, company=None, suffix="r3", role_code="domestic_worker",
            dimension_percentages={"SAFETY": 60},
        )
        # The role's sessions carry its display name ("Housekeeper" for
        # domestic_worker); the comparison uses it, as the report does.
        InterviewSession.objects.filter(role_code="domestic_worker").update(role_name="Housekeeper")

        roles = get_comparable_roles(owner_type="USER", owner=user)

        by_code = {r["role_code"]: r for r in roles}
        self.assertEqual(by_code["driver"]["candidate_count"], 2)
        self.assertEqual(by_code["domestic_worker"]["candidate_count"], 1)
        self.assertEqual(by_code["driver"]["role_name"], "Driver")
        self.assertEqual(by_code["domestic_worker"]["role_name"], "Housekeeper")

    def test_get_eligible_candidates_excludes_other_roles_and_unscored(self):
        user = User.objects.create_user(
            email="eligible-b2c@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        driver, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="e1", role_code="driver",
            dimension_percentages={"SAFETY": 80}, not_applicable={"HYGIENE"},
        )
        self._make_scored_candidate(
            created_by=user, company=None, suffix="e2", role_code="domestic_worker",
            dimension_percentages={"SAFETY": 80},
        )
        self._make_candidate(created_by=user, company=None, suffix="e3")  # never evaluated

        eligible = get_eligible_candidates(owner_type="USER", owner=user, role_code="driver")

        self.assertEqual([c["candidate_id"] for c in eligible], [str(driver.public_id)])

    # -- build_full_comparison / _competency_rows --------------------------

    def test_build_full_comparison_driver_role_splits_critical_and_excludes_na_dimension(self):
        user = User.objects.create_user(
            email="driver-b2c@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        driver_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        alice, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="d1", role_code="driver",
            dimension_percentages={"SAFETY": 90, "PRACTICAL_TASKS": 80, "BEHAVIORAL": 70, "COMMUNICATION": 60},
            not_applicable={"HYGIENE"}, rule_set=driver_rule_set,
            readiness_status="READY", assessed=4, required=4,
        )
        bob, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="d2", role_code="driver",
            dimension_percentages={"SAFETY": 50, "PRACTICAL_TASKS": 60, "BEHAVIORAL": 85, "COMMUNICATION": 90},
            not_applicable={"HYGIENE"}, rule_set=driver_rule_set,
            readiness_status="PARTIALLY_READY", requires_human_review=True, assessed=3, required=4,
        )

        entries = build_full_comparison(
            owner_type="USER", owner=user, role_code="driver",
            candidate_ids=[str(alice.public_id), str(bob.public_id)],
            language="en", actor=user,
        )

        self.assertEqual(len(entries), 2)
        alice_entry = next(e for e in entries if e["candidate_id"] == str(alice.public_id))
        bob_entry = next(e for e in entries if e["candidate_id"] == str(bob.public_id))

        self.assertEqual(alice_entry["readiness_display"], "Ready")
        self.assertEqual(alice_entry["assessment_coverage"], 100)
        self.assertFalse(alice_entry["requires_human_review"])

        self.assertEqual(bob_entry["readiness_display"], "Partially Ready")
        self.assertEqual(bob_entry["assessment_coverage"], 75)
        # An AI-Led result: its technical issue or hold is flagged for
        # attention, never as a human review (Option B, 17 Dec 2026).
        self.assertFalse(bob_entry["requires_human_review"])
        self.assertTrue(bob_entry["result_attention"])

        labels = {row["label"] for row in alice_entry["competencies"]}
        self.assertNotIn(DIMENSION_LABELS["HYGIENE"], labels)
        self.assertEqual(len(alice_entry["competencies"]), 4)

        classification_by_dim = {row["dimension_key"]: row["classification"] for row in alice_entry["competencies"]}
        self.assertEqual(classification_by_dim["SAFETY"], "CRITICAL")
        self.assertEqual(classification_by_dim["PRACTICAL_TASKS"], "CRITICAL")
        self.assertEqual(classification_by_dim["BEHAVIORAL"], "NON_CRITICAL")
        self.assertEqual(classification_by_dim["COMMUNICATION"], "NON_CRITICAL")

    def test_build_full_comparison_names_competencies_in_the_viewers_language(self):
        """Reports written in English, compared by an Arabic viewer: every
        competency name, and the key differences that quote them, are in
        Arabic - never the English label stored in the report."""
        from api.reports.services import EvaluationReportService

        user = User.objects.create_user(
            email="driver-ar-viewer@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        alice, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="ar1", role_code="driver",
            dimension_percentages={"SAFETY": 90, "PRACTICAL_TASKS": 80, "BEHAVIORAL": 70, "COMMUNICATION": 60},
            not_applicable={"HYGIENE"}, rule_set=rule_set,
        )
        bob, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="ar2", role_code="driver",
            dimension_percentages={"SAFETY": 50, "PRACTICAL_TASKS": 60, "BEHAVIORAL": 85, "COMMUNICATION": 90},
            not_applicable={"HYGIENE"}, rule_set=rule_set,
        )

        entries = build_full_comparison(
            owner_type="USER", owner=user, role_code="driver",
            candidate_ids=[str(alice.public_id), str(bob.public_id)],
            language="ar", actor=user,
        )

        arabic = set(EvaluationReportService.CANONICAL_COMPETENCY_DIMENSIONS_AR)
        for entry in entries:
            self.assertTrue(entry["competencies"])
            for row in entry["competencies"]:
                self.assertIn(row["label"], arabic)
        differences = compute_key_differences(entries, language="ar")
        self.assertTrue(differences)
        for diff in differences:
            self.assertIn(diff["label"], arabic)
            for english in EvaluationReportService.CANONICAL_COMPETENCY_DIMENSIONS:
                self.assertNotIn(english, diff["text"])

    def test_build_full_comparison_non_driver_role_shows_required_only_no_fabricated_split(self):
        user = User.objects.create_user(
            email="domestic-b2c@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        dw_rule_set = self._make_rule_set(created_by=user, company=None, role_code="domestic_worker")
        alice, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="n1", role_code="domestic_worker",
            dimension_percentages={"SAFETY": 90, "PRACTICAL_TASKS": 80, "BEHAVIORAL": 70}, rule_set=dw_rule_set,
        )
        bob, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="n2", role_code="domestic_worker",
            dimension_percentages={"SAFETY": 60, "PRACTICAL_TASKS": 95, "BEHAVIORAL": 65}, rule_set=dw_rule_set,
        )

        entries = build_full_comparison(
            owner_type="USER", owner=user, role_code="domestic_worker",
            candidate_ids=[str(alice.public_id), str(bob.public_id)],
            language="en", actor=user,
        )

        alice_entry = next(e for e in entries if e["candidate_id"] == str(alice.public_id))
        # domestic_worker has no ROLE_COMPETENCY_CONFIG entry, so no
        # dimension may show a fabricated Critical/Non-Critical split -
        # only HYGIENE/COMMUNICATION are excluded (not required for this
        # role), and the 3 remaining dimensions all read "REQUIRED".
        labels = {row["label"] for row in alice_entry["competencies"]}
        self.assertNotIn(DIMENSION_LABELS["HYGIENE"], labels)
        self.assertNotIn(DIMENSION_LABELS["COMMUNICATION"], labels)
        self.assertEqual(len(alice_entry["competencies"]), 3)
        self.assertTrue(all(row["classification"] == "REQUIRED" for row in alice_entry["competencies"]))

    def test_build_full_comparison_skips_candidate_without_scored_evaluation_under_role(self):
        user = User.objects.create_user(
            email="skip-b2c@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        alice, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="s1", role_code="driver",
            dimension_percentages={"SAFETY": 90, "PRACTICAL_TASKS": 80, "BEHAVIORAL": 70, "COMMUNICATION": 60},
            not_applicable={"HYGIENE"},
        )
        unrelated = self._make_candidate(created_by=user, company=None, suffix="s2")

        entries = build_full_comparison(
            owner_type="USER", owner=user, role_code="driver",
            candidate_ids=[str(alice.public_id), str(unrelated.public_id)],
            language="en", actor=user,
        )

        self.assertEqual([e["candidate_id"] for e in entries], [str(alice.public_id)])

    # -- compute_key_differences --------------------------------------------

    def test_compute_key_differences_prioritizes_critical_and_reports_correct_best_worst(self):
        user = User.objects.create_user(
            email="diff-b2c@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        diff_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        alice, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="k1", role_code="driver",
            dimension_percentages={"SAFETY": 95, "PRACTICAL_TASKS": 60, "BEHAVIORAL": 55, "COMMUNICATION": 90},
            not_applicable={"HYGIENE"}, rule_set=diff_rule_set,
        )
        bob, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="k2", role_code="driver",
            dimension_percentages={"SAFETY": 40, "PRACTICAL_TASKS": 58, "BEHAVIORAL": 90, "COMMUNICATION": 50},
            not_applicable={"HYGIENE"}, rule_set=diff_rule_set,
        )
        entries = build_full_comparison(
            owner_type="USER", owner=user, role_code="driver",
            candidate_ids=[str(alice.public_id), str(bob.public_id)],
            language="en", actor=user,
        )

        differences = compute_key_differences(entries, language="en")

        # SAFETY (CRITICAL, spread 55) must outrank COMMUNICATION
        # (NON_CRITICAL, spread 40) even though both are large spreads.
        self.assertEqual(differences[0]["label"], DIMENSION_LABELS["SAFETY"])
        self.assertIn("95%", differences[0]["text"])
        self.assertIn("40%", differences[0]["text"])

    # -- Candidate Comparison clarification (1 Dec 2026) ----------------------

    def _hotel_pair(self, *, flags_b, suffix):
        """Two Hotel Housekeeper candidates as in the manager's example:
        A strong in Communication (100), B with a Communication gap (50)
        whose report recorded only the below-threshold flag (or `flags_b`)."""
        user = User.objects.create_user(
            email=f"hotel-{suffix}@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        rule_set = self._make_rule_set(created_by=user, company=None, role_code="hotel_housekeeper")
        scores_a = {"SAFETY": 100, "HYGIENE": 100, "COMMUNICATION": 100, "PRACTICAL_TASKS": 93, "BEHAVIORAL": 100}
        scores_b = {"SAFETY": 100, "HYGIENE": 100, "COMMUNICATION": 50, "PRACTICAL_TASKS": 100, "BEHAVIORAL": 100}
        a, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix=f"{suffix}a", role_code="hotel_housekeeper",
            dimension_percentages=scores_a, rule_set=rule_set,
        )
        b, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix=f"{suffix}b", role_code="hotel_housekeeper",
            dimension_percentages=scores_b, rule_set=rule_set, readiness_status="PARTIALLY_READY",
            requires_human_review=True, human_review_flags=flags_b,
            report_extra={
                "competency_breakdown": [{
                    "competency_code": "COMMUNICATION", "competency_name": "Communication Ability",
                    "percentage": 50, "status": "BELOW_THRESHOLD", "assessment_status": "BELOW_THRESHOLD",
                }],
                # A report written before the full Improvement Plan.
                "improvement_plan": [{
                    "gap": "Communication Ability requires additional communication support.",
                    "priority": "Medium", "competency": "Communication Ability",
                    "recommended_action": "Focused training",
                }],
            },
        )
        from unittest.mock import patch

        # The GOV2.0 Hotel Housekeeper profile, as on production.
        profile = {
            "SAFETY": "CRITICAL", "HYGIENE": "CRITICAL", "COMMUNICATION": "NON_CRITICAL",
            "PRACTICAL_TASKS": "CRITICAL", "BEHAVIORAL": "NON_CRITICAL",
        }
        with patch("api.evaluations.certificate_services.role_competency_config", return_value=profile):
            return build_full_comparison(
                owner_type="USER", owner=user, role_code="hotel_housekeeper",
                candidate_ids=[str(a.public_id), str(b.public_id)], language="en", actor=user,
            )

    GAP_FLAG = {
        "flag_type": "below_threshold_competency", "severity": "medium", "source": "scoring_engine",
        "message": "Communication Ability is below the required threshold.", "requires_review": True,
    }

    def test_a_competency_gap_alone_is_not_a_human_review(self):
        entries = self._hotel_pair(flags_b=[self.GAP_FLAG], suffix="gap")
        b = entries[1]
        self.assertFalse(b["requires_human_review"])
        self.assertEqual(b["human_review"]["reasons"], [])

    def test_a_real_trigger_shows_why_and_what_to_review(self):
        flag = {
            "flag_type": "translation_issue", "severity": "medium", "source": "translation",
            "message": "Translation service timed out for question 4.", "requires_review": True,
        }
        entries = self._hotel_pair(flags_b=[self.GAP_FLAG, flag], suffix="real")
        review = entries[1]["human_review"]
        # AI-Led (17 Dec 2026): a technical issue, not a human review.
        self.assertFalse(review["required"])
        self.assertEqual((review["status"], review["attention"]), ("TECHNICAL_ISSUE", True))
        self.assertEqual(review["status_display"], "Technical issue recorded")
        self.assertNotIn("human review", str(review).lower())
        self.assertEqual(len(review["reasons"]), 1)
        self.assertIn("translation", review["reasons"][0]["reason"])
        self.assertIn("question 4", review["reasons"][0]["details"][0])
        self.assertTrue(review["reasons"][0]["review"])
        self.assertEqual(review["review_record"]["display"], "Fully automatic AI-Led Assessment result.")
        self.assertEqual(review["review_record"]["label"], "Result Processing")

    def test_a_failed_required_point_is_not_a_human_review_hr01(self):
        flags = [self.GAP_FLAG, {
            "flag_type": "missing_required_indicator", "severity": "high", "source": "scoring_engine",
            "message": "Additional evidence is required for assessment question 4.", "requires_review": True,
        }, {
            "flag_type": "critical_failure", "severity": "high", "source": "scoring_engine",
            "message": "Required readiness evidence was not met for Communication Ability.", "requires_review": True,
        }]
        b = self._hotel_pair(flags_b=flags, suffix="hr01")[1]
        self.assertFalse(b["requires_human_review"])
        self.assertEqual(b["human_review"]["status"], "NOT_REVIEWED")
        self.assertEqual(b["human_review"]["status_display"], "Fully automatic AI-Led Assessment result.")
        self.assertEqual(b["human_review"]["reasons"], [])

    def test_the_gap_gets_a_specific_role_training_recommendation(self):
        from api.reports import training_recommendations as training

        entries = self._hotel_pair(flags_b=[self.GAP_FLAG], suffix="dev")
        a, b = entries
        self.assertEqual(a["development"], [])
        self.assertEqual([item["dimension_key"] for item in b["development"]], ["COMMUNICATION"])
        item = b["development"][0]
        self.assertIn("supervisor instructions", item["training"])
        self.assertIn("reporting workplace issues", item["training_focus"])
        self.assertNotIn("Consider Training", item["training"])
        self.assertIn("Reassess", item["next_step"])
        self.assertEqual(item["status_display"], training.STATUS_DISPLAY[0])
        self.assertIn(item["priority"], {"High", "Medium", "Low"})

    def test_labels_difference_column_and_findings_agree(self):
        entries = self._hotel_pair(flags_b=[self.GAP_FLAG], suffix="lbl")
        self.assertEqual([e["label"] for e in entries], ["Candidate A", "Candidate B"])
        rows = {row["dimension_key"]: row for row in competency_comparison_rows(entries)}
        comm = rows["COMMUNICATION"]
        self.assertEqual([c["value"] for c in comm["cells"]], [100, 50])
        self.assertEqual([c["gap"] for c in comm["cells"]], [False, True])
        self.assertEqual(comm["difference_display"], "Candidate A +50 pts")
        self.assertEqual(rows["PRACTICAL_TASKS"]["difference_display"], "Candidate B +7 pts")
        self.assertEqual(rows["SAFETY"]["difference_display"], "No difference")
        texts = [d["text"] for d in compute_key_differences(entries)]
        self.assertIn("Candidate A demonstrated stronger Communication Ability (100%) than Candidate B (50%).", texts)
        self.assertIn("Candidate B demonstrated stronger Practical Task Execution (100%) than Candidate A (93%).", texts)
        for text in texts:
            self.assertNotIn("highest", text)

    def test_comparison_pdf_renders_every_required_section(self):
        from api.dashboard.comparison_pdf_services import render_comparison_pdf
        from api.dashboard.comparison_services import comparison_header, comparison_limitations

        for language in ("en", "ar"):
            entries = self._hotel_pair(flags_b=[self.GAP_FLAG], suffix=f"pdf{language}")
            pdf = render_comparison_pdf(
                role_name="Hotel Housekeeper", entries=entries,
                key_differences=compute_key_differences(entries, language=language),
                limitations=comparison_limitations(entries, language=language), language=language,
                competency_rows=competency_comparison_rows(entries, language),
                header=comparison_header(entries, generated_at=timezone.now()),
            )
            self.assertTrue(pdf.startswith(b"%PDF"))

    def test_compute_key_differences_returns_empty_for_single_candidate(self):
        self.assertEqual(compute_key_differences([{"candidate_name": "Solo", "competencies": []}]), [])

    # -- B2B/B2C endpoint integration ---------------------------------------

    def test_b2b_comparison_roles_endpoint_scopes_to_requesting_company_only(self):
        user_a = User.objects.create_user(
            email="b2b-roles-a@example.com", password="testpass123",
            first_name="A", last_name="Co", role=Roles.B2B, is_verified=True,
        )
        company_a = Company.objects.create(
            name="Company A", registration_number="ROLES-A", company_size="11-50",
            industry="Care", phone_number="+251900000001", country="Ethiopia",
            city="Addis Ababa", admin_user=user_a,
        )
        CompanyEmployerProfile.objects.create(
            user=user_a, company_name=company_a.name,
            company_registration_number=company_a.registration_number,
            company_size=company_a.company_size, company=company_a,
        )
        user_b = User.objects.create_user(
            email="b2b-roles-b@example.com", password="testpass123",
            first_name="B", last_name="Co", role=Roles.B2B, is_verified=True,
        )
        company_b = Company.objects.create(
            name="Company B", registration_number="ROLES-B", company_size="11-50",
            industry="Care", phone_number="+251900000002", country="Ethiopia",
            city="Addis Ababa", admin_user=user_b,
        )
        CompanyEmployerProfile.objects.create(
            user=user_b, company_name=company_b.name,
            company_registration_number=company_b.registration_number,
            company_size=company_b.company_size, company=company_b,
        )
        self._make_scored_candidate(
            created_by=user_a, company=company_a, suffix="ca1", role_code="driver",
            dimension_percentages={"SAFETY": 80}, not_applicable={"HYGIENE"},
        )

        self.client.force_authenticate(user_b)
        response = self.client.get("/api/v1/dashboard/b2b/candidate-comparison/roles")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_b2b_comparison_full_endpoint_rejects_out_of_range_candidate_count(self):
        user = User.objects.create_user(
            email="b2b-range@example.com", password="testpass123",
            first_name="B2B", last_name="User", role=Roles.B2B, is_verified=True,
        )
        company = Company.objects.create(
            name="Range Co", registration_number="RANGE-001", company_size="11-50",
            industry="Care", phone_number="+251900000003", country="Ethiopia",
            city="Addis Ababa", admin_user=user,
        )
        CompanyEmployerProfile.objects.create(
            user=user, company_name=company.name,
            company_registration_number=company.registration_number,
            company_size=company.company_size, company=company,
        )
        alice, _ = self._make_scored_candidate(
            created_by=user, company=company, suffix="rg1", role_code="driver",
            dimension_percentages={"SAFETY": 80}, not_applicable={"HYGIENE"},
        )
        self.client.force_authenticate(user)

        too_few = self.client.get(
            "/api/v1/dashboard/b2b/candidate-comparison/full",
            {"role_code": "driver", "candidate_ids": str(alice.public_id)},
        )
        self.assertEqual(too_few.status_code, 400)

        missing_role = self.client.get(
            "/api/v1/dashboard/b2b/candidate-comparison/full",
            {"candidate_ids": f"{alice.public_id},{alice.public_id}"},
        )
        self.assertEqual(missing_role.status_code, 400)

    def test_b2c_comparison_full_endpoint_returns_expected_shape(self):
        user = User.objects.create_user(
            email="b2c-full@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        full_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        alice, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="f1", role_code="driver",
            dimension_percentages={"SAFETY": 90, "PRACTICAL_TASKS": 80, "BEHAVIORAL": 70, "COMMUNICATION": 60},
            not_applicable={"HYGIENE"}, rule_set=full_rule_set,
        )
        bob, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="f2", role_code="driver",
            dimension_percentages={"SAFETY": 50, "PRACTICAL_TASKS": 60, "BEHAVIORAL": 85, "COMMUNICATION": 90},
            not_applicable={"HYGIENE"}, rule_set=full_rule_set,
        )
        self.client.force_authenticate(user)

        response = self.client.get(
            "/api/v1/dashboard/b2c/candidate-comparison/full",
            {"role_code": "driver", "candidate_ids": f"{alice.public_id},{bob.public_id}"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["role_code"], "driver")
        self.assertEqual(response.data["role_name"], "Driver")
        self.assertEqual(len(response.data["candidates"]), 2)
        self.assertTrue(len(response.data["key_differences"]) >= 1)

    def test_b2c_comparison_pdf_endpoint_returns_pdf(self):
        user = User.objects.create_user(
            email="b2c-pdf@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        pdf_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        alice, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="p1", role_code="driver",
            dimension_percentages={"SAFETY": 90, "PRACTICAL_TASKS": 80, "BEHAVIORAL": 70, "COMMUNICATION": 60},
            not_applicable={"HYGIENE"}, rule_set=pdf_rule_set,
        )
        bob, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="p2", role_code="driver",
            dimension_percentages={"SAFETY": 50, "PRACTICAL_TASKS": 60, "BEHAVIORAL": 85, "COMMUNICATION": 90},
            not_applicable={"HYGIENE"}, rule_set=pdf_rule_set,
        )
        self.client.force_authenticate(user)

        response = self.client.get(
            "/api/v1/dashboard/b2c/candidate-comparison/pdf",
            {"role_code": "driver", "candidate_ids": f"{alice.public_id},{bob.public_id}"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_b2c_comparison_eligible_candidates_requires_role_code(self):
        user = User.objects.create_user(
            email="b2c-eligreq@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        self.client.force_authenticate(user)

        response = self.client.get("/api/v1/dashboard/b2c/candidate-comparison/eligible-candidates")

        self.assertEqual(response.status_code, 400)

    # -- Admin / Superadmin endpoint integration -----------------------------

    def _make_admin_comparison_fixture(self):
        """One B2B company and one B2C user, each with two comparable
        driver candidates, plus an admin and a superadmin."""
        b2b_user = User.objects.create_user(
            email="adm-cmp-b2b@example.com", password="testpass123",
            first_name="B2B", last_name="Owner", role=Roles.B2B, is_verified=True,
        )
        company = Company.objects.create(
            name="Admin Compare Co", registration_number="ADM-CMP-1", company_size="11-50",
            industry="Care", phone_number="+251900000009", country="Ethiopia",
            city="Addis Ababa", admin_user=b2b_user,
        )
        b2c_user = User.objects.create_user(
            email="adm-cmp-b2c@example.com", password="testpass123",
            first_name="Solo", last_name="Sponsor", role=Roles.B2C, is_verified=True,
        )
        dims = {"SAFETY": 90, "PRACTICAL_TASKS": 80, "BEHAVIORAL": 70, "COMMUNICATION": 60}
        other_dims = {"SAFETY": 50, "PRACTICAL_TASKS": 60, "BEHAVIORAL": 85, "COMMUNICATION": 90}

        company_rules = self._make_rule_set(created_by=b2b_user, company=company, role_code="driver")
        co_a, _ = self._make_scored_candidate(
            created_by=b2b_user, company=company, suffix="adm1", role_code="driver",
            dimension_percentages=dims, not_applicable={"HYGIENE"}, rule_set=company_rules,
        )
        co_b, _ = self._make_scored_candidate(
            created_by=b2b_user, company=company, suffix="adm2", role_code="driver",
            dimension_percentages=other_dims, not_applicable={"HYGIENE"}, rule_set=company_rules,
        )
        user_rules = self._make_rule_set(created_by=b2c_user, company=None, role_code="driver")
        b2c_a, _ = self._make_scored_candidate(
            created_by=b2c_user, company=None, suffix="adm3", role_code="driver",
            dimension_percentages=dims, not_applicable={"HYGIENE"}, rule_set=user_rules,
        )
        b2c_b, _ = self._make_scored_candidate(
            created_by=b2c_user, company=None, suffix="adm4", role_code="driver",
            dimension_percentages=other_dims, not_applicable={"HYGIENE"}, rule_set=user_rules,
        )
        admin = User.objects.create_user(
            email="adm-cmp-admin@example.com", password="testpass123",
            first_name="Ad", last_name="Min", role=Roles.ADMIN, is_verified=True,
        )
        superadmin = User.objects.create_user(
            email="adm-cmp-super@example.com", password="testpass123",
            first_name="Super", last_name="Admin", role=Roles.SUPERADMIN, is_verified=True,
        )
        return {
            "company": company, "b2c_user": b2c_user, "b2b_user": b2b_user,
            "company_candidates": (co_a, co_b), "b2c_candidates": (b2c_a, b2c_b),
            "admin": admin, "superadmin": superadmin,
        }

    def test_admin_comparison_accounts_lists_companies_and_b2c_users_with_scored_candidates(self):
        f = self._make_admin_comparison_fixture()
        self.client.force_authenticate(f["admin"])

        response = self.client.get("/api/v1/dashboard/admin/candidate-comparison/accounts")

        self.assertEqual(response.status_code, 200)
        accounts = {(a["owner_type"], a["owner_id"]) for a in response.data}
        self.assertEqual(accounts, {
            ("COMPANY", str(f["company"].public_id)),
            ("USER", str(f["b2c_user"].public_id)),
        })
        self.assertEqual({a["candidate_count"] for a in response.data}, {2})

    def test_admin_comparison_accounts_skips_accounts_with_nothing_comparable(self):
        f = self._make_admin_comparison_fixture()
        stale_owner = User.objects.create_user(
            email="adm-cmp-stale@example.com", password="testpass123",
            first_name="Stale", last_name="Owner", role=Roles.B2C, is_verified=True,
        )
        retired_rules = ScoringRuleSet.objects.create(
            name="Retired driver rules", version="v0", role_code="driver", role_name="Driver",
            evaluation_tier=InterviewEvaluationTier.FULL, is_active=False, created_by=stale_owner,
        )
        self._make_scored_candidate(
            created_by=stale_owner, company=None, suffix="adm5", role_code="driver",
            dimension_percentages={"SAFETY": 70}, not_applicable={"HYGIENE"}, rule_set=retired_rules,
        )
        self.client.force_authenticate(f["admin"])

        response = self.client.get("/api/v1/dashboard/admin/candidate-comparison/accounts")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(str(stale_owner.public_id), {a["owner_id"] for a in response.data})

    def test_admin_comparison_flow_is_scoped_to_the_selected_account(self):
        f = self._make_admin_comparison_fixture()
        self.client.force_authenticate(f["superadmin"])
        company_scope = {"owner_type": "COMPANY", "owner_id": str(f["company"].public_id)}

        roles = self.client.get("/api/v1/dashboard/admin/candidate-comparison/roles", company_scope)
        self.assertEqual(roles.status_code, 200)
        self.assertEqual([(r["role_code"], r["candidate_count"]) for r in roles.data], [("driver", 2)])

        eligible = self.client.get(
            "/api/v1/dashboard/admin/candidate-comparison/eligible-candidates",
            {**company_scope, "role_code": "driver"},
        )
        self.assertEqual(eligible.status_code, 200)
        self.assertEqual(
            {c["candidate_id"] for c in eligible.data},
            {str(c.public_id) for c in f["company_candidates"]},
        )

        # A B2C user's candidate passed under the company scope is dropped.
        co_a, _ = f["company_candidates"]
        b2c_a, _ = f["b2c_candidates"]
        full = self.client.get(
            "/api/v1/dashboard/admin/candidate-comparison/full",
            {**company_scope, "role_code": "driver", "candidate_ids": f"{co_a.public_id},{b2c_a.public_id}"},
        )
        self.assertEqual(full.status_code, 200)
        self.assertEqual([e["candidate_id"] for e in full.data["candidates"]], [str(co_a.public_id)])

    def test_admin_comparison_full_and_pdf_for_b2c_account(self):
        f = self._make_admin_comparison_fixture()
        self.client.force_authenticate(f["admin"])
        a, b = f["b2c_candidates"]
        params = {
            "owner_type": "USER", "owner_id": str(f["b2c_user"].public_id),
            "role_code": "driver", "candidate_ids": f"{a.public_id},{b.public_id}",
        }

        full = self.client.get("/api/v1/dashboard/admin/candidate-comparison/full", params)
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.data["role_name"], "Driver")
        self.assertEqual(len(full.data["candidates"]), 2)
        self.assertTrue(len(full.data["key_differences"]) >= 1)

        pdf = self.client.get("/api/v1/dashboard/admin/candidate-comparison/pdf", params)
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b"%PDF"))

        from api.audit.models import AuditLog
        self.assertEqual(
            sorted(AuditLog.objects.filter(user=f["admin"]).values_list("action", flat=True)),
            ["EXPORT_CANDIDATE_COMPARISON", "VIEW_CANDIDATE_COMPARISON"],
        )

    def test_admin_comparison_rejects_missing_or_invalid_account(self):
        f = self._make_admin_comparison_fixture()
        self.client.force_authenticate(f["admin"])
        url = "/api/v1/dashboard/admin/candidate-comparison/roles"

        self.assertEqual(self.client.get(url).status_code, 400)
        self.assertEqual(self.client.get(url, {"owner_type": "COMPANY", "owner_id": "not-an-id"}).status_code, 404)
        # A B2B user is never a comparison owner on their own - only their company is.
        self.assertEqual(
            self.client.get(url, {"owner_type": "USER", "owner_id": str(f["b2b_user"].public_id)}).status_code,
            404,
        )

    def test_admin_comparison_endpoints_forbid_non_admins(self):
        f = self._make_admin_comparison_fixture()
        for user in (f["b2b_user"], f["b2c_user"]):
            self.client.force_authenticate(user)
            response = self.client.get("/api/v1/dashboard/admin/candidate-comparison/accounts")
            self.assertEqual(response.status_code, 403)

    # -- assessment-version compatibility (spec item 2) ----------------------
    # Nothing in the data model retires an older ScoringRuleSet once a newer
    # one is added for the same role (is_active is never auto-flipped), so
    # these lock down that Candidate Comparison itself refuses to mix a
    # candidate scored under a superseded rule set in with one scored under
    # the role's current rule set - matching exactly what a brand-new
    # evaluation would be scored against today (ScoringService._resolve_rule_set).

    def test_get_eligible_candidates_excludes_a_candidate_scored_under_a_superseded_rule_set(self):
        user = User.objects.create_user(
            email="version-eligible-b2c@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        old_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        stale, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="v1", role_code="driver",
            dimension_percentages={"SAFETY": 80}, not_applicable={"HYGIENE"}, rule_set=old_rule_set,
        )
        # A later rule-set change for the same role, created after `stale`
        # was already scored - exactly the real-world "rules updated since
        # this candidate's assessment" scenario.
        new_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        current, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="v2", role_code="driver",
            dimension_percentages={"SAFETY": 75}, not_applicable={"HYGIENE"}, rule_set=new_rule_set,
        )

        eligible = get_eligible_candidates(owner_type="USER", owner=user, role_code="driver")

        self.assertEqual([c["candidate_id"] for c in eligible], [str(current.public_id)])

    def test_get_comparable_roles_does_not_count_a_candidate_on_a_superseded_rule_set(self):
        user = User.objects.create_user(
            email="version-roles-b2c@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        old_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        self._make_scored_candidate(
            created_by=user, company=None, suffix="vr1", role_code="driver",
            dimension_percentages={"SAFETY": 80}, not_applicable={"HYGIENE"}, rule_set=old_rule_set,
        )
        new_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        self._make_scored_candidate(
            created_by=user, company=None, suffix="vr2", role_code="driver",
            dimension_percentages={"SAFETY": 75}, not_applicable={"HYGIENE"}, rule_set=new_rule_set,
        )

        roles = get_comparable_roles(owner_type="USER", owner=user)

        by_code = {r["role_code"]: r for r in roles}
        self.assertEqual(by_code["driver"]["candidate_count"], 1)

    def test_build_full_comparison_excludes_a_stale_rule_set_candidate_even_if_explicitly_requested(self):
        """Defense in depth: even if a caller passes the stale candidate's
        id directly (bypassing step 2's eligible-candidates list), the
        comparison itself must still never place them alongside a
        current-rule-set candidate."""
        user = User.objects.create_user(
            email="version-build-b2c@example.com", password="testpass123",
            first_name="B2C", last_name="User", role=Roles.B2C, is_verified=True,
        )
        old_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        stale, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="vb1", role_code="driver",
            dimension_percentages={"SAFETY": 80}, not_applicable={"HYGIENE"}, rule_set=old_rule_set,
        )
        new_rule_set = self._make_rule_set(created_by=user, company=None, role_code="driver")
        current, _ = self._make_scored_candidate(
            created_by=user, company=None, suffix="vb2", role_code="driver",
            dimension_percentages={"SAFETY": 75}, not_applicable={"HYGIENE"}, rule_set=new_rule_set,
        )

        entries = build_full_comparison(
            owner_type="USER", owner=user, role_code="driver",
            candidate_ids=[str(stale.public_id), str(current.public_id)],
            language="en", actor=user,
        )

        self.assertEqual([e["candidate_id"] for e in entries], [str(current.public_id)])


class DashboardParityChartsApiTests(TestCase):
    """B2B and B2C dashboards each grew a few charts the other side lacked
    (language distribution, evaluation trend, and monthly activity on B2B
    only; job-role distribution and evaluation time-of-day on B2C only).
    These cover the new endpoints added to close that gap, scoped
    correctly (a company's/user's own data only)."""

    def setUp(self):
        self.client = APIClient()

    def _make_candidate(self, *, owner, company=None, job_role="NA", language="EN", email):
        return Candidate.objects.create(
            first_name="Test",
            last_name="Candidate",
            email=email,
            passport_id=f"CMP-{email}",
            job_role=job_role,
            core_skills="care",
            preferred_language=language,
            passport_document="candidates/documents/passport/test.pdf",
            created_by=owner,
            company=company,
        )

    def _make_evaluation(self, *, candidate, owner, company=None, status="SCHEDULED",
                          scheduled_date=None, certificate_status="NOT_ISSUED"):
        # Evaluation.save() always overwrites candidate_preferred_language
        # (and job_role/company) from the linked Candidate on creation - set
        # those on the Candidate via _make_candidate(), not here.
        return Evaluation.objects.create(
            candidate=candidate,
            evaluation_type="INTERVIEW",
            status=status,
            scheduled_date=scheduled_date or timezone.now(),
            duration_minutes=45,
            candidate_first_name=candidate.first_name,
            candidate_last_name=candidate.last_name,
            candidate_email=candidate.email,
            candidate_passport_id=candidate.passport_id,
            candidate_job_role=candidate.job_role,
            candidate_preferred_language=candidate.preferred_language,
            certificate_status=certificate_status,
            created_by=owner,
            company=company,
        )

    def _make_b2c_user(self, email):
        return User.objects.create_user(
            email=email, password="testpass123", first_name="B2C", last_name="User",
            role=Roles.B2C, is_verified=True,
        )

    def _make_b2b_user_and_company(self, email, company_name, reg_number):
        user = User.objects.create_user(
            email=email, password="testpass123", first_name="B2B", last_name="User",
            role=Roles.B2B, is_verified=True,
        )
        company = Company.objects.create(
            name=company_name, registration_number=reg_number, company_size="11-50",
            industry="Care", phone_number="+251900000099", country="Ethiopia",
            city="Addis Ababa", admin_user=user,
        )
        CompanyEmployerProfile.objects.create(
            user=user, company_name=company.name,
            company_registration_number=company.registration_number,
            company_size=company.company_size, company=company,
        )
        return user, company

    def test_b2c_language_distribution_scopes_to_own_candidates(self):
        user = self._make_b2c_user("b2c-lang@example.com")
        other_user = self._make_b2c_user("b2c-lang-other@example.com")
        self.client.force_authenticate(user)

        c1 = self._make_candidate(owner=user, language="EN", email="lang1@example.com")
        c2 = self._make_candidate(owner=user, language="EN", email="lang2@example.com")
        c3 = self._make_candidate(owner=user, language="AR", email="lang3@example.com")
        self._make_evaluation(candidate=c1, owner=user)
        self._make_evaluation(candidate=c2, owner=user)
        self._make_evaluation(candidate=c3, owner=user)

        # Belongs to a different B2C user entirely - must not leak in.
        other_candidate = self._make_candidate(owner=other_user, language="AR", email="lang-other@example.com")
        self._make_evaluation(candidate=other_candidate, owner=other_user)

        response = self.client.get("/api/v1/dashboard/b2c/language-distribution")

        self.assertEqual(response.status_code, 200)
        by_lang = {item["language"]: item for item in response.data}
        self.assertEqual(by_lang["EN"]["count"], 2)
        self.assertEqual(by_lang["AR"]["count"], 1)
        self.assertEqual(by_lang["EN"]["percentage"], 66.67)

    def test_b2c_evaluation_trend_counts_by_status(self):
        user = self._make_b2c_user("b2c-trend@example.com")
        self.client.force_authenticate(user)

        c1 = self._make_candidate(owner=user, email="trend1@example.com")
        c2 = self._make_candidate(owner=user, email="trend2@example.com")
        c3 = self._make_candidate(owner=user, email="trend3@example.com")
        self._make_evaluation(candidate=c1, owner=user, status="SCHEDULED")
        self._make_evaluation(candidate=c2, owner=user, status="COMPLETED")
        self._make_evaluation(candidate=c3, owner=user, status="CANCELLED")

        response = self.client.get("/api/v1/dashboard/b2c/evaluation-trend")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        today = response.data[0]
        self.assertEqual(today["scheduled_count"], 1)
        self.assertEqual(today["completed_count"], 1)
        self.assertEqual(today["cancelled_count"], 1)

    def test_b2c_monthly_activity_counts_candidates_evaluations_and_certificates(self):
        user = self._make_b2c_user("b2c-monthly@example.com")
        self.client.force_authenticate(user)

        c1 = self._make_candidate(owner=user, email="monthly1@example.com")
        c2 = self._make_candidate(owner=user, email="monthly2@example.com")
        self._make_evaluation(
            candidate=c1, owner=user, status="COMPLETED", certificate_status="ISSUED",
        )

        response = self.client.get("/api/v1/dashboard/b2c/monthly-activity")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        month = response.data[0]
        self.assertEqual(month["candidates_added"], 2)
        self.assertEqual(month["evaluations_completed"], 1)
        self.assertEqual(month["certificates_issued"], 1)

    def test_b2b_job_role_distribution_scopes_to_company(self):
        user, company = self._make_b2b_user_and_company(
            "b2b-role@example.com", "Role Co", "ROLE-001",
        )
        other_user, other_company = self._make_b2b_user_and_company(
            "b2b-role-other@example.com", "Other Role Co", "ROLE-002",
        )
        self.client.force_authenticate(user)

        self._make_candidate(owner=user, company=company, job_role="NA", email="role1@example.com")
        self._make_candidate(owner=user, company=company, job_role="NA", email="role2@example.com")
        self._make_candidate(owner=user, company=company, job_role="DR", email="role3@example.com")
        # A different company's candidate - must not leak in.
        self._make_candidate(
            owner=other_user, company=other_company, job_role="DR", email="role-other@example.com",
        )

        response = self.client.get("/api/v1/dashboard/b2b/job-role-distribution")

        self.assertEqual(response.status_code, 200)
        by_role = {item["job_role"]: item for item in response.data}
        self.assertEqual(by_role["NA"]["count"], 2)
        self.assertEqual(by_role["DR"]["count"], 1)
        self.assertEqual(by_role["NA"]["percentage"], 66.67)

    def test_b2b_evaluation_time_range_buckets_by_hour_and_scopes_to_company(self):
        user, company = self._make_b2b_user_and_company(
            "b2b-time@example.com", "Time Co", "TIME-001",
        )
        other_user, other_company = self._make_b2b_user_and_company(
            "b2b-time-other@example.com", "Other Time Co", "TIME-002",
        )
        self.client.force_authenticate(user)

        morning_candidate = self._make_candidate(owner=user, company=company, email="time1@example.com")
        evening_candidate = self._make_candidate(owner=user, company=company, email="time2@example.com")
        tz = timezone.get_current_timezone()
        morning = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0, tzinfo=tz)
        evening = timezone.now().replace(hour=20, minute=0, second=0, microsecond=0, tzinfo=tz)
        self._make_evaluation(
            candidate=morning_candidate, owner=user, company=company, scheduled_date=morning,
        )
        self._make_evaluation(
            candidate=evening_candidate, owner=user, company=company, scheduled_date=evening,
        )

        # A different company's evaluation - must not leak in.
        other_candidate = self._make_candidate(
            owner=other_user, company=other_company, email="time-other@example.com",
        )
        self._make_evaluation(
            candidate=other_candidate, owner=other_user, company=other_company, scheduled_date=morning,
        )

        response = self.client.get("/api/v1/dashboard/b2b/evaluation-time-range")

        self.assertEqual(response.status_code, 200)
        by_range = {item["range"]: item["count"] for item in response.data}
        self.assertEqual(by_range["Morning (6am-12pm)"], 1)
        self.assertEqual(by_range["Evening (6pm-12am)"], 1)


class AdminRevenueAccuracyTests(TestCase):
    """Regression coverage for the admin dashboard's revenue/subscription
    stats - previously a subscription's real Stripe payment (recorded as a
    Payment row at signup) and its normalized monthly price (re-projected
    across every month it overlapped) were both added to the same total,
    double-counting real revenue; subscriptions whose Price had since been
    deleted (stripe_price -> NULL) were silently dropped from every count."""

    def setUp(self):
        self.client = APIClient()
        self.admin = User.objects.create_user(
            email="admin@example.com",
            password="Password123!",
            first_name="Admin",
            last_name="User",
            role=Roles.ADMIN,
            is_verified=True,
            is_staff=True,
        )
        self.client.force_authenticate(self.admin)

        self.owner = User.objects.create_user(
            email="owner@example.com",
            password="Password123!",
            first_name="Company",
            last_name="Owner",
            role=Roles.B2B,
            is_verified=True,
        )
        self.customer = Customer.objects.create(
            user=self.owner, stripe_customer_id="cus_1", email=self.owner.email
        )
        self.price = Price.objects.create(
            name="Growth Package",
            stripe_price_id="price_growth",
            stripe_product_id="prod_growth",
            target_user_type="B2B",
            unit_amount=Decimal("2000.00"),
            currency="eur",
            interval="MONTHLY",
            interval_count=1,
            billing_type="RECURRING",
        )

    def test_revenue_trend_does_not_double_count_a_subscriptions_first_invoice(self):
        subscription = Subscription.objects.create(
            user=self.owner,
            customer=self.customer,
            stripe_price=self.price,
            stripe_subscription_id="sub_1",
            status="ACTIVE",
            current_period_start=timezone.now(),
            current_period_end=timezone.now() + timezone.timedelta(days=30),
            quantity=1,
        )
        # The legacy signup-time record (still written by
        # StripeService.create_subscription) - must NOT be double-counted
        # against the Invoice below, which represents the same real charge.
        Payment.objects.create(
            user=self.owner,
            customer=self.customer,
            subscription=subscription,
            stripe_payment_intent_id="pi_1",
            amount=Decimal("2000.00"),
            currency="eur",
            status="SUCCEEDED",
        )
        Invoice.objects.create(
            user=self.owner,
            customer=self.customer,
            subscription=subscription,
            stripe_invoice_id="in_1",
            number="INV-001",
            status="PAID",
            amount_due=Decimal("2000.00"),
            amount_paid=Decimal("2000.00"),
            amount_remaining=Decimal("0.00"),
            currency="eur",
            paid_at=timezone.now(),
        )

        response = self.client.get("/api/v1/dashboard/admin/revenue-trend", {"months": 1})

        self.assertEqual(response.status_code, 200)
        current_month = response.data[-1]
        self.assertEqual(current_month["payment_revenue"], 0)
        self.assertEqual(current_month["subscription_revenue"], 2000.0)
        self.assertEqual(current_month["total_revenue"], 2000.0)

    def test_revenue_trend_includes_one_time_payments(self):
        Payment.objects.create(
            user=self.owner,
            customer=self.customer,
            subscription=None,
            stripe_payment_intent_id="pi_onetime",
            amount=Decimal("150.00"),
            currency="eur",
            status="SUCCEEDED",
        )

        response = self.client.get("/api/v1/dashboard/admin/revenue-trend", {"months": 1})

        current_month = response.data[-1]
        self.assertEqual(current_month["payment_revenue"], 150.0)
        self.assertEqual(current_month["subscription_revenue"], 0)

    def test_stats_counts_subscription_with_deleted_price_but_excludes_it_from_mrr(self):
        Subscription.objects.create(
            user=self.owner,
            customer=self.customer,
            stripe_price=None,  # simulates a Price that was later deleted
            stripe_subscription_id="sub_orphan",
            status="ACTIVE",
            current_period_start=timezone.now(),
            current_period_end=timezone.now() + timezone.timedelta(days=30),
            quantity=1,
        )

        response = self.client.get("/api/v1/dashboard/admin/stats")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["active_subscriptions_count"], 1)
        self.assertEqual(response.data["monthly_recurring_revenue"], 0)

    def test_package_contribution_buckets_deleted_price_subscriptions_separately(self):
        Subscription.objects.create(
            user=self.owner,
            customer=self.customer,
            stripe_price=None,
            stripe_subscription_id="sub_orphan_2",
            status="ACTIVE",
            current_period_start=timezone.now(),
            current_period_end=timezone.now() + timezone.timedelta(days=30),
            quantity=1,
        )

        response = self.client.get("/api/v1/dashboard/admin/package-contribution")

        self.assertEqual(response.status_code, 200)
        names = {item["package_name"] for item in response.data}
        self.assertIn("Unknown Package", names)
        unknown = next(item for item in response.data if item["package_name"] == "Unknown Package")
        self.assertEqual(unknown["subscriber_count"], 1)


class B2BDashboardCustomizationApiTests(TestCase):
    """Company-level dashboard layout, the real Readiness Index (by
    readiness outcome, not evaluation status), and the decision-oriented
    Requires Attention queue."""

    def setUp(self):
        self.client = APIClient()
        self.owner = User.objects.create_user(
            email="dash-owner@example.com", password="testpass123", first_name="Dash", last_name="Owner",
            role=Roles.B2B, is_verified=True,
        )
        self.company = Company.objects.create(
            name="Dash Co", registration_number="DASH-001", company_size="11-50", industry="Care",
            phone_number="+251900000101", country="Ethiopia", city="Addis Ababa", admin_user=self.owner,
        )
        CompanyEmployerProfile.objects.create(
            user=self.owner, company_name=self.company.name,
            company_registration_number=self.company.registration_number,
            company_size=self.company.company_size, company=self.company,
        )
        self.config = InterviewConfiguration.objects.create(
            role_name="Housekeeper", role_code="domestic_worker", language="EN",
            evaluation_tier=InterviewEvaluationTier.FULL, duration_minutes=45, total_questions=1,
            allow_retries=True, max_retries=1, rubric_version="v2.0", question_set_version="v1.2",
        )
        self._seq = 0

    def _make_team_member(self, permissions):
        member = User.objects.create_user(
            email=f"dash-member-{len(permissions)}@example.com", password="testpass123",
            first_name="Team", last_name="Member", role=Roles.B2B_TEAM_MEMBER, is_verified=True,
            company=self.company,
        )
        TeamMemberProfile.objects.create(
            user=member, company=self.company, job_title="Recruiter", phone_number="+251900000102",
            permissions=permissions,
        )
        return member

    def _make_evaluation(self, *, readiness="READY", status="COMPLETED", company=None, owner=None,
                         readiness_enabled=True, human_review=None, flags=None):
        self._seq += 1
        company = company or self.company
        owner = owner or self.owner
        candidate = Candidate.objects.create(
            first_name=f"Cand{self._seq}", last_name="Test", email=f"dash-cand-{self._seq}@example.com",
            passport_id=f"DASH-{self._seq}", job_role="NA", core_skills="care", preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf", created_by=owner, company=company,
        )
        session = InterviewSession.objects.create(
            candidate=candidate, organization=company, config=self.config, role_name="Housekeeper",
            role_code="domestic_worker", ui_language="EN", candidate_language="EN", tts_language_code="en-US",
            stt_language_code="en-US", total_questions=1, evaluation_tier=InterviewEvaluationTier.FULL,
            rubric_version="v2.0", question_set_version="v1.2", expires_at=InterviewSession.build_expiry(30),
            created_by=owner,
        )
        evaluation = Evaluation.objects.create(
            session=session, candidate=candidate, evaluation_type=EvaluationType.INTERVIEW, status=status,
            scheduled_date=timezone.now(), duration_minutes=45, created_by=owner, company=company,
            readiness_status=readiness, readiness_indicator_enabled=readiness_enabled, score=Decimal("80"),
        )
        if human_review is not None:
            EvaluationReport.objects.create(
                evaluation=evaluation, session=session, candidate=candidate,
                report_number=f"RPT-DASH-{self._seq}", report_status=EvaluationReport.STATUS_ACTIVE,
                readiness_status=readiness, requires_human_review=human_review,
                human_review_flags=flags or [],
            )
        return evaluation

    # -- layout -------------------------------------------------------------

    def test_layout_defaults_until_customized_then_persists_per_company(self):
        self.client.force_authenticate(self.owner)
        response = self.client.get("/api/v1/dashboard/b2b/dashboard-layout")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["is_default"])
        self.assertEqual(response.data["widgets"], list(DEFAULT_WIDGETS))
        self.assertTrue(response.data["can_edit"])

        response = self.client.put(
            "/api/v1/dashboard/b2b/dashboard-layout",
            {"widgets": ["readiness_index", "language_distribution"]}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["widgets"], ["readiness_index", "language_distribution"])
        self.company.refresh_from_db()
        self.assertEqual(self.company.dashboard_layout, {"widgets": ["readiness_index", "language_distribution"]})

        # Saved at company level: a full-access team member sees the same layout but can't change it.
        member = self._make_team_member(list(CompanyTeamPermissions.ALL))
        self.client.force_authenticate(member)
        response = self.client.get("/api/v1/dashboard/b2b/dashboard-layout")
        self.assertEqual(response.data["widgets"], ["readiness_index", "language_distribution"])
        self.assertFalse(response.data["can_edit"])
        response = self.client.put(
            "/api/v1/dashboard/b2b/dashboard-layout", {"widgets": []}, format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_layout_rejects_unknown_and_duplicate_widgets_and_supports_reset(self):
        self.client.force_authenticate(self.owner)
        url = "/api/v1/dashboard/b2b/dashboard-layout"
        self.assertEqual(self.client.put(url, {"widgets": ["nope"]}, format="json").status_code, 400)
        self.assertEqual(
            self.client.put(url, {"widgets": ["readiness_index", "readiness_index"]}, format="json").status_code, 400,
        )
        self.assertEqual(self.client.put(url, {"widgets": "readiness_index"}, format="json").status_code, 400)

        # An explicitly empty layout is a valid choice (everything hidden), distinct from "default".
        response = self.client.put(url, {"widgets": []}, format="json")
        self.assertEqual(response.data["widgets"], [])
        self.assertFalse(response.data["is_default"])

        response = self.client.put(url, {"reset": True}, format="json")
        self.assertTrue(response.data["is_default"])
        self.assertEqual(response.data["widgets"], list(DEFAULT_WIDGETS))

    def test_layout_drops_retired_widget_ids_instead_of_failing(self):
        self.company.dashboard_layout = {"widgets": ["retired_widget", "evaluation_trend"]}
        self.company.save()
        self.client.force_authenticate(self.owner)
        response = self.client.get("/api/v1/dashboard/b2b/dashboard-layout")
        self.assertEqual(response.data["widgets"], ["evaluation_trend"])

    # -- readiness ----------------------------------------------------------

    def test_readiness_distribution_uses_readiness_outcome_and_corrections(self):
        self._make_evaluation(readiness="READY")
        self._make_evaluation(readiness="READY")
        self._make_evaluation(readiness="NOT_READY")
        corrected = self._make_evaluation(readiness="NOT_READY")
        EvaluationReadinessCorrection.objects.create(
            evaluation=corrected, original_readiness_status="NOT_READY",
            corrected_readiness_status="READY", reason="Reviewed", corrected_by=self.owner,
        )
        # Not counted: not completed, readiness disabled (e.g. Screening), other company.
        self._make_evaluation(readiness="PENDING", status="SCHEDULED")
        self._make_evaluation(readiness="READY", readiness_enabled=False)
        other_owner = User.objects.create_user(
            email="dash-other@example.com", password="testpass123", first_name="O", last_name="O",
            role=Roles.B2B, is_verified=True,
        )
        other_company = Company.objects.create(
            name="Other", registration_number="DASH-002", company_size="11-50", industry="Care",
            phone_number="+251900000103", country="Ethiopia", city="Addis Ababa", admin_user=other_owner,
        )
        self._make_evaluation(readiness="NOT_READY", company=other_company, owner=other_owner)

        self.client.force_authenticate(self.owner)
        response = self.client.get("/api/v1/dashboard/b2b/readiness-distribution")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total"], 4)
        by_status = {row["status"]: row["count"] for row in response.data["distribution"]}
        self.assertEqual(by_status["READY"], 3)
        self.assertEqual(by_status["NOT_READY"], 1)
        self.assertEqual(response.data["ready_rate"], 75.0)

    def test_b2c_readiness_distribution_scoped_to_own_candidates(self):
        b2c_user = User.objects.create_user(
            email="dash-b2c@example.com", password="testpass123", first_name="B", last_name="C",
            role=Roles.B2C, is_verified=True,
        )
        self._make_evaluation(readiness="READY", company=None, owner=b2c_user)
        self._make_evaluation(readiness="PARTIALLY_READY", company=None, owner=b2c_user)
        self._make_evaluation(readiness="READY", status="SCHEDULED", company=None, owner=b2c_user)
        # The company's evaluations never count toward a B2C user's index.
        self._make_evaluation(readiness="NOT_READY")

        self.client.force_authenticate(b2c_user)
        response = self.client.get("/api/v1/dashboard/b2c/readiness-distribution")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total"], 2)
        by_status = {row["status"]: row["count"] for row in response.data["distribution"]}
        self.assertEqual((by_status["READY"], by_status["PARTIALLY_READY"], by_status["NOT_READY"]), (1, 1, 0))
        self.assertEqual(response.data["ready_rate"], 50.0)

    def test_admin_readiness_distribution_is_platform_wide_and_admin_only(self):
        b2c_user = User.objects.create_user(
            email="dash-b2c-2@example.com", password="testpass123", first_name="B", last_name="C",
            role=Roles.B2C, is_verified=True,
        )
        self._make_evaluation(readiness="READY")
        self._make_evaluation(readiness="NOT_READY", company=None, owner=b2c_user)
        admin = User.objects.create_user(
            email="dash-admin@example.com", password="testpass123", first_name="A", last_name="D",
            role=Roles.ADMIN, is_verified=True,
        )

        self.client.force_authenticate(admin)
        response = self.client.get("/api/v1/dashboard/admin/readiness-distribution")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total"], 2)
        self.assertEqual(response.data["ready_rate"], 50.0)

        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get("/api/v1/dashboard/admin/readiness-distribution").status_code, 403)

    def test_readiness_distribution_empty_company(self):
        self.client.force_authenticate(self.owner)
        response = self.client.get("/api/v1/dashboard/b2b/readiness-distribution")
        self.assertEqual(response.data["total"], 0)
        self.assertIsNone(response.data["ready_rate"])

    # -- requires attention -------------------------------------------------

    def test_requires_attention_lists_human_review_and_insufficient_evidence(self):
        review = self._make_evaluation(readiness="READY", human_review=True)
        incomplete = self._make_evaluation(readiness="INCOMPLETE")
        both = self._make_evaluation(readiness="INCOMPLETE", human_review=True)
        # Not flagged: clean report, report flagged but already corrected, still scheduled.
        self._make_evaluation(readiness="READY", human_review=False)
        resolved = self._make_evaluation(readiness="NOT_READY", human_review=True)
        EvaluationReadinessCorrection.objects.create(
            evaluation=resolved, original_readiness_status="NOT_READY",
            corrected_readiness_status="READY", reason="Reviewed", corrected_by=self.owner,
        )
        self._make_evaluation(readiness="INCOMPLETE", status="SCHEDULED")

        self.client.force_authenticate(self.owner)
        response = self.client.get("/api/v1/dashboard/b2b/requires-attention")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total"], 3)
        self.assertEqual(response.data["human_review"], 2)
        self.assertEqual(response.data["insufficient_evidence"], 2)
        reasons = {item["evaluation_id"]: item["reasons"] for item in response.data["items"]}
        self.assertEqual(reasons[str(review.public_id)], ["HUMAN_REVIEW"])
        self.assertEqual(reasons[str(incomplete.public_id)], ["INSUFFICIENT_EVIDENCE"])
        self.assertEqual(reasons[str(both.public_id)], ["HUMAN_REVIEW", "INSUFFICIENT_EVIDENCE"])

    def test_requires_attention_ignores_reports_flagged_only_for_gaps(self):
        gap = {"flag_type": "below_threshold_competency", "severity": "medium",
               "source": "scoring_engine", "message": "Communication is below the required threshold.",
               "requires_review": True}
        translation = {"flag_type": "translation_issue", "severity": "medium",
                       "source": "translation", "message": "Translation failed.", "requires_review": True}
        gap_only = self._make_evaluation(readiness="PARTIALLY_READY", human_review=True, flags=[gap, gap])
        # A technical trigger counts even though the report itself is not marked.
        real = self._make_evaluation(readiness="PARTIALLY_READY", human_review=False, flags=[gap, translation])
        # Gap-only flags, but the scoring engine itself asked for review.
        engine = self._make_evaluation(readiness="PARTIALLY_READY", human_review=True, flags=[gap])
        rule_set = ScoringRuleSet.objects.create(
            name="Queue Rules", version="v1", role_code="domestic_worker", role_name="Housekeeper",
            is_active=True, created_by=self.owner,
        )
        SessionEvaluationSummary.objects.create(
            evaluation=engine, session=engine.session, candidate=engine.candidate, rule_set=rule_set,
            status=SessionEvaluationSummary.STATUS_REQUIRES_HUMAN_REVIEW,
        )
        # Gap-only flags on a held result.
        held = self._make_evaluation(readiness="PARTIALLY_READY", human_review=True, flags=[gap])
        Evaluation.objects.filter(pk=held.pk).update(review_status=Evaluation.REVIEW_REQUIRED)

        self.client.force_authenticate(self.owner)
        response = self.client.get("/api/v1/dashboard/b2b/requires-attention")

        listed = {item["evaluation_id"] for item in response.data["items"]}
        self.assertNotIn(str(gap_only.public_id), listed)
        self.assertEqual(listed, {str(real.public_id), str(engine.public_id), str(held.public_id)})
        self.assertEqual(response.data["human_review"], 3)
        self.assertEqual(response.data["total"], 3)

    def test_requires_attention_ignores_scoring_outcomes_hr01(self):
        """HR-01 (15 Dec 2026): a failed required point, a critical failure,
        an AI answer note or a low-confidence note is a scoring outcome, not
        a review trigger."""
        outcomes = [
            {"flag_type": kind, "severity": "high", "source": "scoring_engine", "message": "x",
             "requires_review": True}
            for kind in ("missing_required_indicator", "critical_failure", "transcript_issue",
                         "low_confidence_interpretation")
        ]
        self._make_evaluation(readiness="NOT_READY", human_review=True, flags=outcomes)
        missing = {"flag_type": "incomplete_response", "severity": "medium", "source": "session",
                   "message": "No usable response was captured.", "requires_review": True}
        captured = self._make_evaluation(readiness="PARTIALLY_READY", human_review=False, flags=outcomes + [missing])

        self.client.force_authenticate(self.owner)
        response = self.client.get("/api/v1/dashboard/b2b/requires-attention")
        self.assertEqual({item["evaluation_id"] for item in response.data["items"]}, {str(captured.public_id)})
        self.assertEqual(response.data["human_review"], 1)

    def test_requires_attention_respects_limit_but_counts_everything(self):
        for _ in range(3):
            self._make_evaluation(readiness="INCOMPLETE")
        self.client.force_authenticate(self.owner)
        response = self.client.get("/api/v1/dashboard/b2b/requires-attention?limit=2")
        self.assertEqual(response.data["total"], 3)
        self.assertEqual(len(response.data["items"]), 2)

    def test_new_endpoints_require_full_team_access(self):
        member = self._make_team_member([CompanyTeamPermissions.ADD_CANDIDATES])
        self.client.force_authenticate(member)
        for url in (
            "/api/v1/dashboard/b2b/dashboard-layout",
            "/api/v1/dashboard/b2b/readiness-distribution",
            "/api/v1/dashboard/b2b/requires-attention",
        ):
            self.assertEqual(self.client.get(url).status_code, 403, url)


class B2CDashboardCustomizationApiTests(TestCase):
    """Per-user B2C dashboard layout and the B2C Requires Attention queue.
    Reuses the B2B fixtures (company + evaluation factory) so the scoping
    tests can prove company data never leaks into a B2C dashboard."""

    def setUp(self):
        B2BDashboardCustomizationApiTests.setUp(self)
        self.b2c_user = User.objects.create_user(
            email="dash-b2c-layout@example.com", password="testpass123", first_name="Solo", last_name="Hirer",
            role=Roles.B2C, is_verified=True,
        )
        self.profile = IndividualEmployerProfile.objects.create(
            user=self.b2c_user, passport_id="B2C-LAYOUT-1", phone_number="+971500000001",
            job_role="NA", nationality="AE",
        )

    _make_evaluation = B2BDashboardCustomizationApiTests._make_evaluation

    def test_layout_defaults_then_persists_per_user(self):
        url = "/api/v1/dashboard/b2c/dashboard-layout"
        self.client.force_authenticate(self.b2c_user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["is_default"])
        self.assertEqual(response.data["widgets"], list(B2C_DEFAULT_WIDGETS))
        self.assertEqual(response.data["available_widgets"], list(B2C_WIDGET_IDS))
        self.assertTrue(response.data["can_edit"])

        response = self.client.put(url, {"widgets": ["recent_candidates", "time_of_day"]}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["widgets"], ["recent_candidates", "time_of_day"])
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.dashboard_layout, {"widgets": ["recent_candidates", "time_of_day"]})

        response = self.client.put(url, {"reset": True}, format="json")
        self.assertTrue(response.data["is_default"])
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.dashboard_layout, {})

    def test_layout_rejects_b2b_only_and_unknown_widgets(self):
        url = "/api/v1/dashboard/b2c/dashboard-layout"
        self.client.force_authenticate(self.b2c_user)
        self.assertEqual(self.client.put(url, {"widgets": ["score_by_role"]}, format="json").status_code, 400)
        self.assertEqual(self.client.put(url, {"widgets": ["nope"]}, format="json").status_code, 400)
        self.assertEqual(
            self.client.put(url, {"widgets": ["time_of_day", "time_of_day"]}, format="json").status_code, 400,
        )

    def test_layout_and_attention_are_b2c_only(self):
        self.client.force_authenticate(self.owner)
        for url in ("/api/v1/dashboard/b2c/dashboard-layout", "/api/v1/dashboard/b2c/requires-attention"):
            self.assertEqual(self.client.get(url).status_code, 403, url)

    def test_requires_attention_scoped_to_own_candidates(self):
        mine = self._make_evaluation(readiness="INCOMPLETE", company=None, owner=self.b2c_user)
        flagged = self._make_evaluation(readiness="READY", human_review=True, company=None, owner=self.b2c_user)
        self._make_evaluation(readiness="READY", human_review=False, company=None, owner=self.b2c_user)
        # A company's flagged evaluation never reaches a B2C user's queue.
        self._make_evaluation(readiness="INCOMPLETE", human_review=True)

        self.client.force_authenticate(self.b2c_user)
        response = self.client.get("/api/v1/dashboard/b2c/requires-attention")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total"], 2)
        reasons = {item["evaluation_id"]: item["reasons"] for item in response.data["items"]}
        self.assertEqual(reasons, {
            str(mine.public_id): ["INSUFFICIENT_EVIDENCE"],
            str(flagged.public_id): ["HUMAN_REVIEW"],
        })


class CompareCandidatesByAssessmentApiTests(TestCase):
    """Compare Candidates page (improvement deck item #8): assessment-level
    selection, no mixing of Screening and Full Assessment results, the
    release safeguard on scores, critical indicators and limitations."""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="cmp-page@example.com", password="testpass123",
            first_name="Page", last_name="Owner", role=Roles.B2C, is_verified=True,
        )
        self.full_rules = self._rule_set(InterviewEvaluationTier.FULL)
        self.screening_rules = self._rule_set(InterviewEvaluationTier.SCREENING)
        self._seq = 0

    def _rule_set(self, tier):
        return ScoringRuleSet.objects.create(
            name=f"Page Rules {tier}", version="v1", role_code="driver", role_name="Driver",
            evaluation_tier=tier, is_active=True, created_by=self.user,
        )

    def _candidate(self, name):
        self._seq += 1
        return Candidate.objects.create(
            first_name=name, last_name="Test", email=f"cmp-page-{self._seq}@example.com",
            passport_id=f"CMPP-{self._seq}", job_role="DR", core_skills="driving", preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf", created_by=self.user,
        )

    def _assessment(self, candidate, *, tier=InterviewEvaluationTier.FULL, ended_days_ago=1, score=80,
                    held=False, critical_failures=None, owner=None, readiness="READY", dim_scores=None, gaps=(),
                    danger=(), score_source=None):
        dim_scores = dim_scores or {}
        executive = {"overall_score": score, "overall_score_available": True,
                     "override_triggered": bool(critical_failures)}
        if score_source:
            executive["score_source"] = score_source
        self._seq += 1
        owner = owner or self.user
        rule_set = self.full_rules if tier == InterviewEvaluationTier.FULL else self.screening_rules
        config = InterviewConfiguration.objects.create(
            role_name="Driver", role_code="driver", language="EN", evaluation_tier=tier,
            duration_minutes=45, total_questions=1, allow_retries=True, max_retries=1,
            rubric_version="v2.0", question_set_version="v1.2",
        )
        session = InterviewSession.objects.create(
            candidate=candidate, config=config, role_name="Driver", role_code="driver", ui_language="EN",
            candidate_language="EN", tts_language_code="en-US", stt_language_code="en-US", total_questions=1,
            evaluation_tier=tier, rubric_version="v2.0", question_set_version="v1.2",
            expires_at=InterviewSession.build_expiry(30), created_by=owner,
            ended_at=timezone.now() - timezone.timedelta(days=ended_days_ago),
        )
        evaluation = Evaluation.objects.create(
            session=session, candidate=candidate, evaluation_type=EvaluationType.INTERVIEW,
            scheduled_date=timezone.now(), duration_minutes=45, created_by=owner, readiness_status=readiness,
            review_status=Evaluation.REVIEW_REQUIRED if held else Evaluation.REVIEW_NOT_REQUIRED,
        )
        SessionEvaluationSummary.objects.create(
            evaluation=evaluation, session=session, candidate=candidate, rule_set=rule_set,
            total_score=Decimal(score), max_score=Decimal("100"), overall_percentage=Decimal(score),
            competencies_summary=[], status=SessionEvaluationSummary.STATUS_EVALUATED,
        )
        EvaluationReport.objects.create(
            evaluation=evaluation, session=session, candidate=candidate,
            report_number=f"RPT-PAGE-{self._seq}", report_status=EvaluationReport.STATUS_ACTIVE,
            readiness_status=readiness, requires_human_review=held,
            report_payload={
                "assessment_context": {"competencies_assessed_count": 3, "competencies_required_count": 3},
                "executive_summary": executive,
                "critical_failures": critical_failures or [],
                "competency_breakdown": [
                    {"competency_code": code, "competency_name": code, "status": "BELOW_THRESHOLD"} for code in gaps
                ],
                "critical_competency_status": [
                    {"label": DIMENSION_LABELS[dim], "status_label": "Evaluated",
                     "tone": "neutral" if dim_scores.get(dim, score) is None
                     else "danger" if dim in danger else "positive",
                     "not_applicable": False, "percentage": dim_scores.get(dim, score) or 0}
                    for dim in DIMENSION_ORDER
                ],
            },
        )
        return evaluation

    def _get(self, path, **params):
        self.client.force_authenticate(self.user)
        return self.client.get(f"/api/v1/dashboard/b2c/candidate-comparison/{path}", params)

    def test_assessments_lists_every_attempt_with_type_date_and_filters(self):
        amal = self._candidate("Amal")
        older = self._assessment(amal, ended_days_ago=20, score=60)
        newer = self._assessment(amal, ended_days_ago=2, score=85)
        screening = self._assessment(self._candidate("Badr"), tier=InterviewEvaluationTier.SCREENING, ended_days_ago=5)

        rows = self._get("assessments", role_code="driver").data
        self.assertEqual([r["evaluation_id"] for r in rows],
                         [str(newer.public_id), str(screening.public_id), str(older.public_id)])
        self.assertEqual(rows[0]["evaluation_tier"], "FULL")
        self.assertEqual(rows[0]["overall_score"], 85.0)
        self.assertEqual(rows[0]["review_status"], "COMPLETE")

        full_only = self._get("assessments", role_code="driver", evaluation_tier="FULL").data
        self.assertEqual({r["evaluation_id"] for r in full_only}, {str(newer.public_id), str(older.public_id)})

        since = (timezone.now() - timezone.timedelta(days=10)).date().isoformat()
        recent = self._get("assessments", role_code="driver", date_from=since).data
        self.assertEqual({r["evaluation_id"] for r in recent}, {str(newer.public_id), str(screening.public_id)})

        self.assertEqual(self._get("assessments", role_code="driver", evaluation_tier="BOTH").status_code, 400)
        self.assertEqual(self._get("assessments").status_code, 400)

    def test_compares_the_specific_assessment_picked_not_the_latest(self):
        amal = self._candidate("Amal")
        older = self._assessment(amal, ended_days_ago=20, score=60)
        self._assessment(amal, ended_days_ago=2, score=85)
        badr = self._assessment(self._candidate("Badr"), score=70)

        response = self._get("full", role_code="driver", evaluation_ids=f"{older.public_id},{badr.public_id}")
        self.assertEqual(response.status_code, 200)
        entries = response.data["candidates"]
        self.assertEqual(entries[0]["evaluation_id"], str(older.public_id))
        self.assertEqual(entries[0]["overall_score"], 60.0)
        self.assertEqual(entries[0]["evaluation_tier"], "FULL")
        self.assertEqual(response.data["evaluation_tier"], "FULL")
        self.assertTrue(response.data["limitations"])

    def test_rejects_mixing_screening_and_full_or_repeating_a_candidate_among_several(self):
        amal = self._candidate("Amal")
        full = self._assessment(amal)
        second = self._assessment(amal, ended_days_ago=3)
        amal_screening = self._assessment(amal, tier=InterviewEvaluationTier.SCREENING)
        screening = self._assessment(self._candidate("Badr"), tier=InterviewEvaluationTier.SCREENING)
        chen = self._assessment(self._candidate("Chen"))

        mixed = self._get("full", role_code="driver", evaluation_ids=f"{full.public_id},{screening.public_id}")
        self.assertEqual(mixed.status_code, 400)
        self.assertEqual(mixed.data["code"], "INCOMPATIBLE_SELECTION")

        # Two attempts of one candidate are a Before & After comparison,
        # but only of the same assessment type and never among others.
        same_type_mixed = self._get(
            "full", role_code="driver", evaluation_ids=f"{full.public_id},{amal_screening.public_id}",
        )
        self.assertEqual(same_type_mixed.status_code, 400)
        repeated = self._get(
            "full", role_code="driver", evaluation_ids=f"{full.public_id},{second.public_id},{chen.public_id}",
        )
        self.assertEqual(repeated.status_code, 400)

        pdf = self._get("pdf", role_code="driver", evaluation_ids=f"{full.public_id},{screening.public_id}")
        self.assertEqual(pdf.status_code, 400)

    def test_two_attempts_of_one_candidate_give_a_before_and_after_comparison(self):
        amal = self._candidate("Amal")
        original = self._assessment(
            amal, ended_days_ago=40, score=50, readiness="NOT_READY",
            dim_scores={"SAFETY": 35, "PRACTICAL_TASKS": 60, "BEHAVIORAL": None}, gaps=("safety_awareness",),
        )
        reassessment = self._assessment(
            amal, ended_days_ago=5, score=75, readiness="PARTIALLY_READY",
            dim_scores={"SAFETY": 80, "PRACTICAL_TASKS": 55, "BEHAVIORAL": 70}, gaps=("practical_tasks",),
        )
        badr = self._assessment(self._candidate("Badr"))

        # Picked newest first - still ordered by the actual assessment dates.
        ids = f"{reassessment.public_id},{original.public_id}"
        response = self._get("full", role_code="driver", evaluation_ids=ids)
        self.assertEqual(response.status_code, 200)
        before_after = response.data["before_after"]
        self.assertEqual(before_after["title"], "Before & After Assessment Comparison")
        self.assertEqual(
            before_after["note"],
            "Improvement is reported only when supported by actual reassessment results. A training "
            "recommendation alone does not indicate that improvement has occurred.",
        )
        self.assertEqual(before_after["original"]["evaluation_id"], str(original.public_id))
        self.assertEqual(before_after["reassessment"]["evaluation_id"], str(reassessment.public_id))
        self.assertEqual(before_after["days_between"], 35)
        rows = {row["dimension_key"]: row for row in before_after["competencies"]}
        safety, practical, behavioral = rows["SAFETY"], rows["PRACTICAL_TASKS"], rows["BEHAVIORAL"]
        self.assertEqual((safety["before"], safety["after"], safety["change"]), (35.0, 80.0, 45.0))
        self.assertEqual(safety["direction"], "IMPROVED")
        self.assertTrue(safety["gap_before"])
        self.assertFalse(safety["gap_after"])
        self.assertEqual((practical["change"], practical["direction"]), (-5.0, "DECLINED"))
        self.assertTrue(practical["gap_after"])
        # Not assessed in the original: no change figure is invented.
        self.assertEqual((behavioral["before"], behavioral["change"]), (None, None))
        self.assertEqual(behavioral["direction"], "NOT_COMPARABLE")
        self.assertEqual(before_after["remaining_gaps"], [practical["label"]])
        # Every remaining gap carries a Training Priority (no recorded risk
        # level in this fixture, so the plan's Medium default applies).
        self.assertEqual((practical["gap_priority"], practical["gap_priority_display"]), ("Medium", "Medium"))
        self.assertIsNone(safety["gap_priority"])
        self.assertEqual(
            before_after["remaining_gap_details"],
            [{"label": practical["label"], "priority": "Medium", "priority_display": "Medium"}],
        )
        self.assertEqual(before_after["readiness_change"]["before_display"], "Not Ready")
        self.assertEqual(before_after["readiness_change"]["after_display"], "Partially Ready")
        self.assertEqual(before_after["readiness_change"]["direction"], "IMPROVED")
        self.assertEqual(response.data["key_differences"], [])
        self.assertTrue(any("any training was completed" in item for item in response.data["limitations"]))

        # An ordinary comparison of two candidates carries no Before & After.
        other = self._get("full", role_code="driver", evaluation_ids=f"{original.public_id},{badr.public_id}")
        self.assertIsNone(other.data["before_after"])

        arabic = self._get("full", role_code="driver", evaluation_ids=ids, lang="ar").data["before_after"]
        self.assertEqual(arabic["title"], "مقارنة التقييم الأصلي وإعادة التقييم")
        self.assertEqual(
            arabic["note"],
            "لا يتم الإبلاغ عن التحسّن إلا إذا أكدته نتائج إعادة تقييم فعلية. ولا تعني التوصية بالتدريب بحد ذاتها حدوث أي تحسّن.",
        )
        self.assertEqual({row["dimension_key"]: row for row in arabic["competencies"]}["SAFETY"]["direction_display"], "تحسّن")
        self.assertEqual(arabic["remaining_gap_details"][0]["priority_display"], "متوسطة")
        # Both AI-scored: no method note.
        self.assertEqual(before_after["method_note"], "")

        # Original evaluator-rated, reassessment AI-scored: the method
        # difference is stated, and nothing is attributed to training.
        chen = self._candidate("Chen")
        rated = self._assessment(chen, ended_days_ago=30, score=50, score_source="EVALUATOR_ASSESSMENT")
        ai = self._assessment(chen, ended_days_ago=3, score=90)
        ids = f"{rated.public_id},{ai.public_id}"
        mixed = self._get("full", role_code="driver", evaluation_ids=ids).data["before_after"]
        self.assertIn("one was rated by an evaluator", mixed["method_note"])
        self.assertNotIn("training", mixed["method_note"].lower())
        mixed_ar = self._get("full", role_code="driver", evaluation_ids=ids, lang="ar").data["before_after"]
        self.assertIn("مقيّم", mixed_ar["method_note"])
        self.assertNotIn("تدريب", mixed_ar["method_note"])

        for lang in ("en", "ar"):
            pdf = self._get("pdf", role_code="driver", evaluation_ids=ids, lang=lang)
            self.assertEqual(pdf.status_code, 200)
            self.assertIn("before-after-comparison.pdf", pdf["Content-Disposition"])

    def test_candidate_level_selection_uses_a_shared_type_or_refuses(self):
        amal, badr, chen = self._candidate("Amal"), self._candidate("Badr"), self._candidate("Chen")
        self._assessment(amal)
        amal_screening = self._assessment(amal, tier=InterviewEvaluationTier.SCREENING)
        badr_screening = self._assessment(badr, tier=InterviewEvaluationTier.SCREENING)
        self._assessment(chen)

        # Amal has both, Badr only Screening: compared on Screening.
        response = self._get("full", role_code="driver", candidate_ids=f"{amal.public_id},{badr.public_id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([e["evaluation_id"] for e in response.data["candidates"]],
                         [str(amal_screening.public_id), str(badr_screening.public_id)])

        # Badr only Screening, Chen only Full: nothing in common.
        response = self._get("full", role_code="driver", candidate_ids=f"{badr.public_id},{chen.public_id}")
        self.assertEqual(response.status_code, 400)

    def test_held_score_is_withheld_and_critical_indicators_reported(self):
        held = self._assessment(self._candidate("Amal"), held=True, score=90, critical_failures=[
            {"topic": "Road Safety", "competency_code": "SAFETY"},
            {"topic": "Road Safety", "competency_code": "SAFETY"},
        ])
        clean = self._assessment(self._candidate("Badr"), score=75)

        rows = {r["evaluation_id"]: r for r in self._get("assessments", role_code="driver").data}
        self.assertIsNone(rows[str(held.public_id)]["overall_score"])
        self.assertEqual(rows[str(held.public_id)]["review_status"], "HUMAN_REVIEW")

        response = self._get("full", role_code="driver", evaluation_ids=f"{held.public_id},{clean.public_id}")
        held_entry, clean_entry = response.data["candidates"]
        self.assertIsNone(held_entry["overall_score"])
        self.assertTrue(held_entry["score_withheld"])
        # An AI-Led result on hold is shown as on hold, not as a human review.
        self.assertFalse(held_entry["requires_human_review"])
        self.assertEqual(held_entry["human_review"]["status"], "ON_HOLD")
        self.assertTrue(held_entry["result_attention"])
        self.assertEqual(held_entry["critical_indicators"],
                         {"failed_count": 2, "failed_topics": ["Road Safety"], "high_risk_topics": [],
                          "override_triggered": True})
        self.assertEqual(clean_entry["overall_score"], 75.0)
        self.assertEqual(clean_entry["critical_indicators"]["failed_count"], 0)
        # ...plus the employer-decision statement every comparison carries.
        self.assertEqual(len(response.data["limitations"]), 6)
        self.assertIn("final decision-maker", response.data["limitations"][-1])
        # A held result is a genuine review trigger, and says why.
        self.assertIn("on hold", held_entry["human_review"]["reasons"][0]["reason"])

        pdf = self._get("pdf", role_code="driver", evaluation_ids=f"{held.public_id},{clean.public_id}", lang="ar")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")

    def test_high_risk_competency_without_critical_failure_is_not_all_met(self):
        # An evaluator's Safety rating below 40 is High risk but records no
        # critical failure: the card must name it rather than say "All met".
        rated = self._assessment(self._candidate("Amal"), score=59, danger=("SAFETY",))
        other = self._assessment(self._candidate("Badr"), score=75)

        response = self._get("full", role_code="driver", evaluation_ids=f"{rated.public_id},{other.public_id}")
        rated_entry, other_entry = response.data["candidates"]
        self.assertEqual(rated_entry["critical_indicators"]["failed_count"], 0)
        self.assertEqual(rated_entry["critical_indicators"]["high_risk_topics"], [DIMENSION_LABELS["SAFETY"]])
        self.assertEqual(other_entry["critical_indicators"]["high_risk_topics"], [])

        pdf = self._get("pdf", role_code="driver", evaluation_ids=f"{rated.public_id},{other.public_id}")
        self.assertEqual(pdf.status_code, 200)

        # The Arabic card names the competency in Arabic.
        arabic = self._get("full", role_code="driver", evaluation_ids=f"{rated.public_id},{other.public_id}", lang="ar")
        self.assertEqual(arabic.data["candidates"][0]["critical_indicators"]["high_risk_topics"], ["الوعي بالسلامة"])

    def test_other_accounts_assessments_are_never_listed_or_compared(self):
        mine = self._assessment(self._candidate("Amal"))
        other = User.objects.create_user(
            email="cmp-page-other@example.com", password="testpass123",
            first_name="O", last_name="O", role=Roles.B2C, is_verified=True,
        )
        theirs_candidate = Candidate.objects.create(
            first_name="Zed", last_name="Test", email="cmp-page-zed@example.com", passport_id="CMPP-ZED",
            job_role="DR", core_skills="driving", preferred_language="EN",
            passport_document="candidates/documents/passport/test.pdf", created_by=other,
        )
        theirs = self._assessment(theirs_candidate, owner=other)

        listed = {r["evaluation_id"] for r in self._get("assessments", role_code="driver").data}
        self.assertEqual(listed, {str(mine.public_id)})
        response = self._get("full", role_code="driver", evaluation_ids=f"{mine.public_id},{theirs.public_id}")
        self.assertEqual(len(response.data["candidates"]), 1)

    def test_b2b_and_admin_assessments_endpoints_are_permission_checked(self):
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get("/api/v1/dashboard/b2b/candidate-comparison/assessments",
                                         {"role_code": "driver"}).status_code, 403)
        self.assertEqual(self.client.get("/api/v1/dashboard/admin/candidate-comparison/assessments",
                                         {"role_code": "driver"}).status_code, 403)


class GapPriorityTests(TestCase):
    """Before & After: each recorded gap's Training Priority comes from the
    report's own Improvement Plan, else the same rule the plan uses."""

    def test_priorities_follow_the_report_plan_and_the_plan_rule(self):
        from api.dashboard.comparison_services import _gap_priorities

        payload = {
            "improvement_plan": [{"dimension": "PRACTICAL_TASKS", "priority": "Low"}],
            "critical_failures": [{"competency_code": "safety_awareness", "competency_name": "Safety Awareness"}],
            "risk_indicators": {"integrity_risk": {"level": "High"}, "safety_risk": {"level": "Low"}},
        }
        self.assertEqual(
            _gap_priorities(payload, {"PRACTICAL_TASKS", "SAFETY", "BEHAVIORAL", "COMMUNICATION"}),
            {"PRACTICAL_TASKS": "Low", "SAFETY": "High", "BEHAVIORAL": "High", "COMMUNICATION": "Medium"},
        )


class EvaluatorRatedComparisonRowsTests(TestCase):
    """A scheduled (evaluator-rated) report has no critical_competency_status;
    its competency results still reach the comparison - e.g. as the original
    assessment of a Before & After - from the recorded ratings."""

    PAYLOAD = {
        "critical_competency_status": [],
        "competency_breakdown": [
            {"competency_code": code, "percentage": value, "source": "EVALUATOR_ASSESSMENT"}
            for code, value in (
                ("SAFETY", 35), ("HYGIENE", 50), ("COMMUNICATION", 75), ("PRACTICAL_TASKS", 75), ("BEHAVIORAL", None),
            )
        ],
        "risk_indicators": {
            "safety_risk": {"level": "High"}, "hygiene_risk": {"level": "Medium"},
            "communication_risk": {"level": "Low"}, "practical_tasks_risk": {"level": "Low"},
            "integrity_risk": {"level": "Not Assessed"},
        },
    }

    def _rows(self, language="en"):
        from types import SimpleNamespace

        from api.dashboard.comparison_services import _competency_rows

        report = SimpleNamespace(report_payload=self.PAYLOAD, session=None)
        return {row["dimension_key"]: row for row in _competency_rows(report, "domestic_worker", language)}

    def test_rows_restate_the_evaluator_ratings_and_risk_levels(self):
        rows = self._rows()
        self.assertEqual(rows["SAFETY"]["percentage"], 35.0)
        self.assertEqual((rows["SAFETY"]["status_label"], rows["SAFETY"]["tone"]), ("Attention Required", "danger"))
        self.assertEqual((rows["PRACTICAL_TASKS"]["status_label"], rows["PRACTICAL_TASKS"]["tone"]), ("Meets Standard", "good"))
        self.assertTrue(rows["SAFETY"]["assessed"])
        self.assertFalse(rows["BEHAVIORAL"]["assessed"])
        self.assertEqual(self._rows("ar")["SAFETY"]["status_label"], "يتطلب اهتمامًا")

    def test_before_after_shows_the_scheduled_original_results(self):
        from api.dashboard.comparison_services import build_before_after

        def entry(eid, date, readiness, rows, gaps):
            return {
                "evaluation_id": eid, "candidate_id": "c1", "candidate_name": "C", "evaluation_tier_display": "Full",
                "assessment_date": date, "readiness_status": readiness, "readiness_display": readiness,
                "overall_score": 0, "score_withheld": False, "competencies": list(rows.values()),
                "gap_dimensions": gaps, "gap_priorities": {},
            }

        before = self._rows()
        after = {key: {**row, "percentage": 100.0, "assessed": True} for key, row in before.items()}
        result = build_before_after([
            entry("e1", "2026-11-01", "PARTIALLY_READY", before, ["SAFETY", "HYGIENE"]),
            entry("e2", "2026-11-20", "READY", after, []),
        ])
        safety = next(row for row in result["competencies"] if row["dimension_key"] == "SAFETY")
        self.assertEqual((safety["before"], safety["after"], safety["change"], safety["direction"]), (35.0, 100.0, 65.0, "IMPROVED"))
        self.assertEqual(result["remaining_gaps"], [])


class BeforeAfterFinalPointsTests(TestCase):
    """Manager's final Before & After points (2 Dec 2026): the original
    gaps' recommended training and priority, the evidence behind an
    improvement, and a human-review status that follows the assessment
    workflow."""

    @staticmethod
    def _entry(eid, date, readiness, percentages, gaps, development=(), evidence=None):
        rows = [
            {"dimension_key": key, "label": label, "classification": "REQUIRED",
             "percentage": float(percentages[key]), "assessed": True}
            for key, label in (("SAFETY", "Safety Awareness"), ("COMMUNICATION", "Communication Ability"))
        ]
        return {
            "evaluation_id": eid, "candidate_id": "c1", "candidate_name": "C", "evaluation_tier_display": "Full",
            "assessment_date": date, "readiness_status": readiness, "readiness_display": readiness,
            "overall_score": 0, "score_withheld": False, "competencies": rows,
            "gap_dimensions": list(gaps), "gap_priorities": {}, "development": list(development),
            "_evidence": evidence or {},
        }

    COMMUNICATION_CARD = {
        "dimension_key": "COMMUNICATION", "competency": "Communication Ability", "critical": False,
        "gap": "Communication Ability: below the level expected.", "not_demonstrated": ["Question 21: ..."],
        "training": "Professional communication in hospitality", "training_focus": "Guest requests",
        "priority": "Medium", "priority_display": "Medium",
    }

    def _hotel_pair(self):
        original = self._entry(
            "e1", "2026-10-25", "PARTIALLY_READY", {"SAFETY": 100, "COMMUNICATION": 50}, ["COMMUNICATION"],
            development=[self.COMMUNICATION_CARD],
            evidence={"COMMUNICATION": {"source": "AI", "rating": None, "note": "", "questions": [
                {"number": 21, "text": "A guest asks for an item housekeeping does not provide", "percentage": 0,
                 "matched": ["acknowledge request"], "missing": ["do not promise unavailable item"],
                 "critical_failure": False},
            ]}},
        )
        reassessment = self._entry(
            "e2", "2026-12-01", "READY", {"SAFETY": 100, "COMMUNICATION": 100}, [],
            evidence={"COMMUNICATION": {"source": "AI", "rating": None, "note": "", "questions": [
                {"number": 21, "text": "A technician must attend the room", "percentage": 100,
                 "matched": ["do not promise exact repair outcome", "confirm consent/access procedure."],
                 "missing": [], "critical_failure": False},
            ]}},
        )
        return original, reassessment

    def test_each_original_gap_shows_its_training_priority_and_reassessment_result(self):
        from api.dashboard.comparison_services import build_before_after

        result = build_before_after(list(self._hotel_pair()))
        [card] = result["gap_training"]
        self.assertEqual(card["training"], "Professional communication in hospitality")
        self.assertEqual(card["priority_display"], "Medium")
        self.assertEqual(card["outcome"], "CLOSED")
        self.assertEqual(card["outcome_display"], "No gap recorded in the reassessment: 50% → 100% (+50 pts).")

    def test_improvement_evidence_comes_from_the_recorded_answers(self):
        from api.dashboard.comparison_services import build_before_after

        evidence = build_before_after(list(self._hotel_pair()))["gap_training"][0]["improvement"]
        self.assertEqual(
            evidence["summary"],
            "Communication Ability improved from 50% to 100% (+50 pts). In the reassessment, the answer for this "
            "competency included every expected point:",
        )
        self.assertEqual(evidence["before"], [
            'Question 21 – A guest asks for an item housekeeping does not provide (scored 0%): '
            'the answer did not include "do not promise unavailable item".'
        ])
        self.assertEqual(evidence["after"], [
            'Question 21 – A technician must attend the room (scored 100%): '
            '"do not promise exact repair outcome", "confirm consent/access procedure".'
        ])
        self.assertTrue(evidence["note"])

    def test_a_gap_that_remains_has_no_improvement_evidence(self):
        from api.dashboard.comparison_services import build_before_after

        original, reassessment = self._hotel_pair()
        reassessment = self._entry("e2", "2026-12-01", "PARTIALLY_READY", {"SAFETY": 100, "COMMUNICATION": 50},
                                   ["COMMUNICATION"])
        [card] = build_before_after([original, reassessment])["gap_training"]
        self.assertEqual(card["outcome"], "REMAINS")
        self.assertIsNone(card["improvement"])

    def _review(self, payload, *, held=False, flags=(), summary_status="EVALUATED"):
        from types import SimpleNamespace

        from api.dashboard.comparison_services import _human_review_status

        corrections = SimpleNamespace(order_by=lambda *_: SimpleNamespace(first=lambda: None))
        evaluation = SimpleNamespace(is_held_for_review=held, evaluator_rating_corrections=corrections)
        report = SimpleNamespace(human_review_flags=list(flags), requires_human_review=bool(flags))
        summary = SimpleNamespace(status=summary_status, STATUS_REQUIRES_HUMAN_REVIEW="REQUIRES_HUMAN_REVIEW")
        return _human_review_status(payload=payload, report=report, summary=summary, evaluation=evaluation,
                                    language="en")

    def test_a_scheduled_evaluation_is_reviewed_by_its_evaluator(self):
        review = self._review({
            "executive_summary": {"score_source": "EVALUATOR_ASSESSMENT"},
            "evaluator_rating": {"rated_by_name": "Evaluator One", "rated_at": "2026-11-29T10:22:39+00:00"},
        }, summary_status="REQUIRES_HUMAN_REVIEW")
        self.assertEqual((review["status"], review["workflow"], review["required"]), ("REVIEWED", "SCHEDULED", False))
        self.assertEqual(review["status_display"], "Reviewed by Evaluator One on 2026-11-29.")
        self.assertIn("Evaluator One", review["summary"])
        self.assertIn("2026-11-29", review["summary"])

    def test_a_held_scheduled_evaluation_still_needs_review(self):
        review = self._review({"executive_summary": {"score_source": "EVALUATOR_ASSESSMENT"}}, held=True)
        self.assertEqual(review["status"], "REQUIRED")

    def test_an_ai_gap_alone_does_not_require_review_but_a_trigger_does(self):
        gap = {"flag_type": "below_threshold_competency", "requires_review": True}
        review = self._review({}, flags=[gap])
        self.assertEqual((review["status"], review["workflow"]), ("NOT_REVIEWED", "AI"))
        self.assertEqual(review["status_display"], "Fully automatic AI-Led Assessment result.")
        self.assertIn("Competency gaps", review["summary"])
        # An AI note on the answer is information only (HR-01).
        transcript = {"flag_type": "transcript_issue", "requires_review": True, "message": "Off-topic"}
        self.assertEqual(self._review({}, flags=[gap, transcript])["status"], "NOT_REVIEWED")
        missing = {"flag_type": "incomplete_response", "requires_review": True, "message": "Audio cut"}
        # A missing answer is a technical issue on the AI path, never a human review.
        self.assertEqual(self._review({}, flags=[gap, missing])["status"], "TECHNICAL_ISSUE")
        self.assertEqual(self._review({}, held=True)["status"], "ON_HOLD")

    def test_an_ai_result_released_by_a_reviewer_names_them_hr02(self):
        import datetime
        from types import SimpleNamespace

        from api.dashboard.comparison_services import _human_review_status

        reviewer = SimpleNamespace(get_full_name=lambda: "Rana Admin")
        evaluation = SimpleNamespace(
            is_held_for_review=False, review_status="APPROVED", REVIEW_APPROVED="APPROVED",
            reviewed_by=reviewer, reviewed_at=datetime.datetime(2026, 12, 15, 9, 0),
        )
        report = SimpleNamespace(human_review_flags=[], requires_human_review=False)
        summary = SimpleNamespace(status="EVALUATED", STATUS_REQUIRES_HUMAN_REVIEW="REQUIRES_HUMAN_REVIEW")
        review = _human_review_status(payload={}, report=report, summary=summary, evaluation=evaluation,
                                      language="ar")
        self.assertEqual(review["status"], "REVIEWED")
        self.assertEqual(review["status_display"], "اعتمدها Rana Admin بتاريخ 2026-12-15.")
