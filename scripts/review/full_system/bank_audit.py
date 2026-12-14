"""Full-system assessment review, phase 1: static audit of every active bank.

Manager request, 14 Dec 2026. Checks every role, competency and question of
GOV2.0 (21 roles) and COOK1.0 (Cooking) against the approved methodology
(Rulebook v1.0 register: docs/ASSESSMENT_RULES.md):

  P  role profiles: criticality for every competency, 21/7 allocation,
     Critical competencies covered in both tiers (AI-01, OUT-02);
  S  selection: the real selector (question_allocation.select_questions) run
     repeatedly for every role x tier x language, never failing and always
     covering every Critical competency; pool depth per competency;
  Q  question content in EN and AR: question text, Must Include points,
     negative indicators, score note, keywords; criticality agrees with the
     role profile; duplicates;
  R  scoring rule: every selectable question has an executable rule (legacy
     band spec or approved template mapping) whose point indexes exist
     (GOV-06, SCR-01/02/05/08);
  T  training: every role x competency has a role-specific training module
     in EN and AR (DOC-06/07).

Writes docs/review/full_system_2026-12/bank_audit.json (all findings) and
prints a summary. Run:  python scripts/review/full_system/bank_audit.py
"""
import json
import os
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "meritlense.settings")

import django  # noqa: E402

django.setup()

from api.interviews.management.commands.import_governance_question_bank import _split_points  # noqa: E402
from api.interviews.question_allocation import (  # noqa: E402
    FULL, SCREENING, AllocationGap, QuestionCandidate, critical_competencies, select_questions,
)
from api.evaluations.rubric_specs import rule_complete  # noqa: E402
from api.reports import training_recommendations as training  # noqa: E402

FIX = ROOT / "api/interviews/fixtures/question_bank"
BANKS = [
    ("GOV2.0", FIX / "governance_v2_0.json", FIX / "rubric_specs_gov2_0.json", FIX / "rubric_core_points_gov2_0.json"),
    ("COOK1.0", FIX / "cooking_v1_0.json", FIX / "rubric_specs_cook1_0.json", FIX / "rubric_core_points_cook1_0.json"),
]
COMPETENCIES = ["safety_awareness", "task_execution", "hygiene_standards", "communication_ability", "behavior_integrity"]
DIMENSION = {
    "safety_awareness": training.SAFETY,
    "hygiene_standards": training.HYGIENE,
    "communication_ability": training.COMMUNICATION,
    "task_execution": training.PRACTICAL_TASKS,
    "behavior_integrity": training.BEHAVIORAL,
}
SELECTION_RUNS = 200
OUT = ROOT / "docs/review/full_system_2026-12/bank_audit.json"

findings = []  # dicts: id, severity, bank, role, competency, question, detail


def finding(check, severity, detail, *, bank="", role="", competency="", question=""):
    findings.append({"check": check, "severity": severity, "bank": bank, "role": role,
                     "competency": competency, "question": question, "detail": detail})


def audit_bank(name, bank_path, spec_path, core_path, summary):
    bank = json.loads(bank_path.read_text(encoding="utf-8"))
    specs = json.loads(spec_path.read_text(encoding="utf-8")).get("questions", {})
    core = json.loads(core_path.read_text(encoding="utf-8")).get("questions", {})
    profiles = {bank["role_code_map"].get(p["role"], p["role"]): p for p in bank["role_profiles"]}
    spec_version = json.loads(spec_path.read_text(encoding="utf-8"))["bank_version"]
    # "N/A" = the competency does not apply to the role (no questions, not
    # assessed); it is excluded from the role's competency set.
    for p in profiles.values():
        p["applicable"] = {c: v for c, v in (p.get("criticality") or {}).items() if v != "N/A"}
        p["not_applicable"] = sorted(c for c, v in (p.get("criticality") or {}).items() if v == "N/A")
    questions = bank["questions"]
    by_role = defaultdict(list)
    for q in questions:
        by_role[q["role_code"]].append(q)

    # P - role profiles -----------------------------------------------------
    for role, profile in profiles.items():
        crit = profile["applicable"]
        if role not in by_role:
            finding("P0", "High", "Role profile has no questions", bank=name, role=role)
        bad = {c: v for c, v in (profile.get("criticality") or {}).items() if v not in ("Critical", "Non-Critical", "N/A")}
        if bad:
            finding("P1", "High", f"Unknown criticality values {bad}", bank=name, role=role)
        role_comps = {q["competency_code"] for q in by_role.get(role, [])}
        if set(crit) != role_comps:
            finding("P1", "High", f"Criticality covers {sorted(crit)}, questions cover {sorted(role_comps)}",
                    bank=name, role=role)
        if not critical_competencies(profile):
            finding("P2", "High", "No Critical competency in the role profile", bank=name, role=role)
        for tier, target in ((FULL, profile.get("full_count")), (SCREENING, profile.get("screening_count"))):
            alloc = (profile.get("allocation") or {}).get(tier) or {}
            if sum(alloc.values()) != target:
                finding("P3", "High", f"{tier} allocation sums to {sum(alloc.values())}, profile count {target}",
                        bank=name, role=role)
            for comp in critical_competencies(profile):
                if alloc.get(comp, 0) < 1:
                    finding("P4", "High", f"{tier}: Critical competency gets no question", bank=name, role=role,
                            competency=comp)
            for comp in alloc:
                if comp not in crit:
                    finding("P5", "High", f"{tier} allocation names a competency outside the profile",
                            bank=name, role=role, competency=comp)
        if profile.get("competency_thresholds"):
            finding("P6", "Info", f"Threshold exceptions: {profile['competency_thresholds']}", bank=name, role=role)

    # S - selection, run through the real selector --------------------------
    for role, profile in profiles.items():
        crit = critical_competencies(profile)
        for lang in ("en", "ar"):
            pool = [QuestionCandidate.from_fixture(q, lang) for q in by_role.get(role, [])]
            # Questions without an executable rule are never selectable (GOV-06).
            pool = [c for c in pool if c.code not in summary["not_selectable"]]
            for tier in (FULL, SCREENING):
                alloc = profile["allocation"][tier]
                failures = Counter()
                seen = Counter()
                for seed in range(SELECTION_RUNS):
                    try:
                        result = select_questions(
                            pool=pool, allocation=alloc, critical=crit, tier=tier, role_code=role,
                            language=lang, exclusion_groups=profile.get("exclusion_groups") or (),
                            rng=random.Random(seed),
                        )
                    except AllocationGap as exc:
                        failures[str(exc)] += 1
                        continue
                    got = Counter(q.competency_code for q in result.questions)
                    if dict(got) != {c: n for c, n in alloc.items() if n}:
                        failures[f"composition {dict(got)} != allocation"] += 1
                    if len(result.questions) != sum(alloc.values()):
                        failures["wrong question count"] += 1
                    if len({q.code for q in result.questions}) != len(result.questions):
                        failures["duplicate question in one session"] += 1
                    seen.update(q.code for q in result.questions)
                for msg, n in failures.items():
                    finding("S1", "High", f"{tier}/{lang}: {n}/{SELECTION_RUNS} selections failed: {msg}",
                            bank=name, role=role)
                summary["selection_runs"] += SELECTION_RUNS
                # Depth: how many distinct questions a competency can rotate through.
                for comp, need in alloc.items():
                    if not need:
                        continue
                    eligible = [c for c in pool if c.competency_code == comp and (tier == FULL or c.screening_eligible)]
                    summary["depth"].append({"bank": name, "role": role, "tier": tier, "lang": lang,
                                             "competency": comp, "need": need, "pool": len(eligible),
                                             "used_in_runs": len({c.code for c in eligible if seen[c.code]})})
                    if len(eligible) < need:
                        finding("S2", "High", f"{tier}/{lang}: needs {need}, pool {len(eligible)}",
                                bank=name, role=role, competency=comp)
                    elif len(eligible) == need and tier == SCREENING:
                        finding("S3", "Low", f"{tier}/{lang}: pool equals the allocation ({need}); every "
                                              f"Screening asks the same questions, so a retake repeats them",
                                bank=name, role=role, competency=comp)

    # Q - question content ----------------------------------------------------
    texts = defaultdict(list)
    codes = Counter(q["question_code"] for q in questions)
    for code, n in codes.items():
        if n > 1:
            finding("Q0", "High", f"Question code used {n} times", bank=name, question=code)
    for q in questions:
        if not rule_complete(spec_version, q["question_code"]):
            summary["not_selectable"].add(q["question_code"])
    for q in questions:
        code, role, comp = q["question_code"], q["role_code"], q["competency_code"]
        profile = profiles.get(role) or {}
        expected = (profile.get("criticality") or {}).get(comp)
        if expected and q.get("criticality") != expected:
            finding("Q1", "High", f"Question criticality {q.get('criticality')} but role profile says {expected}",
                    bank=name, role=role, competency=comp, question=code)
        for field in ("question_en", "question_ar", "must_include_en", "must_include_ar", "score_note",
                      "ideal_keywords", "negative_indicators"):
            if not str(q.get(field) or "").strip():
                finding("Q2", "Medium" if field in ("ideal_keywords", "negative_indicators") else "High",
                        f"Empty {field}", bank=name, role=role, competency=comp, question=code)
        en = _split_points(q.get("must_include_en"))
        ar = _split_points(q.get("must_include_ar"))
        if en and ar and len(en) != len(ar):
            summary["en_ar_point_mismatch"].append(code)
        if q.get("en_points") is not None and en and q["en_points"] != len(en):
            finding("Q3", "Low", f"en_points says {q['en_points']}, Must Include has {len(en)}",
                    bank=name, role=role, question=code)
        texts[(role, q.get("question_en", "").strip().lower())].append(code)
        texts[(role, "ar:" + q.get("question_ar", "").strip())].append(code)
        if comp not in COMPETENCIES:
            finding("Q4", "High", f"Unknown competency code {comp}", bank=name, role=role, question=code)

        # R - executable scoring rule -------------------------------------
        if code in specs:
            summary["rule_kind"]["legacy band spec"] += 1
            spec = specs[code]
            for band in spec.get("bands", []):
                for group in band.get("groups", []):
                    for idx in group:
                        if not (1 <= idx <= max(len(en), 1)):
                            finding("R1", "High", f"Band references point {idx}, question has {len(en)}",
                                    bank=name, role=role, question=code)
        elif code in core:
            entry = core[code]
            mapping = entry.get("mapping") or {}
            summary["rule_kind"][mapping.get("template") or "no template"] += 1
            if not mapping.get("template"):
                finding("R2", "High", "Core entry without an approved template mapping (not selectable)",
                        bank=name, role=role, question=code)
                summary["not_selectable"].add(code)
            total = mapping.get("total_points")
            if total and total != len(en):
                finding("R3", "High", f"Rule counts {total} points, Must Include has {len(en)}",
                        bank=name, role=role, question=code)
            for key in ("central", "conditional"):
                for idx in mapping.get(key) or []:
                    if not (1 <= idx <= len(en)):
                        finding("R4", "High", f"{key} point {idx} out of range 1..{len(en)}",
                                bank=name, role=role, question=code)
            for idx in entry.get("core") or []:
                if not (1 <= idx <= len(en)):
                    finding("R4", "High", f"core point {idx} out of range 1..{len(en)}",
                            bank=name, role=role, question=code)
            if mapping.get("template") and not mapping.get("central"):
                finding("R5", "Medium", "Template rule has no central point", bank=name, role=role, question=code)
        else:
            finding("R0", "High", "No scoring rule at all (not selectable)", bank=name, role=role, question=code)
            summary["not_selectable"].add(code)
    for (role, text), group in texts.items():
        if len(group) > 1 and text not in ("", "ar:"):
            finding("Q5", "Medium", f"Same question text in {', '.join(group)}", bank=name, role=role)

    # T - training modules ----------------------------------------------------
    for role, profile in profiles.items():
        group = training.role_group(role)
        for comp in profile["applicable"]:
            dim = DIMENSION.get(comp)
            for lang in ("en", "ar"):
                area = training.training_area(dim, role, lang)
                default = training._pick(training.DEFAULT_TRAINING_AREAS.get(dim, ("", "")), lang)
                specific = role in training.ROLE_TRAINING_AREAS and dim in training.ROLE_TRAINING_AREAS[role]
                if not area:
                    finding("T1", "High", f"No training module ({lang})", bank=name, role=role, competency=comp)
                elif not specific and (group is None or area == default):
                    finding("T2", "Low", f"Only the generic module ({lang}): {area}", bank=name, role=role,
                            competency=comp)
                summary["training"].append({"role": role, "competency": comp, "lang": lang, "module": area,
                                            "role_specific": specific, "group": group})
    summary["roles"].update(profiles)
    summary["pairs"].update((role, c) for role, p in profiles.items() for c in p["applicable"])
    summary["not_applicable"].extend((role, c) for role, p in profiles.items() for c in p["not_applicable"])
    summary["questions"] += len(questions)
    summary["critical_pairs"].update(
        (role, c) for role, p in profiles.items() for c, v in (p.get("criticality") or {}).items() if v == "Critical")


def main():
    summary = {"roles": set(), "pairs": set(), "critical_pairs": set(), "questions": 0, "selection_runs": 0,
               "depth": [], "training": [], "rule_kind": Counter(), "en_ar_point_mismatch": [],
               "not_selectable": set(), "not_applicable": []}
    # Two passes: the first finds unselectable questions, the second runs selection without them.
    for args in BANKS:
        audit_bank(*args, summary)
    unselectable = set(summary["not_selectable"])
    findings.clear()
    summary.update({"roles": set(), "pairs": set(), "critical_pairs": set(), "questions": 0, "selection_runs": 0,
                    "depth": [], "training": [], "rule_kind": Counter(), "en_ar_point_mismatch": [],
                    "not_selectable": unselectable, "not_applicable": []})
    for args in BANKS:
        audit_bank(*args, summary)

    by = Counter((f["check"], f["severity"]) for f in findings)
    print(f"Roles {len(summary['roles'])} | role x competency {len(summary['pairs'])} "
          f"(Critical {len(summary['critical_pairs'])}) | questions {summary['questions']} | "
          f"selection runs {summary['selection_runs']}")
    print("Scoring rules:", dict(summary["rule_kind"]))
    print("Not selectable:", sorted(summary["not_selectable"]))
    print("Not applicable (role, competency):", summary["not_applicable"])
    print("EN/AR Must Include count differs:", len(summary["en_ar_point_mismatch"]))
    for (check, sev), n in sorted(by.items()):
        print(f"  {check} [{sev}]: {n}")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "summary": {"roles": sorted(summary["roles"]), "pairs": len(summary["pairs"]),
                    "critical_pairs": sorted(map(list, summary["critical_pairs"])),
                    "questions": summary["questions"], "selection_runs": summary["selection_runs"],
                    "rule_kind": summary["rule_kind"], "not_selectable": sorted(summary["not_selectable"]),
                    "en_ar_point_mismatch": summary["en_ar_point_mismatch"],
                    "not_applicable": summary["not_applicable"]},
        "depth": summary["depth"], "training": summary["training"], "findings": findings,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Written {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
