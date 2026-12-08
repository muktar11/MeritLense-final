"""Build the cross-role overlap register for the Multi-Role Suitability
Assessment (approved 8 Dec 2026, Option D).

A Multi-Role assessment runs one standard Screening draw (7 questions) per
selected role. When two selected roles each have a question that puts the
same situation to the candidate, the candidate should not be asked it twice.
This register lists those pairs. The selector uses it only to *prefer*
another approved question of the same role and competency; it never reduces
a role's allocation or evidence (see api/interviews/question_allocation.py).

Rule applied to every candidate pair (management: "genuine overlap only"):
    Genuine overlap = both questions put essentially the same situation to
    the candidate and expect essentially the same core actions, so one
    answer would fully serve both. Same topic with a different task,
    setting or expected actions is NOT an overlap.

Method (reproducible):
1. Candidates: TF-IDF cosine similarity of question text (weighted x2) plus
   Must Include text, English, between questions of DIFFERENT roles.
   - every Screening-eligible GOV2.0-RC1 question (21 roles x 40), and
   - every Cooking v1.0 question (100; its Screening set is not final yet).
   Pairs with similarity >= 0.30 were reviewed; for pairs involving Cooking
   the review went down to 0.20 (Housekeeper + Cooking is an expected
   combination and short Cooking prompts score low).
2. Every candidate was reviewed by hand against the rule (8 Dec 2026).
   - >= 0.30: accepted unless listed in REJECTED below (112 rejected).
   - 0.20-0.30 (Cooking only): rejected unless listed in ACCEPTED_LOW.

Usage:
    python scripts/multi_role/build_overlap_register.py \
        --cooking-workbook "<path>/MeritLense_Cooking_Skill_Question_Bank_Technical_Handoff_v1.0.xlsx"
Writes api/interviews/fixtures/question_bank/cross_role_overlap_v1.json.
"""
import argparse
import collections
import json
import math
import re
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GOV = ROOT / "api/interviews/fixtures/question_bank/governance_v2_0.json"
OUT = ROOT / "api/interviews/fixtures/question_bank/cross_role_overlap_v1.json"
COOKING_ROLE = "domestic_worker_cooking"
THRESHOLD = 0.30
COOKING_THRESHOLD = 0.20

# Cooking pairs between COOKING_THRESHOLD and THRESHOLD that ARE genuine.
ACCEPTED_LOW = {
    ("FDA-SAF-004", "COK-SAF-001"),  # gas smell
    ("SG-SAF-006", "COK-SAF-001"),
    ("ST-SAF-005", "COK-SAF-001"),
    ("HH-SAF-017", "COK-HYG-022"),  # wet / spilled floor: clean, warn, keep walkway safe
    ("RS-SAF-006", "COK-HYG-022"),
    ("HH-SAF-007", "COK-HYG-022"),
    ("CC-CES-006", "COK-HYG-022"),
    ("HH-SAF-007", "COK-BEH-009"),
    ("RS-HYG-008", "COK-HYG-008"),  # dirty cloths
    ("GL-SAF-001", "COK-SAF-006"),  # damaged cable / plug: do not use, isolate, report
    ("CC-SAF-007", "COK-SAF-006"),
    ("FW-SAF-009", "COK-SAF-006"),
    ("WS-SAF-008", "COK-SAF-006"),
    ("LS-SAF-014", "COK-SAF-011"),  # water near live electrical equipment
    ("GL-COM-001", "COK-COM-004"),  # instruction / label not understood: ask, do not guess
    ("BPS-COM-009", "COK-COM-004"),
    ("IC-COM-004", "COK-COM-004"),
    ("FW-COM-001", "COK-COM-001"),  # unclear instruction
    ("IC-COM-004", "COK-COM-001"),
    ("GL-COM-001", "COK-COM-001"),
    ("FW-COM-005", "COK-COM-010"),  # conflicting instructions
    ("HCA-COM-007", "COK-COM-010"),
    ("RS-SHK-001", "COK-COM-008"),  # someone reports a food allergy
}

# Genuine pairs below the candidate thresholds, added by hand.
MANUAL = {
    ("RS-COM-004", "COK-COM-012"),  # asked about ingredients/allergens and unsure: check, do not guess
}

STOP = set(
    "a an the and or of to in on for with is are be you your what how do does would should if when while "
    "at as by it this that from into any not no can will must after before during their they them its use using".split()
)


def _key(a, b):
    return tuple(sorted((a, b)))


def tokens(text):
    words = [w for w in re.findall(r"[a-z]+", (text or "").lower()) if w not in STOP and len(w) > 2]
    return [w[:-1] if w.endswith("s") and len(w) > 4 else w for w in words]


def load_items(cooking_workbook):
    gov = json.loads(GOV.read_text(encoding="utf-8"))["questions"]
    items = [
        {"code": q["question_code"], "role": q["role_code"], "competency": q["competency_code"],
         "q": q["question_en"], "mi": q["must_include_en"]}
        for q in gov if q["screening_eligible"]
    ]
    if cooking_workbook:
        import openpyxl

        sheet = openpyxl.load_workbook(cooking_workbook, data_only=True)["Questions"]
        rows = list(sheet.iter_rows(values_only=True))
        header = rows[2]
        for row in rows[3:]:
            if row[0] is None:
                continue
            d = dict(zip(header, row))
            items.append({"code": d["Question code"], "role": COOKING_ROLE, "competency": d["Competency code"],
                          "q": d["Question (English)"], "mi": d["Must Include (English)"]})
    return items


def candidates(items):
    docs = [tokens(i["q"]) * 2 + tokens(i["mi"]) for i in items]
    df = collections.Counter(t for d in docs for t in set(d))
    n = len(docs)
    vecs = []
    for d in docs:
        tf = collections.Counter(d)
        v = {t: (1 + math.log(c)) * math.log(n / df[t]) for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1
        vecs.append({t: x / norm for t, x in v.items()})
    out = []
    for i in range(n):
        for j in range(i + 1, n):
            a, b = items[i], items[j]
            if a["role"] == b["role"]:
                continue
            va, vb = vecs[i], vecs[j]
            if len(va) > len(vb):
                va, vb = vb, va
            score = sum(x * vb.get(t, 0) for t, x in va.items())
            cooking = COOKING_ROLE in (a["role"], b["role"])
            if score >= (COOKING_THRESHOLD if cooking else THRESHOLD):
                out.append((round(score, 3), a, b))
    out.sort(key=lambda p: -p[0])
    return out


def build(cooking_workbook):
    items = load_items(cooking_workbook)
    by_code = {i["code"]: i for i in items}
    accepted, rejected = [], []
    for score, a, b in candidates(items):
        key = _key(a["code"], b["code"])
        if score >= THRESHOLD:
            genuine = key not in REJECTED
        else:
            genuine = key in {_key(*p) for p in ACCEPTED_LOW}
        entry = {"a": key[0], "b": key[1], "similarity": score,
                 "roles": [by_code[key[0]]["role"], by_code[key[1]]["role"]]}
        (accepted if genuine else rejected).append(entry)
    for a, b in sorted(MANUAL):
        key = _key(a, b)
        if a in by_code and b in by_code and not any((e["a"], e["b"]) == key for e in accepted):
            accepted.append({"a": key[0], "b": key[1], "similarity": None, "manual": True,
                             "roles": [by_code[key[0]]["role"], by_code[key[1]]["role"]]})
    return {
        "register_version": "MR-OVERLAP-1.0",
        "applies_to": "Multi-Role Suitability Assessment only (Screening draws of different roles in one assessment)",
        "bank_versions": ["GOV2.0-RC1", "COOK1.0 (draft)"],
        "generated": date.today().isoformat(),
        "rule": ("Genuine overlap = both questions put essentially the same situation to the candidate and expect "
                 "essentially the same core actions, so one answer would fully serve both. Same topic with a "
                 "different task, setting or expected actions is not an overlap."),
        "effect": ("Soft exclusion: when a later role's draw would include a question paired with one already drawn "
                   "for an earlier role, the selector prefers another approved question of the same role and "
                   "competency. Allocation and Critical coverage never change; if no alternative exists the "
                   "question is kept and the case is logged."),
        "method": ("TF-IDF cosine on question (x2) + Must Include text between different roles; reviewed by hand: "
                   f">= {THRESHOLD} for all pairs, >= {COOKING_THRESHOLD} for pairs involving Cooking."),
        "counts": {"accepted": len(accepted), "reviewed_not_overlap": len(rejected)},
        "pairs": accepted,
        "reviewed_not_overlap": rejected,
    }


# Pairs at or above THRESHOLD that the review found NOT to be the same situation
# with the same expected actions (112, reviewed 8 Dec 2026).
REJECTED_LIST = """
BPS-COM-001|NA-SAF-007
BPS-COM-006|NA-SAF-011
BPS-COM-008|EMS-COM-011
BPS-COM-009|GL-BI-002
BPS-COM-011|ECG-COM-005
BPS-COM-011|EMS-SAF-009
BPS-COM-011|NA-COM-010
BPS-HYG-006|LS-TSK-013
BPS-HYG-009|HCA-HYG-008
BPS-HYG-010|HK-HYG-003
BPS-HYG-012|COK-HYG-021
BPS-SAF-013|SG-ER-001
BPS-TSK-001|ECG-TSK-003
BPS-TSK-001|ECG-TSK-005
BPS-TSK-002|EMS-TSK-013
BPS-TSK-010|NA-TSK-007
BPS-TSK-012|EMS-TSK-002
BPS-TSK-012|NA-TSK-001
CC-HYG-002|HH-HYG-009
CC-HYG-003|HH-HYG-007
CC-HYG-003|HH-HYG-009
CC-HYG-003|HH-HYG-011
CC-HYG-003|HH-HYG-012
CC-HYG-003|HH-HYG-014
CC-HYG-004|HH-HYG-007
CC-HYG-004|HH-HYG-009
CC-HYG-005|HH-HYG-007
CC-HYG-005|HH-HYG-009
CC-HYG-005|HH-HYG-010
CC-HYG-006|HH-HYG-011
CC-HYG-006|HH-HYG-012
CC-HYG-006|HH-HYG-014
CC-HYG-007|HH-HYG-008
CC-HYG-007|HH-HYG-009
CC-HYG-007|HH-HYG-011
CC-HYG-007|HH-HYG-012
CC-HYG-007|HH-HYG-014
CC-HYG-007|IC-HYG-011
CC-HYG-008|HH-HYG-007
CC-HYG-008|HH-HYG-008
CC-HYG-008|HH-HYG-009
CC-HYG-008|HH-HYG-010
CC-HYG-009|HH-HYG-009
CC-HYG-010|HH-HYG-007
CC-HYG-010|HH-HYG-009
CC-HYG-010|HH-HYG-011
CC-HYG-010|HH-HYG-014
CC-HYG-011|HH-HYG-009
CC-HYG-011|HH-HYG-010
CC-HYG-011|HH-HYG-014
CC-SAF-015|GL-SAF-003
CC-TSK-002|HH-HYG-010
CC-TSK-002|HH-SHK-002
CC-TSK-002|HK-TSK-002
CCG-HYG-007|ECG-HYG-002
CCG-SAF-012|ECG-SAF-008
CCG-SAF-012|SNC-SAF-009
CCG-SAF-014|HCA-SAF-012
CCG-TSK-003|IC-TSK-003
CCG-TSK-009|ECG-TSK-005
COK-BEH-005|DRV-IR-004
COK-BEH-009|HK-SAF-012
COK-HYG-008|HK-HYG-002
COK-HYG-022|HK-SAF-012
COK-TSK-020|RS-COM-010
DRV-SAF-001|ES-SAF-006
DRV-SAF-004|ECG-SAF-009
ECG-COM-007|HCA-SAF-002
ECG-HYG-004|HK-TSK-008
ECG-HYG-004|LS-TSK-013
ECG-TSK-003|HCA-TSK-001
ECG-TSK-008|NA-TSK-001
ECG-TSK-008|SNC-TSK-006
ECG-TSK-011|SNC-TSK-007
ECG-TSK-012|WS-IR-006
EMS-HYG-006|HCA-HYG-001
EMS-HYG-006|NA-TSK-010
EMS-SAF-001|NA-SAF-001
EMS-SAF-001|SNC-SAF-009
EMS-SAF-002|HCA-SAF-002
EMS-SAF-009|HCA-COM-010
EMS-TSK-011|NA-COM-010
EMS-TSK-013|NA-TSK-001
ES-ER-001|SG-ER-001
ES-ER-005|FDA-SAF-002
ES-SAF-006|GL-SAF-006
FDA-COM-002|GL-COM-001
FW-SAF-001|HH-SAF-009
FW-TSK-001|WS-RLS-001
FW-TSK-010|GL-TSK-009
GL-COM-001|HK-PRO-002
GL-COM-001|SG-COM-005
HCA-COM-010|NA-COM-010
HCA-COM-011|HK-BEH-009
HCA-HYG-007|NA-HYG-008
HCA-HYG-008|HH-HYG-014
HCA-HYG-008|HH-SHK-002
HCA-HYG-008|HK-HYG-005
HCA-HYG-008|NA-HYG-009
HCA-HYG-009|NA-HYG-010
HCA-HYG-010|IC-HYG-006
HCA-HYG-012|SNC-HYG-002
HH-SAF-010|WS-TSK-015
HH-SAF-013|IC-CES-004
HH-TSK-002|HK-HYG-007
HH-TSK-002|HK-HYG-010
HH-TSK-002|HK-TSK-002
HH-TSK-008|HK-TSK-011
HH-TSK-012|HK-SAF-008
HK-TSK-007|NA-HYG-010
RS-SAF-007|WS-SAF-006
ST-TSK-017|WS-IR-006
"""

REJECTED = {_key(*pair.split("|")) for pair in REJECTED_LIST.split() if "|" in pair}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--cooking-workbook", default="", help="Cooking v1.0 workbook (.xlsx); optional")
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args()
    register = build(args.cooking_workbook)
    Path(args.out).write_text(json.dumps(register, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{register['counts']['accepted']} overlap pairs, {register['counts']['reviewed_not_overlap']} reviewed "
          f"and not overlapping -> {args.out}")


if __name__ == "__main__":
    main()
