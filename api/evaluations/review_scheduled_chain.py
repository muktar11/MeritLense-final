"""Full-system assessment review: the evaluator-led (scheduled) path.

A scheduled assessment is rated by an evaluator on five competencies;
readiness is the average of four (Behavioral excluded, SCH-06) with the
40 / 60 boundaries (OUT-01), and a confirmed critical safety failure is Not
Ready whatever the average (decision B, 20 Oct 2026). For each role this
takes a scheduled Full assessment (answers scored as reference only, SCH-07)
through submit_evaluator_rating - the production entry point - and records
readiness, report, certificate, QR verification and Human Review status:

  SCH_READY       all five rated 80                  -> Ready, certificate
  SCH_PARTIAL     all five rated 50                  -> Partially Ready, certificate lists gaps
  SCH_NOT_READY   all five rated 30                  -> Not Ready, no certificate
  SCH_CSF         all 90 + confirmed critical safety failure -> Not Ready, no certificate
  SCH_NA_HYGIENE  four rated 70, Hygiene rated 0     -> for a role where Hygiene is N/A
                                                        readiness should not move (70 -> Ready)
  SCH_CORRECTION  rated 50, then corrected to 80     -> Ready; earlier certificate no longer VALID

Not part of the normal suite. Run:
  python manage.py test api.evaluations.review_scheduled_chain.ScheduledChainReview.run_review --noinput
"""
import json
import time
import traceback
from collections import Counter

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from api.dashboard.comparison_services import _human_review_status
from api.evaluations.certificate_services import certificate_eligibility
from api.evaluations.evaluator_rating_services import correct_evaluator_rating, submit_evaluator_rating
from api.evaluations.models import Certificate, Evaluation
from api.evaluations.review_full_system_chain import (
    LANGS, OUT, PROFILES, ROLES_FILTER, SCENARIOS_FILTER, FullSystemChainReview,
)
from api.reports.models import EvaluationReport
from api.sessions.services import InterviewSessionService, QuestionGenerationService
from api.translation.services import AIProcessingOrchestrationService, ResponseInterpretationService
from api.evaluations.tests_launch_safeguards import Extractor
from api.core.constants import InterviewEvaluationTier
from api.sessions.models import CandidateResponse
from unittest import mock

SCHEDULED_OUT = OUT.with_name("scheduled_results.json") if OUT.name == "chain_results.json" else OUT


def ratings(value, hygiene=None, csf=False):
    r = {"safety_awareness": value, "hygiene": value if hygiene is None else hygiene, "communication": value,
         "task_execution": value, "behavior_integrity": value,
         "competency_notes": {k: f"Evidence note {k}" for k in
                              ("safety_awareness", "hygiene", "communication", "task_execution", "behavior_integrity")},
         "comments": "Review run"}
    if csf:
        r.update(critical_safety_failure=True, critical_safety_failure_note="Left a child unattended near the pool.")
    return r


SCENARIOS = {
    "SCH_READY": [ratings(80)],
    "SCH_PARTIAL": [ratings(50)],
    "SCH_NOT_READY": [ratings(30)],
    "SCH_CSF": [ratings(90, csf=True)],
    "SCH_NA_HYGIENE": [ratings(70, hygiene=0)],
    "SCH_CORRECTION": [ratings(50), ratings(80)],
}


class ScheduledChainReview(FullSystemChainReview):
    def _scheduled(self, role_code, lang):
        session = self._session(role_code, lang, InterviewEvaluationTier.FULL)
        session.scheduled_start_at = timezone.now() - timezone.timedelta(hours=1)
        session.save(update_fields=["scheduled_start_at"])
        questions = list(QuestionGenerationService.generate_questions(session))
        extractor = Extractor("complete")
        with mock.patch.object(ResponseInterpretationService, "get_provider", return_value=extractor):
            for q in questions:
                extractor.calls = 0
                r = CandidateResponse.objects.create(session=session, question=q, transcript="(answer)",
                                                     original_transcript="(answer)", transcript_language=lang.lower())
                AIProcessingOrchestrationService.interpret_response(response=r)
                r.refresh_from_db()
                AIProcessingOrchestrationService.prepare_evaluation_input(response=r)
        summary = InterviewSessionService.generate_completed_session_outputs(session)
        evaluation = Evaluation.objects.filter(session=session).order_by("-id").first()
        return session, evaluation, summary

    def _verify(self, cert):
        if cert is None:
            return None
        res = APIClient().get(f"/api/v1/evaluations/certificates/verify/{cert['verification_id']}")
        return (res.json() if res.status_code == 200 else {}).get("status") or res.status_code

    def _observe_scheduled(self, evaluation, summary, prof):
        evaluation.refresh_from_db()
        obs = {"readiness": evaluation.readiness_status, "score": float(evaluation.score or 0)}
        obs["certificate_eligibility"] = list(certificate_eligibility(evaluation, summary))
        cert = Certificate.objects.filter(evaluation=evaluation).first()
        obs["certificate"] = ({"verification_id": str(cert.verification_id), "hash": cert.pdf_hash,
                               "issued": bool(cert.pdf_file)} if cert else None)
        obs["certificate_status"] = evaluation.certificate_status
        obs["qr"] = self._verify(obs["certificate"]) if cert and cert.pdf_file else None
        if cert and cert.pdf_file:
            obs["certificate_readiness"] = self._certificate_readiness(evaluation, summary)
        report = EvaluationReport.objects.filter(evaluation=evaluation, report_status="ACTIVE").first()
        obs["active_reports"] = EvaluationReport.objects.filter(evaluation=evaluation, report_status="ACTIVE").count()
        if report:
            p = report.report_payload or {}
            ex = p.get("executive_summary") or {}
            obs["report_readiness"] = (ex.get("readiness_indicator") or {}).get("code")
            obs["report_human_review_required"] = (p.get("metadata") or {}).get("requires_human_review")
            obs["breakdown"] = [{"code": c.get("competency_code"), "score": c.get("score_display"),
                                 "na": c.get("not_applicable")} for c in p.get("competency_breakdown") or []]
            obs["plan"] = [c.get("dimension") for c in p.get("improvement_plan") or []]
            if summary is not None:
                hr = _human_review_status(payload=p, report=report, summary=summary, evaluation=evaluation,
                                          language="en")
                obs["comparison_human_review"] = {"status": hr["status"], "workflow": hr["workflow"],
                                                  "summary": hr["summary"][:160]}
        obs["summary_status"] = getattr(summary, "status", None)
        return obs

    def _check(self, scenario, role_code, obs, history):
        prof = PROFILES[role_code]
        hygiene_na = "hygiene_standards" in prof["not_applicable"]
        expected = {"SCH_READY": "READY", "SCH_PARTIAL": "PARTIALLY_READY", "SCH_NOT_READY": "NOT_READY",
                    "SCH_CSF": "NOT_READY", "SCH_CORRECTION": "READY",
                    "SCH_NA_HYGIENE": "READY" if hygiene_na else None}[scenario]
        problems = []
        if expected and obs["readiness"] != expected:
            problems.append(f"readiness {obs['readiness']} (score {obs['score']}), expected {expected}"
                            + (" - Hygiene is N/A for this role but counted in the average" if scenario == "SCH_NA_HYGIENE" else ""))
        if obs.get("report_readiness") and obs["report_readiness"] != obs["readiness"]:
            problems.append(f"report readiness {obs['report_readiness']} != evaluation {obs['readiness']}")
        issued = bool(obs["certificate"] and obs["certificate"]["issued"]) and obs["qr"] == "VALID"
        want_cert = obs["readiness"] in ("READY", "PARTIALLY_READY")
        if issued != want_cert:
            problems.append(f"certificate valid={issued} for {obs['readiness']} (eligibility {obs['certificate_eligibility']})")
        if issued and obs.get("certificate_readiness", {}).get("code") != obs["readiness"]:
            problems.append(f"certificate states {obs['certificate_readiness'].get('code')}, evaluation {obs['readiness']}")
        if issued and obs["readiness"] == "PARTIALLY_READY" and not obs["certificate_readiness"].get("gaps"):
            problems.append("Partially Ready certificate lists no gaps (CER-03)")
        if obs.get("report_human_review_required"):
            problems.append("report shows Human Review Required on an evaluator-rated result")
        chr_ = obs.get("comparison_human_review")
        if chr_ and chr_["status"] not in ("COMPLETED", "REVIEWED"):  # HR-02 (#282): "Reviewed by [evaluator]"
            problems.append(f"comparison Human Review {chr_['status']} on an evaluator-rated result")
        if obs["active_reports"] != 1:
            problems.append(f"{obs['active_reports']} active reports")
        if hygiene_na:
            shown = [b for b in obs.get("breakdown") or [] if b["code"] in ("hygiene_standards", "hygiene")]
            if shown and not shown[0].get("na"):
                problems.append(f"N/A Hygiene shown in the report breakdown with a rating ({shown[0]['score']})")
            if "HYGIENE" in (obs.get("plan") or []):
                problems.append("gap card for N/A Hygiene")
        if scenario == "SCH_CORRECTION" and len(history) == 2:
            before, after = history
            if before["certificate"] and before["certificate"]["verification_id"] == (after["certificate"] or {}).get("verification_id") \
                    and before["certificate"]["hash"] != (after["certificate"] or {}).get("hash"):
                problems.append("corrected certificate reuses the earlier QR id with a new PDF")
            earlier = self._verify(before["certificate"]) if before["certificate"] else None
            if before["certificate"] and before["certificate"]["verification_id"] != (after["certificate"] or {}).get("verification_id") \
                    and earlier == "VALID":
                problems.append("earlier certificate still verifies VALID after the correction")
        return problems

    def run_review(self):
        roles = ROLES_FILTER or sorted(PROFILES)
        results = []
        from django.test import override_settings as _o
        with _o(MEDIA_ROOT=self.media):
            for role_code in roles:
                for lang in LANGS:
                    for scenario, steps in SCENARIOS.items():
                        if SCENARIOS_FILTER and scenario not in SCENARIOS_FILTER:
                            continue
                        row = {"role": role_code, "lang": lang, "scenario": scenario}
                        started = time.monotonic()
                        try:
                            session, evaluation, summary = self._scheduled(role_code, lang)
                            history = []
                            for i, step in enumerate(steps):
                                if i == 0:
                                    submit_evaluator_rating(evaluation, ratings=step, actor=self.owner)
                                else:
                                    correct_evaluator_rating(evaluation, ratings=step, reason="Review correction",
                                                             actor=self.owner)
                                history.append(self._observe_scheduled(evaluation, summary, PROFILES[role_code]))
                            row.update(observed=history, problems=self._check(scenario, role_code, history[-1], history))
                        except Exception as exc:
                            row.update(problems=[f"ERROR {type(exc).__name__}: {exc}"], trace=traceback.format_exc()[-2000:])
                        row["seconds"] = round(time.monotonic() - started, 1)
                        results.append(row)
                        status = "OK" if not row["problems"] else "; ".join(row["problems"])[:300]
                        print(f"{role_code:28} {lang} {scenario:15} {row['seconds']:6}s {status}", flush=True)
        problems = Counter(p.split(" (")[0][:90] for r in results for p in r["problems"])
        SCHEDULED_OUT.write_text(json.dumps({"generated": timezone.now().isoformat(), "runs": len(results),
                                             "failed_runs": sum(1 for r in results if r["problems"]),
                                             "problem_kinds": problems.most_common(), "results": results},
                                            ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        print(f"\nRuns {len(results)}  with problems {sum(1 for r in results if r['problems'])}")
        for kind, n in problems.most_common(25):
            print(f"  {n:4}  {kind}")
