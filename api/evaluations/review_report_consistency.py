"""Cross-role validation for the manager's review of the sample reports
(15 Dec 2026). Runs the full-system chain harness for every role, EN and AR,
with two extra scenarios, and checks every rendered employer report for:

  * Top Risks list every gap card (no cap of three);
  * the readiness message names every gap (Partially Ready / Not Ready);
  * no "human review" wording when the report does not require review;
  * each risk score is 100 - the competency result and the level is never
    below its score band; Behavioral (integrity) at 0% is 100, not 8;
  * the certificate eligibility line: eligible only for Ready / Partially
    Ready, and a Partially Ready one names the gaps.

Extra scenarios:
  MANY_GAPS  60% of every competency's questions unanswered -> every
             competency is a gap (more than three)
  SAFETY_NOTE one answer with a possible safety concern -> Partially Ready,
             High gap card, certificate issued stating the gap (Option B)
  AI_NOTES   every answer carries an unsure AI reading -> evaluated, no
             human-review wording, not held

Added for the manager's review of the AI-Led sample reports (17 Dec 2026):

  * an AI-Led report shows no Human Review / manual evaluator wording at
    all: no "Human Review" row, no "Evaluator Ratings (Manual Assessment)",
    no "Not yet rated by an evaluator" (EN and AR);
  * no "No significant issues" beside a confirmed gap;
  * the Evidence Summary has a line for every gap competency;
  * an answer that scored 0 while showing some points is never described
    as "none demonstrated": its training card marks the points it showed,
    and its Evidence Summary line states the score and why;
  * every training card's score equals the recorded answer score.

  PARTIAL     every answer shows every approved point but the last (often
              the question's central point) -> zero scores with evidence

Not part of the normal suite. Run:
  python manage.py test api.evaluations.review_report_consistency --noinput
"""
import json
import math
import os
import re
import tempfile
from collections import defaultdict
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import override_settings

from api.core.constants import InterviewEvaluationTier
from api.evaluations import review_full_system_chain as chain
from api.reports.models import EvaluationReport

chain.OUT = Path(settings.BASE_DIR) / os.environ.get(
    "REVIEW_OUT", "docs/review/full_system_2026-12/report_consistency_results.json")

HUMAN_REVIEW_WORDS = re.compile(r"human review|manual review|reviewed by a human|مراجعة بشرية|يلزم أن يراجعها شخص", re.I)
# Nothing of this kind may appear in an AI-Led Assessment report (17 Dec 2026).
AI_LED_FORBIDDEN = re.compile(
    r"human review|manual review|manual assessment|evaluator ratings|not yet rated|reviewed by a person|"
    r"مراجعة بشرية|المراجعة البشرية|تقييم يدوي|تقييمات المقي|لم يتم تقييمه بعد|لم يراجعها شخص", re.I)
NO_ISSUES = re.compile(r"no significant issues|no issues detected|لا توجد مشاكل", re.I)
NONE_SHOWN = re.compile(r"none of the approved procedure steps|أيًّا من خطوات الإجراء المعتمد")
TAG = re.compile(r"<[^>]+>")


def band(score):
    """The level a risk score implies (risk = 100 - percentage)."""
    pct = 100 - score
    return "High" if pct < 40 else "Medium" if pct <= 70 else "Low"


RANK = {"Low": 0, "Medium": 1, "High": 2}


class ReportConsistencyReview(chain.FullSystemChainReview):
    def scenarios(self, role_code):
        base = [s for s in super().scenarios(role_code) if s[0] in os.environ.get(
            "REVIEW_BASE_SCENARIOS", "READY,CRIT_COMP_ZERO,ONE_ZERO_CRIT,UNSAFE,NONCRIT_ZERO,NON_ANSWER").split(",")]

        def many_gaps(qs):
            by_comp = defaultdict(list)
            for q in sorted(qs, key=lambda q: q.question_order):
                by_comp[self._comp(q)].append(q)
            plan = {}
            for items in by_comp.values():
                for q in items[: math.ceil(len(items) * 0.6)]:
                    plan[q.id] = "none"
            return plan

        base.append(("MANY_GAPS", InterviewEvaluationTier.FULL, many_gaps))
        base.append(("SAFETY_NOTE", InterviewEvaluationTier.FULL,
                     lambda qs: {sorted(qs, key=lambda q: q.question_order)[0].id: "free_text_risk"}))
        base.append(("AI_NOTES", InterviewEvaluationTier.FULL, lambda qs: {q.id: "low_confidence" for q in qs}))
        base.append(("PARTIAL", InterviewEvaluationTier.FULL, lambda qs: {q.id: "all_but_last" for q in qs}))
        return base

    def expected(self, scenario, role_code, questions, modes):
        if scenario == "MANY_GAPS":
            return {"readiness": "NOT_READY", "certificate": False}
        # Manager decision, 16 Dec 2026 (Option B): AI-Assisted Assessment is
        # fully automatic - nothing waits for a person.
        if scenario == "SAFETY_NOTE":
            return {"readiness": "PARTIALLY_READY", "certificate": True, "safety_gap": True, "not_held": True}
        if scenario == "AI_NOTES":
            return {"readiness": "READY", "certificate": True, "not_held": True}
        if scenario == "PARTIAL":
            # The outcome depends on each question's approved rule; only the
            # report's internal consistency is checked.
            return {"not_held": True}
        return super().expected(scenario, role_code, questions, modes)

    def _run(self, role_code, lang, tier, plan):
        self._html_dir = tempfile.mkdtemp()
        os.environ["REVIEW_DUMP_HTML"] = self._html_dir
        return super()._run(role_code, lang, tier, plan)

    def _observe(self, session, questions, modes, evaluation, summary):
        obs = super()._observe(session, questions, modes, evaluation, summary)
        report = EvaluationReport.objects.filter(evaluation=evaluation, report_status="ACTIVE").first()
        if not report:
            return obs
        p = report.report_payload or {}
        ex = p.get("executive_summary") or {}
        obs["plan_labels"] = [c.get("competency") for c in p.get("improvement_plan") or []]
        obs["safety_cards"] = [
            {"competency": c.get("competency"), "priority": c.get("priority"), "risk_level": c.get("risk_level"),
             "targeted": len(c.get("targeted_training") or [])}
            for c in p.get("improvement_plan") or [] if c.get("safety_concern")
        ]
        obs["top_risks_text"] = [r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)
                                 for r in ex.get("top_risks") or []]
        obs["employer_message"] = (ex.get("readiness_reason") or {}).get("employer_message", "")
        obs["eligibility"] = ex.get("certificate_eligibility") or {}
        obs["risks"] = {
            key: {"level": r.get("level"), "score": r.get("risk_score")}
            for key, r in (p.get("risk_indicators") or {}).items() if isinstance(r, dict) and "level" in r
        }
        pct = {}
        for row in p.get("competency_breakdown") or []:
            pct[(row.get("competency_code") or "").upper()] = row.get("percentage")
        obs["behavioral_pct"] = next((v for k, v in pct.items() if "BEHAV" in k or "INTEGR" in k), None)
        html_files = sorted(Path(self._html_dir).glob("*.html"))
        html = html_files[-1].read_text(encoding="utf-8") if html_files else ""
        # Template comments are not rendered text.
        text = re.sub(r"\s+", " ", TAG.sub(" ", re.sub(r"\{#.*?#\}", "", html)))
        snippet = lambda m: text[max(0, m.start() - 50): m.end() + 50]
        obs["human_review_mentions"] = sorted({snippet(m) for m in HUMAN_REVIEW_WORDS.finditer(text)})
        # 17 Dec 2026: an AI-Led report carries no Human Review or manual
        # evaluator wording at all (the session here is always AI-Led).
        obs["ai_led_forbidden"] = sorted({snippet(m) for m in AI_LED_FORBIDDEN.finditer(text)})
        obs["no_issues_text"] = sorted({snippet(m) for m in NO_ISSUES.finditer(text)})
        obs["html_checked"] = bool(html)
        # Evidence Summary vs Improvement Plan vs recorded scores.
        obs["evidence_categories"] = [e.get("category") for e in p.get("evidence_summary") or []]
        obs["evidence_findings"] = {e.get("source"): e.get("finding") for e in p.get("evidence_summary") or []}
        rows = {r.get("question_order"): r for r in report.response_evidence_summary or []}
        checks = []
        for card in p.get("improvement_plan") or []:
            for t in card.get("targeted_training") or []:
                row = rows.get(t.get("question_order")) or {}
                checks.append({
                    "q": t.get("question_order"),
                    "competency": card.get("competency"),
                    "score_display": t.get("score_display"),
                    "row_score": row.get("score"), "row_max": row.get("max_score"),
                    "matched": len(row.get("matched_indicators") or []),
                    "credit": row.get("credit_points_missing") or [],
                    "critical": bool(row.get("critical_failure")),
                    "scored_zero": t.get("scored_zero"),
                    "covers": [c.get("demonstrated") for c in t.get("covers") or []],
                    "outcome": t.get("outcome") or "",
                })
        obs["targeted_checks"] = checks
        obs["partial_zero_seen"] = sum(1 for c in checks if c["scored_zero"] and c["matched"] and not c["critical"])
        return obs

    def compare(self, scenario, role_code, questions, modes, obs, exp):
        problems = super().compare(scenario, role_code, questions, modes, obs, exp)
        if not obs.get("report"):
            return problems
        labels = [l for l in obs.get("plan_labels") or [] if l]
        risks = " | ".join(obs.get("top_risks_text") or [])
        missing = [l for l in labels if l not in risks]
        if missing:
            problems.append(f"Top Risks miss gap(s) {missing}")
        record = obs.get("readiness_record")
        if labels and record in ("PARTIALLY_READY", "NOT_READY"):
            msg = obs.get("employer_message") or ""
            absent = [l for l in labels if l not in msg]
            if absent:
                problems.append(f"readiness message does not name {absent}: {msg[:80]}")
        if not obs.get("html_checked"):
            problems.append("employer report HTML not captured")
        else:
            if obs.get("human_review_mentions") and not obs.get("human_review_required"):
                problems.append(f"human-review wording in an automatic report: {obs['human_review_mentions']}")
            if obs.get("ai_led_forbidden"):
                problems.append(f"Human Review / manual evaluator wording in an AI-Led report: {obs['ai_led_forbidden']}")
            if labels and obs.get("no_issues_text"):
                problems.append(f"'no issues' text beside confirmed gaps: {obs['no_issues_text']}")
        # Every gap competency has an Evidence Summary line.
        categories = " | ".join(c or "" for c in obs.get("evidence_categories") or [])
        no_evidence = [l for l in labels if l not in categories]
        if no_evidence:
            problems.append(f"Evidence Summary has no line for gap(s) {no_evidence}")
        findings = obs.get("evidence_findings") or {}
        for c in obs.get("targeted_checks") or []:
            try:
                recorded = f"{int(round(float(c['row_score'])))}/{int(round(float(c['row_max'])))}"
            except (TypeError, ValueError):
                recorded = None
            if recorded and c["score_display"] and c["score_display"] != recorded:
                problems.append(f"Q{c['q']} training card score {c['score_display']} != recorded {recorded}")
            if c["scored_zero"] and c["matched"] and not c["critical"]:
                if NONE_SHOWN.search(c["outcome"]):
                    problems.append(f"Q{c['q']} scored 0 with {c['matched']} point(s) shown, card says none")
                if c["covers"] and all(v is False for v in c["covers"]):
                    problems.append(f"Q{c['q']} scored 0 with points shown, every point marked not demonstrated")
                finding = next((f for s, f in findings.items() if s and re.search(rf"\b{c['q']}$", str(s))), "")
                if c["credit"] and finding and not re.search(r"Scored 0/|الدرجة 0/", finding):
                    problems.append(f"Q{c['q']} Evidence Summary line does not state the 0 score: {finding[:90]}")
        for key, risk in (obs.get("risks") or {}).items():
            score, level = risk.get("score"), risk.get("level")
            if isinstance(score, int) and level in RANK and RANK[level] < RANK[band(score)]:
                problems.append(f"{key} level {level} below its score band ({score})")
        integrity = (obs.get("risks") or {}).get("integrity_risk") or {}
        bp = obs.get("behavioral_pct")
        if bp is not None and isinstance(integrity.get("score"), int):
            if integrity["score"] != max(0, min(100, int(round(100 - float(bp))))):
                problems.append(f"integrity score {integrity['score']} != 100 - {bp}")
        elig = obs.get("eligibility") or {}
        if elig.get("eligible") and record not in ("READY", "PARTIALLY_READY"):
            problems.append(f"eligible certificate for {record}")
        if elig.get("eligible") and record == "PARTIALLY_READY" and not elig.get("gaps"):
            problems.append("Partially Ready eligibility line names no gaps")
        if obs.get("certificate_reason") == "HUMAN_REVIEW_PENDING":
            problems.append("certificate waits for a human review (Option B: never on the AI path)")
        if bool(elig.get("eligible")) != bool(obs.get("certificate_eligible")):
            problems.append("report eligibility line disagrees with the certificate gate")
        if obs.get("certificate_eligible") and not obs.get("certificate_issued"):
            problems.append("eligible but no certificate issued")
        if exp.get("safety_gap"):
            cards = obs.get("safety_cards") or []
            if not cards:
                problems.append("safety concern has no gap card")
            for card in cards:
                if card["priority"] not in ("High", "عالية") or card["risk_level"] != "High" or not card["targeted"]:
                    problems.append(f"safety gap card not High / no targeted training: {card}")
                cert_gaps = (obs.get("certificate_readiness") or {}).get("gaps") or []
                if card["competency"] not in cert_gaps and not any(card["competency"] in g for g in cert_gaps):
                    problems.append(f"certificate does not state the safety gap {card['competency']}: {cert_gaps}")
        if exp.get("not_held") and obs.get("human_review_required"):
            problems.append("AI notes made the report require human review")
        return problems

    def test_full_system_chain(self):
        with mock.patch.dict(os.environ, {}):
            super().test_full_system_chain()
