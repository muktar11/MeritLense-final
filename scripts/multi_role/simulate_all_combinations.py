"""M4 simulation for Multi-Role Suitability (Option D, approved 8 Dec 2026).

Runs every combination of 2, 3 and 4 of the 21 GOV2.0-RC1 roles (7,525)
through the production selector (api.interviews.question_allocation) and the
cross-role overlap register, exactly as api.multi_role.services chains them:
each later role avoids the questions that genuinely overlap any question
already drawn for an earlier role.

Each combination runs in English and Arabic, in the selected order and in
reverse order (30,100 assessments). For every role draw it checks:
  - 7 questions;
  - the role's Screening allocation, per competency;
  - every Critical competency in the allocation is asked;
  - no question repeated within the assessment;
and counts genuine overlaps the candidate would still see, with and without
the register (same seed), so the effect of the register is measured.

Usage:
    python scripts/multi_role/simulate_all_combinations.py [--seed 2026]
Writes docs/multi_role/M4_SIMULATION_RESULTS.json and prints a summary.
"""
import argparse
import itertools
import json
import os
import random
import sys
import zlib
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "meritlense.settings.base")

import django  # noqa: E402

django.setup()

from api.interviews.question_allocation import (  # noqa: E402
    SCREENING, QuestionCandidate, critical_competencies, select_questions,
)
from api.multi_role.services import overlap_register, overlapping_codes  # noqa: E402

BANK = ROOT / "api" / "interviews" / "fixtures" / "question_bank"
OUT = ROOT / "docs" / "multi_role" / "M4_SIMULATION_RESULTS.json"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=2026)
    args = parser.parse_args()

    v2 = json.loads((BANK / "governance_v2_0.json").read_text(encoding="utf-8"))
    name_of = {code: name for name, code in v2["role_code_map"].items()}
    roles = sorted(v2["role_code_map"].values())
    profiles = {code: next(p for p in v2["role_profiles"] if p["role"] == name_of[code]) for code in roles}
    pools = {
        (code, lang): [QuestionCandidate.from_fixture(q, lang) for q in v2["questions"] if q["role"] == name_of[code]]
        for code in roles for lang in ("EN", "AR")
    }
    neighbours = overlap_register()["neighbours"]

    def draw(chain, lang, rng_seed, use_register):
        rng = random.Random(rng_seed)
        asked, per_role, kept = [], [], 0
        for code in chain:
            profile = profiles[code]
            avoid = overlapping_codes(asked) if use_register else set()
            result = select_questions(
                pool=pools[(code, lang)], allocation=profile["allocation"][SCREENING],
                critical=critical_competencies(profile), tier=SCREENING, role_code=code,
                language=lang, rng=rng, avoid_codes=avoid,
            )
            codes = [q.code for q in result.questions]
            # Genuine overlaps the candidate would see with earlier roles.
            kept += sum(1 for c in codes if neighbours.get(c, frozenset()) & set(asked))
            per_role.append((code, result))
            asked.extend(codes)
        return per_role, asked, kept

    totals = Counter()
    by_size = {n: Counter() for n in (2, 3, 4)}
    failures, worst = [], []
    for size in (2, 3, 4):
        for combo in itertools.combinations(roles, size):
            for lang in ("EN", "AR"):
                for order_name, chain in (("selected", combo), ("reversed", tuple(reversed(combo)))):
                    seed = zlib.crc32(f"{args.seed}|{'+'.join(combo)}|{lang}|{order_name}".encode())
                    per_role, asked, kept = draw(chain, lang, seed, True)
                    _, _, baseline = draw(chain, lang, seed, False)
                    stats = by_size[size]
                    stats["assessments"] += 1
                    stats["role_draws"] += len(per_role)
                    stats["overlaps_without_register"] += baseline
                    stats["overlaps_with_register"] += kept
                    if kept:
                        worst.append({"roles": list(chain), "language": lang, "kept": kept})
                    problems = []
                    if len(asked) != len(set(asked)):
                        problems.append("question repeated within assessment")
                    for code, result in per_role:
                        allocation = profiles[code]["allocation"][SCREENING]
                        got = Counter(q.competency_code for q in result.questions)
                        if len(result.questions) != 7:
                            problems.append(f"{code}: {len(result.questions)} questions")
                        if got != Counter(allocation):
                            problems.append(f"{code}: allocation {dict(got)} != {allocation}")
                        missing = set(critical_competencies(profiles[code])) & set(allocation) - set(got)
                        if missing:
                            problems.append(f"{code}: Critical not asked {sorted(missing)}")
                    if problems:
                        stats["failed"] += 1
                        failures.append({"roles": list(chain), "language": lang, "problems": problems})

    for stats in by_size.values():
        totals.update(stats)
    report = {
        "run_date": date.today().isoformat(),
        "bank": "GOV2.0-RC1",
        "overlap_register": overlap_register()["version"],
        "seed": args.seed,
        "combinations": {n: sum(1 for _ in itertools.combinations(roles, n)) for n in (2, 3, 4)},
        "by_role_count": {str(n): dict(stats) for n, stats in by_size.items()},
        "totals": dict(totals),
        "failures": failures[:200],
        "assessments_with_kept_overlap": sorted(worst, key=lambda w: -w["kept"])[:50],
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("combinations", "by_role_count", "totals")}, indent=2))
    print(f"failures: {len(failures)}; assessments with a kept overlap: {len(worst)}")
    print(f"written {OUT.relative_to(ROOT)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
