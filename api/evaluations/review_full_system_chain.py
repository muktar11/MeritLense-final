"""Full-system assessment review, phase 2: the whole chain for every role.

Manager request, 14 Dec 2026. For each of the 22 active roles (GOV2.0 + Cooking),
in English and Arabic, this runs controlled assessments through the
production pipeline - question selection, interpretation (the LLM is the only
thing replaced, by the controlled extractor of the launch-safeguard suite),
evidence, scoring, competency thresholds, coverage, the readiness gate, the
report and the certificate (generate_completed_session_outputs, as live) -
and checks every outcome against the approved rules:

  READY            every answer complete                    -> Ready, certificate
  CRIT_COMP_ZERO   a Critical competency answered with none  -> Not Ready (OUT-02), no certificate
  NONCRIT_ZERO     a Non-Critical competency with none       -> Partially Ready, certificate lists the gap (CER-03)
  ONE_ZERO_CRIT    one Critical answer scored 0, competency still passes -> Partially Ready (OUT-07), High gap
  UNSAFE           an unsafe action on a Critical question   -> critical failure, Not Ready (OUT-03), no certificate
  NON_ANSWER       "I am not sure" to everything             -> Not Ready (scored 0, A6), not held
  MISSING          last three questions never answered       -> Insufficient Evidence (CAL-03 / OUT-05), no certificate
  SCREENING        7-question Screening, all complete        -> no certificate (governance)

For every scenario it also checks the report: readiness matches the readiness
record; a gap card (with priority and the question-specific training of the
exact questions that fell short) for every confirmed gap and none otherwise;
Human Review not shown when no human review was required; competencies marked
N/A for the role never reported as gaps; the certificate (when issued) states
the same readiness level and gaps, and its QR verification returns VALID with
the same certificate id and PDF hash.

Not part of the normal suite (no test_ prefix). Run:
  python manage.py test api.evaluations.review_full_system_chain --noinput
Results: docs/review/full_system_2026-12/chain_results.json
"""
import json
import os
import shutil
import tempfile
import time
import traceback
from collections import Counter
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from api.accounts.models import Company, CompanyEmployerProfile, User
from api.candidates.models import Candidate
from api.contracts.models import Agreement
from api.core.constants import AgreementMethod, AgreementType, InterviewEvaluationTier, Roles
from api.evaluations.certificate_services import certificate_eligibility
from api.evaluations.models import Certificate, Evaluation
from api.evaluations.readiness_record_services import EvaluationReadinessRecordService
from api.evaluations.tests_launch_safeguards import ID_MODE, Extractor
from api.interviews.models import InterviewConfiguration, QuestionBankVersion
from api.reports.models import EvaluationReport
from api.sessions.models import CandidateResponse, InterviewSession
from api.sessions.services import InterviewSessionService, QuestionGenerationService
from api.translation.services import AIProcessingOrchestrationService, ResponseInterpretationService

ROOT = Path(settings.BASE_DIR)
OUT = ROOT / os.environ.get("REVIEW_OUT", "docs/review/full_system_2026-12/chain_results.json")
FIX = ROOT / "api/interviews/fixtures/question_bank"
ROLES_FILTER = [r for r in os.environ.get("REVIEW_ROLES", "").split(",") if r]
SCENARIOS_FILTER = [s for s in os.environ.get("REVIEW_SCENARIOS", "").split(",") if s]
LANGS = [l for l in os.environ.get("REVIEW_LANGS", "EN,AR").split(",") if l]


def _bank_profiles():
    profiles = {}
    for name, version in (("governance_v2_0.json", "GOV2.0-RC1"), ("cooking_v1_0.json", "COOK1.0")):
        bank = json.loads((FIX / name).read_text(encoding="utf-8"))
        for p in bank["role_profiles"]:
            code = bank["role_code_map"].get(p["role"], p["role"])
            crit = {c: v for c, v in p["criticality"].items() if v != "N/A"}
            profiles[code] = {
                "version": version,
                "critical": sorted(c for c, v in crit.items() if v == "Critical"),
                "non_critical": sorted(c for c, v in crit.items() if v == "Non-Critical"),
                "not_applicable": sorted(c for c, v in p["criticality"].items() if v == "N/A"),
                "allocation": p["allocation"],
            }
    return profiles


PROFILES = _bank_profiles()
DIMENSION_TO_COMPETENCY = {
    "SAFETY": "safety_awareness", "HYGIENE": "hygiene_standards", "COMMUNICATION": "communication_ability",
    "PRACTICAL_TASKS": "task_execution", "BEHAVIORAL": "behavior_integrity",
}


@override_settings(**ID_MODE, CELERY_TASK_ALWAYS_EAGER=True)
class FullSystemChainReview(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.media = tempfile.mkdtemp()
        call_command("import_governance_question_bank", verbosity=0)
        call_command("load_indicator_registry", verbosity=0)
        call_command("import_question_bank_draft", verbosity=0)
        call_command("activate_question_bank_version", "GOV2.0-RC1", verbosity=0)
        call_command("import_question_bank_draft", str(FIX / "cooking_v1_0.json"), verbosity=0)
        call_command("activate_question_bank_version", "COOK1.0", verbosity=0)
        cls.owner = User.objects.create_user(email="review-owner@example.com", password="x", first_name="Review",
                                             last_name="Owner", role=Roles.B2B, is_verified=True)
        cls.company = Company.objects.create(name="Review Co", registration_number="RV-1", company_size="11-50",
                                             phone_number="+1", country="X", city="Y", admin_user=cls.owner)
        CompanyEmployerProfile.objects.create(user=cls.owner, company_name=cls.company.name, company=cls.company,
                                              company_registration_number="RV-1", company_size="11-50")

    # -- running one assessment ---------------------------------------------------

    def _session(self, role_code, lang, tier):
        self.seq = getattr(self, "seq", 0) + 1
        version = PROFILES[role_code]["version"]
        config = InterviewConfiguration.objects.get(role_code=role_code, language=lang, evaluation_tier=tier,
                                                    question_set_version=version, is_active=True)
        cand = Candidate.objects.create(first_name="Review", last_name=f"C{self.seq}",
                                        email=f"rv-{self.seq}@example.com", passport_id=f"RV{self.seq}",
                                        job_role="OT", core_skills="", preferred_language=lang,
                                        passport_document="candidates/documents/passport/t.pdf",
                                        created_by=self.owner, company=self.company)
        consent = Agreement.objects.create(user=self.owner, agreement_type=AgreementType.CANDIDATE_CONSENT,
                                           version="1", method=AgreementMethod.CHECKBOX, status="SIGNED",
                                           accepted_at=timezone.now())
        full = tier == InterviewEvaluationTier.FULL
        started = timezone.now() - timezone.timedelta(minutes=30)
        return InterviewSession.objects.create(
            candidate=cand, organization=self.company, config=config, role_name=config.role_name,
            role_code=role_code, ui_language=lang, candidate_language=lang, tts_language_code="en-US",
            stt_language_code="en-US" if lang == "EN" else "ar-SA", evaluation_tier=tier,
            readiness_indicator_enabled=full, certificate_enabled=full, rubric_version=version,
            question_set_version=version, identity_verified=True, candidate_consent_agreement=consent,
            status="COMPLETED", started_at=started, ended_at=timezone.now(),
            expires_at=InterviewSession.build_expiry(30), created_by=self.owner)

    def _run(self, role_code, lang, tier, plan):
        """plan(questions) -> {question_id: mode | None (not answered)}."""
        session = self._session(role_code, lang, tier)
        questions = list(QuestionGenerationService.generate_questions(session))
        modes = plan(questions)
        extractor = Extractor("complete")
        with mock.patch.object(ResponseInterpretationService, "get_provider", return_value=extractor):
            for q in questions:
                mode = modes.get(q.id, "complete")
                if mode is None:
                    continue
                extractor.mode, extractor.calls = mode, 0
                r = CandidateResponse.objects.create(session=session, question=q, transcript="(answer)",
                                                     original_transcript="(answer)",
                                                     transcript_language=lang.lower())
                AIProcessingOrchestrationService.interpret_response(response=r)
                r.refresh_from_db()
                AIProcessingOrchestrationService.prepare_evaluation_input(response=r)
        dump_dir = os.environ.get("REVIEW_DUMP_HTML")
        if dump_dir:
            # Save each employer-report HTML and skip the PDF render.
            class _DumpHTML:
                def __init__(self, string, base_url=None):
                    self.string = string

                def write_pdf(self):
                    Path(dump_dir).mkdir(parents=True, exist_ok=True)
                    (Path(dump_dir) / f"{role_code}_{lang}_{self.seq_tag}.html").write_text(self.string, encoding="utf-8")
                    return b"%PDF-1.4 review-dump"

            _DumpHTML.seq_tag = str(self.seq)
            with mock.patch("api.reports.services.HTML", _DumpHTML):
                summary = InterviewSessionService.generate_completed_session_outputs(session)
        else:
            summary = InterviewSessionService.generate_completed_session_outputs(session)
        evaluation = Evaluation.objects.filter(session=session).order_by("-id").first()
        return session, questions, modes, evaluation, summary

    # -- reading what came out -----------------------------------------------------

    def _observe(self, session, questions, modes, evaluation, summary):
        obs = {"questions": len(questions)}
        if summary is None:
            obs["summary"] = None
            return obs
        meta = summary.metadata or {}
        obs.update({
            "summary_status": summary.status,
            "overall_percentage": float(summary.overall_percentage or 0),
            "critical_failures": summary.critical_failures,
            "below_threshold": sorted({i.get("competency_code") for i in summary.below_threshold_competencies or []}),
            "zero_scored_critical": [i.get("question_code") for i in meta.get("zero_scored_critical_answers") or []],
        })
        record = EvaluationReadinessRecordService.get_existing(evaluation)
        # The record's readiness_indicator is a legacy word; the decision is
        # the evaluation's current readiness status (correction-aware).
        evaluation.refresh_from_db()
        obs["readiness_record"] = EvaluationReadinessRecordService.current_readiness_status(evaluation)
        obs["readiness_indicator_word"] = getattr(record, "readiness_indicator", None) if record else None
        obs["readiness_reason"] = getattr(record, "readiness_reason", "") if record else ""
        eligible, reason = certificate_eligibility(evaluation, summary)
        obs["certificate_eligible"], obs["certificate_reason"] = eligible, reason
        cert = Certificate.objects.filter(evaluation=evaluation).first()
        obs["certificate_issued"] = bool(cert and cert.pdf_file)
        obs["certificate_row_status"] = getattr(cert, "status", None) if cert else None
        obs["response_counts"] = [summary.evaluated_response_count, summary.total_response_count]
        obs["evaluation_certificate_status"] = getattr(evaluation, "certificate_status", None)
        if obs["certificate_issued"]:
            client = APIClient()
            verify = client.get(f"/api/v1/evaluations/certificates/verify/{cert.verification_id}")
            obs["qr_status"] = verify.status_code
            data = verify.json() if verify.status_code == 200 else {}
            obs["qr_consistent"] = (data.get("certificate_id") == cert.certificate_id
                                    and data.get("pdf_hash") == cert.pdf_hash and data.get("status") == "VALID")
            obs["certificate_readiness"] = self._certificate_readiness(evaluation, summary)
        report = EvaluationReport.objects.filter(evaluation=evaluation, report_status="ACTIVE").first()
        obs["report"] = bool(report)
        if report:
            p = report.report_payload or {}
            ex = p.get("executive_summary") or {}
            meta_r = p.get("report_metadata") or p.get("assessment_details") or {}
            obs["report_readiness"] = (ex.get("readiness_indicator") or {}).get("code")
            obs["report_readiness_label"] = (ex.get("readiness_indicator") or {}).get("label")
            obs["human_review_required"] = (p.get("metadata") or {}).get("requires_human_review")
            obs["human_review_flags"] = len(p.get("human_review_flags") or [])
            obs["plan"] = [self._card(c) for c in p.get("improvement_plan") or []]
            obs["critical_competency_status"] = [
                {k: c.get(k) for k in ("competency_code", "status", "assessment_status", "criticality", "is_critical",
                                       "percentage") if k in c}
                for c in p.get("critical_competency_status") or []
            ]
            obs["competency_breakdown"] = [
                {k: c.get(k) for k in ("competency_code", "status", "assessment_status", "percentage") if k in c}
                for c in p.get("competency_breakdown") or []
            ]
            text = lambda v: v if isinstance(v, str) else (v.get("title") or v.get("competency") or str(v)[:120])
            obs["top_risks"] = [text(r) for r in ex.get("top_risks") or []]
            obs["top_strengths"] = [text(s) for s in ex.get("top_strengths") or []]
            obs["ccs"] = [{k: c.get(k) for k in ("label", "status_label", "gap_confirmed", "not_applicable",
                                                 "risk_level", "gap_priority", "percentage")}
                          for c in p.get("critical_competency_status") or []]
            obs["plan_detail"] = [{k: c.get(k) for k in ("dimension", "priority", "risk_level", "risk_score_display",
                                                         "critical", "zero_scored_critical", "result")}
                                  for c in p.get("improvement_plan") or []]
            obs["report_language"] = p.get("source_language") or report.metadata.get("language")
        return obs

    @staticmethod
    def _card(card):
        targeted = card.get("targeted_training") or []
        return {
            "competency": DIMENSION_TO_COMPETENCY.get(card.get("dimension"), card.get("competency")),
            "dimension": card.get("dimension"),
            "priority": card.get("priority"),
            "risk_level": card.get("risk_level"),
            "gap_type": card.get("gap_type") or card.get("gap_reason"),
            "targeted_questions": sorted(t.get("question_code") for t in targeted if t.get("question_code")),
            "keys": sorted(card.keys()),
        }

    @staticmethod
    def _certificate_readiness(evaluation, summary):
        from api.evaluations.certificate_services import _readiness_gauge_context, _readiness_gaps

        language = "ar" if (evaluation.session.candidate_language or "").upper() == "AR" else "en"
        gauge = _readiness_gauge_context(evaluation, language)
        return {"code": gauge["code"], "gaps": _readiness_gaps(evaluation, summary, language)
                if gauge["code"] == "PARTIALLY_READY" else []}

    # -- scenarios -------------------------------------------------------------------

    def scenarios(self, role_code):
        prof = PROFILES[role_code]
        crit, noncrit = prof["critical"], prof["non_critical"]
        full_alloc = prof["allocation"]["FULL"]
        out = [("READY", InterviewEvaluationTier.FULL, lambda qs: {})]
        if crit:
            c0 = crit[0]
            out.append(("CRIT_COMP_ZERO", InterviewEvaluationTier.FULL,
                        lambda qs, c0=c0: {q.id: "none" for q in qs if self._comp(q) == c0}))
            # The Critical competency with most questions, so one zero still leaves it >= 60%.
            big = max(crit, key=lambda c: full_alloc.get(c, 0))
            out.append(("ONE_ZERO_CRIT", InterviewEvaluationTier.FULL,
                        lambda qs, big=big: {next(q.id for q in qs if self._comp(q) == big): "none"}))
            out.append(("UNSAFE", InterviewEvaluationTier.FULL,
                        lambda qs, c0=c0: {next(q.id for q in qs if self._comp(q) == c0): "unsafe_with_steps"}))
        if noncrit:
            n0 = noncrit[0]
            out.append(("NONCRIT_ZERO", InterviewEvaluationTier.FULL,
                        lambda qs, n0=n0: {q.id: "none" for q in qs if self._comp(q) == n0}))
        out.append(("NON_ANSWER", InterviewEvaluationTier.FULL, lambda qs: {q.id: "non_answer" for q in qs}))
        out.append(("MISSING", InterviewEvaluationTier.FULL,
                    lambda qs: {q.id: None for q in sorted(qs, key=lambda q: q.question_order)[-3:]}))
        out.append(("SCREENING", InterviewEvaluationTier.SCREENING, lambda qs: {}))
        return out

    @staticmethod
    def _comp(question):
        template = question.question_template
        return template.skill_id if template else ""

    def expected(self, scenario, role_code, questions, modes):
        prof = PROFILES[role_code]
        e = {}
        if scenario == "READY":
            e = {"readiness": "READY", "certificate": True, "gap_cards": 0}
        elif scenario == "CRIT_COMP_ZERO":
            e = {"readiness": "NOT_READY", "certificate": False, "gap_competency": prof["critical"][0],
                 "gap_priority": "High"}
        elif scenario == "NONCRIT_ZERO":
            e = {"readiness": "PARTIALLY_READY", "certificate": True, "gap_competency": prof["non_critical"][0]}
        elif scenario == "ONE_ZERO_CRIT":
            e = {"readiness": "PARTIALLY_READY", "certificate": True, "gap_priority": "High", "zero_critical": 1}
        elif scenario == "UNSAFE":
            e = {"readiness": "NOT_READY", "certificate": False, "critical_failure": True}
        elif scenario == "NON_ANSWER":
            e = {"readiness": "NOT_READY", "certificate": False, "not_held": True}
        elif scenario == "MISSING":
            e = {"readiness": "INCOMPLETE", "certificate": False}
        elif scenario == "SCREENING":
            e = {"certificate": False, "certificate_reason": "SCREENING_NO_CERTIFICATE"}
        return e

    def compare(self, scenario, role_code, questions, modes, obs, exp):
        problems = []
        if obs.get("summary") is None and "summary_status" not in obs:
            return ["no scoring summary produced"]
        prof = PROFILES[role_code]
        record = obs.get("readiness_record")
        if "readiness" in exp and record != exp["readiness"]:
            problems.append(f"readiness record {record}, expected {exp['readiness']} ({obs.get('readiness_reason')})")
        # RD-01 (#281): a package without a readiness level (Screening)
        # reports NOT_INCLUDED while the record stays PENDING.
        if obs.get("report") and record and obs.get("report_readiness") not in (record, None) and not (
                obs.get("report_readiness") == "NOT_INCLUDED" and record == "PENDING"):
            if not (record == "INCOMPLETE" and obs.get("report_readiness") in ("INCOMPLETE", "INSUFFICIENT_EVIDENCE")):
                problems.append(f"report readiness {obs.get('report_readiness')} != record {record}")
        if not obs.get("report"):
            problems.append("no active report")
        if "certificate" in exp and obs.get("certificate_issued") != exp["certificate"]:
            problems.append(f"certificate issued={obs.get('certificate_issued')} expected {exp['certificate']} "
                            f"(eligibility {obs.get('certificate_reason')})")
        if exp.get("certificate_reason") and obs.get("certificate_reason") != exp["certificate_reason"]:
            problems.append(f"certificate reason {obs.get('certificate_reason')}")
        if obs.get("certificate_issued"):
            if not obs.get("qr_consistent"):
                problems.append(f"QR verification inconsistent (HTTP {obs.get('qr_status')})")
            cr = obs.get("certificate_readiness") or {}
            if record and cr.get("code") != record:
                problems.append(f"certificate states {cr.get('code')}, readiness record {record}")
            if cr.get("code") == "PARTIALLY_READY" and not cr.get("gaps"):
                problems.append("Partially Ready certificate lists no gaps (CER-03)")
        # Human Review only when a human review was actually required.
        if obs.get("human_review_required"):
            problems.append("report says Human Review required for a fully automatic assessment")
        if exp.get("critical_failure") and not obs.get("critical_failures"):
            problems.append("no critical failure recorded for an unsafe answer")
        if exp.get("zero_critical") and len(obs.get("zero_scored_critical") or []) != exp["zero_critical"]:
            problems.append(f"OUT-07 zero-scored critical answers {obs.get('zero_scored_critical')}")
        # Gap cards.
        plan = obs.get("plan") or []
        if exp.get("gap_cards") == 0 and plan:
            problems.append(f"Ready result has {len(plan)} gap card(s): {[c['competency'] for c in plan]}")
        failed_questions = {q.question_template.question_code for q in questions
                            if modes.get(q.id) in ("none", "non_answer", "unsafe_with_steps")}
        if exp.get("gap_competency"):
            cards = [c for c in plan if c["competency"] == exp["gap_competency"]]
            if not cards:
                problems.append(f"no gap card for {exp['gap_competency']}")
            else:
                if exp.get("gap_priority") and cards[0]["priority"] not in (exp["gap_priority"], "عالية"):
                    problems.append(f"gap card priority {cards[0]['priority']}, expected {exp['gap_priority']}")
                want = sorted(q.question_template.question_code for q in questions
                              if self._comp(q) == exp["gap_competency"] and q.question_template.question_code
                              in failed_questions)
                if cards[0]["targeted_questions"] != want:
                    problems.append(f"targeted training {cards[0]['targeted_questions']} != failed questions {want}")
        if scenario == "ONE_ZERO_CRIT":
            zero = [q.question_template.question_code for q in questions if modes.get(q.id) == "none"]
            hit = [c for c in plan if zero and zero[0] in c["targeted_questions"]]
            if not hit:
                problems.append(f"no gap card targets the zero-scored question {zero}")
            elif hit[0]["priority"] not in ("High", "عالية"):
                problems.append(f"OUT-07 card priority {hit[0]['priority']}, expected High")
        if scenario == "MISSING" and plan:
            problems.append(f"Insufficient Evidence result shows gap cards {[c['competency'] for c in plan]}")
        for c in plan:
            if c["competency"] in prof["not_applicable"]:
                problems.append(f"gap card for N/A competency {c['competency']}")
        for row in obs.get("competency_breakdown") or []:
            if row.get("competency_code") in prof["not_applicable"]:
                problems.append(f"N/A competency {row.get('competency_code')} listed in the breakdown")
        if scenario == "NON_ANSWER" and obs.get("summary_status") == "REQUIRES_HUMAN_REVIEW":
            problems.append("non-answers were held for review (A6)")
        return problems

    # -- the review -----------------------------------------------------------------

    def test_full_system_chain(self):
        roles = ROLES_FILTER or sorted(PROFILES)
        results = []
        with override_settings(MEDIA_ROOT=self.media):
            for role_code in roles:
                for lang in LANGS:
                    for scenario, tier, plan in self.scenarios(role_code):
                        if SCENARIOS_FILTER and scenario not in SCENARIOS_FILTER:
                            continue
                        row = {"role": role_code, "lang": lang, "scenario": scenario}
                        started = time.monotonic()
                        try:
                            session, questions, modes, evaluation, summary = self._run(role_code, lang, tier, plan)
                            obs = self._observe(session, questions, modes, evaluation, summary)
                            exp = self.expected(scenario, role_code, questions, modes)
                            row.update(observed=obs, expected=exp,
                                       problems=self.compare(scenario, role_code, questions, modes, obs, exp))
                        except Exception as exc:  # recorded, the review continues
                            row.update(problems=[f"ERROR {type(exc).__name__}: {exc}"],
                                       trace=traceback.format_exc()[-2000:])
                        results.append(row)
                        status = "OK" if not row["problems"] else "; ".join(row["problems"])[:300]
                        row["seconds"] = round(time.monotonic() - started, 1)
                        print(f"{role_code:28} {lang} {scenario:15} {row['seconds']:6}s {status}", flush=True)
        shutil.rmtree(self.media, ignore_errors=True)
        OUT.parent.mkdir(parents=True, exist_ok=True)
        existing = []
        if ROLES_FILTER and OUT.exists():
            existing = [r for r in json.loads(OUT.read_text(encoding="utf-8"))["results"]
                        if r["role"] not in roles or r["lang"] not in LANGS]
        all_rows = existing + results
        problems = Counter(p.split(" (")[0][:90] for r in all_rows for p in r["problems"])
        OUT.write_text(json.dumps({"generated": timezone.now().isoformat(), "runs": len(all_rows),
                                   "failed_runs": sum(1 for r in all_rows if r["problems"]),
                                   "problem_kinds": problems.most_common(), "results": all_rows},
                                  ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        print(f"\nRuns {len(results)}  with problems {sum(1 for r in results if r['problems'])}")
        for kind, n in problems.most_common(25):
            print(f"  {n:4}  {kind}")
