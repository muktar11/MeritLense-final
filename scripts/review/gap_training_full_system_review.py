"""Full-system review of gap-to-training alignment (management review, 12 Dec 2026).

For every question of every active bank (GOV2.0: 21 roles, COOK1.0: Cooking),
in English and Arabic, this runs the report's own targeted-training builder
(api.reports.training_recommendations.build_targeted_training) on simulated
answers that fall short, and checks that the recommendation is specific to
that exact question:

  1. the training names the question's own task (not a generic module);
  2. it lists that question's approved procedure points (Must Include), all of
     them, in the report language;
  3. a zero-scored answer marks every point "not demonstrated";
  4. a partial answer marks exactly the missed point (English always; Arabic
     only when the EN and AR point lists line up one to one - otherwise no
     point is marked, never a guessed one);
  5. a zero-scored answer in a Critical competency is High priority;
  6. the bank content needed for 1-4 exists (EN and AR task text and points).

Writes docs/review/gap_training_review_2026-12-12.xlsx (one row per question
per language, plus a per-role/competency summary and an issues sheet) and
prints a summary.

Run:  python scripts/review/gap_training_full_system_review.py
"""
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "meritlense.settings")

import django  # noqa: E402

django.setup()

from api.interviews.management.commands.import_governance_question_bank import _split_points  # noqa: E402
from api.reports import training_recommendations as training  # noqa: E402

BANKS = [
    ROOT / "api/interviews/fixtures/question_bank/governance_v2_0.json",
    ROOT / "api/interviews/fixtures/question_bank/cooking_v1_0.json",
]
DIMENSION = {
    "safety_awareness": training.SAFETY,
    "hygiene_standards": training.HYGIENE,
    "communication_ability": training.COMMUNICATION,
    "task_execution": training.PRACTICAL_TASKS,
    "behavior_integrity": training.BEHAVIORAL,
}
OUT = ROOT / "docs/review/gap_training_review_2026-12-12.xlsx"


def criticality(bank, question):
    profiles = bank.get("role_profiles") or {}
    profile = profiles.get(question["role_code"]) if isinstance(profiles, dict) else None
    level = ((profile or {}).get("criticality") or {}).get(question["competency_code"])
    return level or question.get("criticality") or ""


def check(question, bank):
    rows, issues = [], []
    code = question["question_code"]
    en_points = _split_points(question.get("must_include_en"))
    ar_points = _split_points(question.get("must_include_ar"))
    critical = criticality(bank, question) == "Critical"
    expected_priority = "High" if critical else "Medium"
    if not question.get("question_en") or not question.get("question_ar"):
        issues.append((code, "Missing question text (EN or AR)"))
    if not en_points:
        issues.append((code, "No English procedure points"))
    if not ar_points:
        issues.append((code, "No Arabic procedure points"))
    if len(en_points) == 1:
        issues.append((code, "Only one procedure point (training lists a single step)"))

    for lang, task, points in (("en", question.get("question_en", ""), en_points),
                               ("ar", question.get("question_ar", ""), ar_points)):
        zero = training.build_targeted_training(
            question_order=1, question_code=code, task_text=task, approved_points=points,
            approved_points_en=en_points, missing_points_en=[p.lower() for p in en_points],
            scored_zero=True, priority=expected_priority, language=lang,
        )
        partial = training.build_targeted_training(
            question_order=1, question_code=code, task_text=task, approved_points=points,
            approved_points_en=en_points, missing_points_en=[en_points[0].lower()] if en_points else [],
            scored_zero=False, priority="Medium", language=lang,
        )
        quoted = task.strip()[:-1] if task.strip().endswith(".") else task.strip()
        names_task = bool(quoted) and quoted in zero["summary"]
        shown = [c["point"] for c in zero["covers"]]
        all_points = bool(points) and len(shown) == len(points) and all(p in zero["summary"] for p in shown)
        zero_all_marked = all(c["demonstrated"] is False for c in zero["covers"]) and bool(zero["covers"])
        if lang == "en" or len(en_points) == len(ar_points):
            partial_ok = [c["demonstrated"] for c in partial["covers"]] == [False] + [True] * (len(points) - 1)
            partial_mode = "exact point marked"
        else:
            partial_ok = all(c["demonstrated"] is None for c in partial["covers"])
            partial_mode = "EN/AR counts differ: no point marked"
        priority_ok = zero["priority"] == expected_priority
        generic = training.training_area(DIMENSION.get(question["competency_code"]), question["role_code"], lang)
        passed = all([names_task, all_points, zero_all_marked, partial_ok, priority_ok])
        if not passed:
            issues.append((code, f"[{lang}] check failed: task={names_task} points={all_points} "
                                 f"zero={zero_all_marked} partial={partial_ok} priority={priority_ok}"))
        rows.append({
            "role_code": question["role_code"],
            "role": question.get("role", ""),
            "competency": question.get("competency_en", question["competency_code"]),
            "criticality": "Critical" if critical else "Non-Critical",
            "question_code": code,
            "language": lang.upper(),
            "task": task,
            "procedure_points": len(points),
            "en_ar_points_match": len(en_points) == len(ar_points),
            "targeted_training": zero["summary"],
            "zero_score_priority": zero["priority"],
            "partial_answer_marking": partial_mode,
            "broader_module": generic,
            "result": "PASS" if passed else "FAIL",
        })
    return rows, issues


def main():
    all_rows, all_issues = [], []
    for path in BANKS:
        bank = json.loads(path.read_text(encoding="utf-8"))
        for question in bank["questions"]:
            rows, issues = check(question, bank)
            all_rows.extend(rows)
            all_issues.extend(issues)

    by_group = defaultdict(Counter)
    for row in all_rows:
        by_group[(row["role_code"], row["competency"], row["criticality"])][row["result"]] += 1
    questions = len({(r["role_code"], r["question_code"]) for r in all_rows})
    roles = len({r["role_code"] for r in all_rows})
    failures = [r for r in all_rows if r["result"] == "FAIL"]
    mismatch = len({r["question_code"] for r in all_rows if not r["en_ar_points_match"]})
    print(f"Roles: {roles}  Role/competency groups: {len(by_group)}  Questions: {questions}  "
          f"Checks (question x language): {len(all_rows)}")
    print(f"PASS: {len(all_rows) - len(failures)}  FAIL: {len(failures)}")
    print(f"Questions whose EN and AR point lists differ in length (Arabic marks no single point): {mismatch}")
    kinds = Counter(text.split(" (")[0] if not text.startswith("[") else "check failed" for _, text in all_issues)
    for kind, count in kinds.most_common():
        print(f"  issue: {kind}: {count}")

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError:
        print("openpyxl not installed; workbook not written")
        return
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws.append(["Role", "Competency", "Criticality", "Checks", "Pass", "Fail"])
    for (role, competency, crit), counts in sorted(by_group.items()):
        ws.append([role, competency, crit, sum(counts.values()), counts["PASS"], counts["FAIL"]])
    detail = wb.create_sheet("Questions")
    headers = list(all_rows[0].keys())
    detail.append(headers)
    for row in all_rows:
        detail.append([row[h] for h in headers])
    issues = wb.create_sheet("Issues")
    issues.append(["Question", "Issue"])
    for code, text in all_issues:
        issues.append([code, text])
    for sheet in wb.worksheets:
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        sheet.freeze_panes = "A2"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUT)
    print(f"Workbook: {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
