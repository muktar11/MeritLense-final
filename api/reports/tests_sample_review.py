"""Manager's review of the three sample reports (15 Dec 2026).

1. An AI note on an answer never reads as "needs human review" when the
   result was released automatically; the report's Human Review row uses the
   same technical-trigger rule as the Candidate Comparison.
2. Top Risks and the readiness message list every confirmed gap, not three.
3. The integrity risk score is 100 - the Behavioral result (0% is 100, not
   8) and its level follows the same bands as every other risk block.
4. A Partially Ready certificate is stated with the gaps it lists.
"""
from types import SimpleNamespace

from django.test import SimpleTestCase

from api.dashboard.review_triggers import has_technical_trigger
from api.evaluations.models import SessionEvaluationSummary
from api.evaluations.scoring_services import localize_scoring_explanation
from api.reports.services import EvaluationReportService as S


def _card(name, priority="High"):
    return {"competency": name, "priority": priority, "priority_display": priority, "targeted_training": []}


def _row(name, code, pct, status="BELOW_THRESHOLD"):
    return {
        "display_name": name, "competency_code": code, "percentage": pct, "pass_threshold": 60,
        "assessment_status": status, "completed_response_count": 3, "max_score": 10,
    }


class IntegrityRiskScoreTests(SimpleTestCase):
    def _block(self, pct, flags=(), status="BELOW_THRESHOLD"):
        item = {"display_name": "Behavioral Indicators", "assessment_status": "EVALUATED", "status": status}
        return S._integrity_risk_block(
            integrity_item=item, integrity_percentage=pct, human_review_flags=list(flags),
            integrity_flag_messages=[],
        )

    def test_zero_percent_is_a_risk_score_of_100(self):
        block = self._block(0.0)
        self.assertEqual((block["level"], block["risk_score"]), ("High", 100))

    def test_level_follows_the_score_bands(self):
        self.assertEqual(self._block(23.08)["level"], "High")
        self.assertEqual(self._block(55.0)["level"], "Medium")
        self.assertEqual(self._block(90.0, status="MEETS_THRESHOLD")["level"], "Low")
        self.assertEqual(self._block(90.0, status="MEETS_THRESHOLD")["risk_score"], 10)

    def test_ai_notes_do_not_raise_the_level_but_a_safety_concern_does(self):
        note = {"flag_type": "low_confidence_interpretation",
                "raw_message": "Uncertain or incomplete indicator observations need human review: X-01."}
        transcript = {"flag_type": "transcript_issue", "message": "Lacks detail"}
        self.assertEqual(self._block(90.0, [note, transcript], status="MEETS_THRESHOLD")["level"], "Low")
        concern = {"flag_type": "low_confidence_interpretation",
                   "raw_message": "Possible safety or compliance concern: uses bleach with ammonia."}
        self.assertEqual(self._block(90.0, [concern], status="MEETS_THRESHOLD")["level"], "High")


class AiNoteWordingTests(SimpleTestCase):
    RAW = [
        "Uncertain or incomplete indicator observations need human review: V2-HK-PRO-001-MI-01.",
        "Interpretation returned uncertainty notes that need human review.",
        "Interpretation confidence 0.4 is below the configured threshold 0.6.",
        "Negative indicator evidence recorded for human review (severity not yet assigned): N-1.",
        "Possible safety or compliance concern: mixes chemicals.",
        "Something new.",
    ]

    def test_notes_never_ask_for_human_review_or_show_indicator_ids(self):
        for language in ("en", "ar"):
            for raw in self.RAW:
                message = S._ai_note_message(raw, language)
                self.assertNotIn("human review", message.lower())
                self.assertNotIn("مراجعة بشرية", message)
                self.assertNotIn("MI-01", message)

    def test_safety_concern_detail_is_kept(self):
        self.assertIn("mixes chemicals", S._ai_note_message(self.RAW[4]))

    def test_stored_scoring_explanation_is_shown_with_the_new_wording(self):
        stored = "Score 3/5. Human review is still required for this response."
        for language in ("en", "ar"):
            text = localize_scoring_explanation(stored, language)
            self.assertNotIn("Human review is still required", text)
            self.assertNotIn("تتطلب مراجعة بشرية", text)


class HumanReviewRowTests(SimpleTestCase):
    def _required(self, flags):
        evaluation = SimpleNamespace(is_held_for_review=False)
        summary = SimpleNamespace(status=SessionEvaluationSummary.STATUS_EVALUATED)
        return S._actual_human_review_required(evaluation, summary, flags)

    def test_matches_the_comparison_rule(self):
        cases = [
            [],
            [{"flag_type": "low_confidence_interpretation", "requires_review": True}],
            [{"flag_type": "transcript_issue", "requires_review": True}],
            [{"flag_type": "critical_failure", "requires_review": True}],
            [{"flag_type": "translation_issue", "requires_review": True}],
            [{"flag_type": "incomplete_response", "requires_review": True}],
        ]
        for flags in cases:
            self.assertEqual(self._required(flags), has_technical_trigger(flags), flags)
        self.assertTrue(self._required(cases[4]))
        self.assertFalse(self._required(cases[1] + cases[2] + cases[3]))


class EveryGapIsListedTests(SimpleTestCase):
    NAMES = ["Safety Awareness", "Hygiene Standards", "Communication Ability",
             "Practical Task Execution", "Behavioral Indicators"]

    def test_top_risks_list_every_gap_card(self):
        plan = [_card(name) for name in self.NAMES]
        for language in ("en", "ar"):
            risks, _ = S._gap_specific_risks(
                improvement_plan=plan, top_strengths=[], top_risks=[], language=language,
            )
            self.assertEqual(len(risks), 5)
            for name in self.NAMES:
                self.assertTrue(any(name in risk for risk in risks), (name, language))

    def test_derived_risks_are_not_capped(self):
        rows = [_row(name, f"C{i}", 10.0 * i) for i, name in enumerate(self.NAMES)]
        _, risks = S._derive_top_strengths_and_risks(competency_breakdown=rows, critical_failures=[])
        self.assertEqual(len(risks), 5)

    def test_evaluator_risks_are_not_capped(self):
        dims = [(f"C{i}", name, 10 * i) for i, name in enumerate(self.NAMES)]
        _, risks = S._evaluator_top_strengths_and_risks(dims, critical_failures=[])
        self.assertEqual(len(risks), 5)

    def test_readiness_message_names_the_gaps(self):
        risk = {"safety_risk": {"level": "High"}}
        for code, override in (("PARTIALLY_READY", False), ("NOT_READY", False), ("NOT_READY", True)):
            message = S._build_employer_readiness_message(
                readiness_indicator={"code": code}, risk_indicators=risk, override_triggered=override,
                has_gaps=True, gap_names=self.NAMES[3:],
            )
            self.assertNotIn("Safety readiness gap", message)
            self.assertIn("Practical Task Execution, Behavioral Indicators", message)
            self.assertEqual("critical readiness requirement" in message, override)
        arabic = S._build_employer_readiness_message(
            readiness_indicator={"code": "NOT_READY"}, risk_indicators=risk, override_triggered=False,
            language="ar", has_gaps=True, gap_names=["السلامة"],
        )
        self.assertIn("السلامة", arabic)

    def test_ready_without_gaps_is_unchanged(self):
        message = S._build_employer_readiness_message(
            readiness_indicator={"code": "READY"}, risk_indicators={"safety_risk": {"level": "Low"}},
            override_triggered=False,
        )
        self.assertEqual(message, "Candidate meets the assessment criteria for this role.")
