"""Cooking (Household) bank - C3 package build.

Turns the authoring handoff plus the decided C1 SME review workbook into the
three files the platform loads for a pooled bank:

- api/interviews/fixtures/question_bank/cooking_v1_0.json
      the question package (import_question_bank_draft loads it INACTIVE);
- api/interviews/fixtures/question_bank/rubric_specs_cook1_0.json
      the generic 5/3/0 scoring note for the bank;
- api/interviews/fixtures/question_bank/rubric_core_points_cook1_0.json
      each question's Core / central / conditional mapping onto the approved
      GOV2.0 rule templates (22 Oct 2026), reused unchanged.

Decisions come only from people: the SME decision column of the Questions
sheet (APPROVE / AMEND / REJECT), the group, allocation and point-fix
decisions, and the Sign-off sheet. An AMEND row needs its amended values in
the amendments JSON (code -> fields), written from the SME's comment and
re-checked by the SME; nothing is read out of free-text comments.

The build refuses an undecided workbook. --pre-review builds from the
proposals instead, for staging tests before the review: that package is
marked PRE-REVIEW, records no sign-off, and activate_question_bank_version
refuses it.

--management-authorisation DATE builds from the same proposals and records
a management authorisation as the sign-off, so the bank can be activated
without the SME and bilingual review (management instruction, 10 Dec 2026:
"Proceed with activation and make it available for use. No further approval
is required."). Language or content issues found in operation are logged and
corrected (docs/cooking/COOK1.0_OPERATION_LOG.md).

    python -I scripts/question_bank/cooking/build_cook_package.py \
        --handoff "<handoff .xlsx>" --review docs/cooking/MeritLense_Cooking_SME_Review_C2.xlsx \
        [--amendments docs/cooking/sme_amendments.json] [--pre-review | --management-authorisation 2026-12-10]
"""
import argparse
import copy
import json
import sys
from collections import Counter, OrderedDict
from pathlib import Path

from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_sme_review_workbook as c1  # noqa: E402  (shared proposals)

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "api" / "interviews" / "fixtures" / "question_bank"
GOV_CLASSIFICATION = FIXTURES / "rubric_core_points_gov2_0.json"
GOV_SPECS = FIXTURES / "rubric_specs_gov2_0.json"

VERSION = "COOK1.0"
RULE_SET_VERSION = "cooking-v1.0"
SECTOR = "Domestic & Personal Support"
GENERIC_NOTE = ("5 = core evidence complete and safe; 3 = safe/correct direction with one material element missing; "
                "0 = hard-negative, unsafe/unauthorized action, concealment, or falsification.")
# Same competency names as the 21 live roles, so reports read the same.
COMPETENCY_EN = {
    "safety_awareness": "Safety Awareness",
    "task_execution": "Practical Task Execution",
    "hygiene_standards": "Hygiene & Standards",
    "behavior_integrity": "Behavioral Indicators",
    "communication_ability": "Communication Ability",
}
CENTRAL_PROPOSALS = c1.CENTRAL_PROPOSALS
AMENDABLE = {"question_en", "question_ar", "must_include_en", "must_include_ar", "negative_indicators",
             "competency_code", "screening_eligible", "central", "conditional", "partial", "exception",
             "binary_justification"}
DECIDED = {"APPROVE", "AMEND", "REJECT"}


def _rows(ws, header_row=1):
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    header = rows[header_row - 1]
    return [dict(zip(header, r)) for r in rows[header_row:] if any(v not in (None, "") for v in r)]


def _decision(value):
    return str(value or "").strip().upper()


def read_review(path):
    wb = load_workbook(path, read_only=True, data_only=True)
    questions = {r["Code"]: r for r in _rows(wb["Questions"])}
    groups = {r["Group"]: _decision(r["SME decision"]) for r in _rows(wb["Exclusion groups"])}
    allocation = {r["Competency code"]: _decision(r["SME decision"]) for r in _rows(wb["Allocation"])
                  if r["Competency code"] != "TOTAL"}
    point_fixes = {r["Code"]: _decision(r["SME decision"]) for r in _rows(wb["EN-AR point fixes"])}
    sme_decisions = {r["ID"]: str(r["SME decision / comment"] or "").strip() for r in _rows(wb["Decisions for SME"])}
    sign = {r["Item"]: str(r["Entry"] or "").strip() for r in _rows(wb["Sign-off"])}
    # C2 onwards: the bilingual reviewer's decisions on the Arabic labels.
    labels = ({r["Item"]: _decision(r["Bilingual decision"]) for r in _rows(wb["Arabic labels"])}
              if "Arabic labels" in wb.sheetnames else {})
    return questions, groups, allocation, point_fixes, sme_decisions, sign, labels


def sign_off_record(sign):
    """The Sign-off sheet as a record, or None while any entry is missing or
    not confirmed. Only a complete, confirmed sheet lets the bank activate."""
    record = {
        "sme_reviewer": sign.get("SME reviewer (name, role)", ""),
        "bilingual_reviewer": sign.get("Bilingual reviewer (name)", ""),
        "date_reviewed": sign.get("Date reviewed", ""),
        "all_rows_decided": sign.get("All Questions rows decided (Y/N)", "").upper().startswith("Y"),
        "approved_for_import": sign.get("Approved for staging import as COOK1.0 (inactive) (Y/N)", "").upper().startswith("Y"),
        "comments": sign.get("Comments", ""),
    }
    complete = all(record[k] for k in ("sme_reviewer", "bilingual_reviewer", "date_reviewed",
                                        "all_rows_decided", "approved_for_import"))
    return record if complete else None


def authorisation_record(date):
    """The sign-off recorded for a management-authorised activation."""
    return {
        "type": "MANAGEMENT_AUTHORISATION",
        "authorised_on": date,
        "authorised_by": "MeritLense management",
        "instruction": "Cooking: Proceed with activation and make it available for use. "
                       "No further approval is required.",
        "sme_review": "Not carried out (waived by management)",
        "bilingual_review": "Not carried out (waived by management)",
        "content": "C1 proposals as built for review (retags, neutral Arabic endings, EN-AR point fixes, "
                   "exclusion groups, allocation Full 5/6/5/3/2 and Screening 2/2/2/1)",
        "operation": "Issues found in use are logged and corrected: docs/cooking/COOK1.0_OPERATION_LOG.md",
    }


def build(handoff, review, amendments, pre_review, authorisation=None):
    hw = load_workbook(handoff, read_only=True, data_only=True)
    raw = [list(r) for r in hw["Questions"].iter_rows(values_only=True)]
    idx = {name: raw[2].index(name) for name in raw[2] if name}
    source = [r for r in raw[3:] if r[idx["Question code"]]]
    assert len(source) == 100, len(source)

    decisions, group_decisions, alloc_decisions, fix_decisions, sme_decisions, sign, labels = read_review(review)
    undecided = sorted(code for code in decisions if _decision(decisions[code]["SME decision"]) not in DECIDED)
    undecided += sorted(f"group {g}" for g, d in group_decisions.items() if not d)
    undecided += sorted(f"allocation {c}" for c, d in alloc_decisions.items() if not d)
    undecided += sorted(f"point fix {c}" for c, d in fix_decisions.items() if not d)
    undecided += sorted(f"label {i}" for i, d in labels.items() if not d)
    if authorisation:
        # Built from the proposals, exactly as --pre-review, but signed off.
        pre_review = True
    if undecided and not pre_review:
        raise SystemExit(f"{len(undecided)} review items undecided (e.g. {', '.join(undecided[:6])}). "
                         "Record the SME decisions, or build with --pre-review for staging tests only.")
    signed = authorisation_record(authorisation) if authorisation else (None if pre_review else sign_off_record(sign))
    if not pre_review and signed is None:
        raise SystemExit("The Sign-off sheet is incomplete (names, date and both Y confirmations are required).")
    if not pre_review and not labels:
        raise SystemExit("Use the C2 (or later) review workbook: it has the bilingual Arabic labels sheet.")
    if not pre_review and any(d == "AMEND" for d in labels.values()):
        raise SystemExit("Arabic labels amended: update ROLE_NAME_AR / the Cooking training wording and LABELS "
                         "to the reviewer's text, mark them APPROVE, then rebuild.")
    if not pre_review and any(d != "APPROVE" for d in alloc_decisions.values()):
        raise SystemExit("Allocation was not approved as proposed; update ALLOCATION in "
                         "build_sme_review_workbook.py to the SME's figures first.")

    def decided(code):
        return "APPROVE" if pre_review else _decision(decisions[code]["SME decision"])

    for code, fields in amendments.items():
        unknown = set(fields) - AMENDABLE
        if unknown:
            raise SystemExit(f"{code}: amendments may not set {sorted(unknown)}")
    missing_amend = [code for code in decisions if decided(code) == "AMEND" and code not in amendments]
    if missing_amend:
        raise SystemExit(f"AMEND without amended values in the amendments file: {', '.join(missing_amend)}")

    rejected = {code for code in decisions if decided(code) == "REJECT"}
    groups = OrderedDict()
    for gid, (codes, _) in c1.EXCLUSION_GROUPS.items():
        decision = "APPROVE" if pre_review else group_decisions.get(gid, "")
        kept = [c for c in codes if c not in rejected]
        if decision == "RETIRE ONE" and len(kept) == len(codes):
            raise SystemExit(f"{gid}: 'RETIRE ONE' but none of {codes} is REJECTed in the Questions sheet")
        if decision == "APPROVE" and len(kept) >= 2:
            groups[gid] = kept
    group_of = {c: g for g, codes in groups.items() for c in codes}

    questions, classification = [], OrderedDict()
    flags_out = {}
    for seq, r in enumerate(source, start=1):
        code = r[idx["Question code"]]
        if code in rejected:
            continue
        amend = amendments.get(code, {}) if decided(code) == "AMEND" else {}
        comp = amend.get("competency_code") or c1.RETAGS.get(code, (r[idx["Competency code"]],))[0]
        en, ar = r[idx["Question (English)"]], r[idx["Question (Arabic)"]]
        is_task = en.split()[0] in c1.TASK_VERBS
        screening = amend.get("screening_eligible",
                              r[idx["Screening eligible"]] == "Yes" or code in c1.NEW_SCREENING)
        fix = fix_decisions.get(code)
        mi_ar = r[idx["Must Include (Arabic)"]]
        if code in c1.AR_POINT_FIXES and (pre_review or fix == "APPROVE"):
            mi_ar = c1.AR_POINT_FIXES[code][0]
        mi_en = amend.get("must_include_en") or r[idx["Must Include (English)"]]
        mi_ar = amend.get("must_include_ar") or mi_ar
        points_en, points_ar = c1.split_points(mi_en), c1.split_points(mi_ar)
        if len(points_en) != len(points_ar):
            raise SystemExit(f"{code}: Must Include EN has {len(points_en)} points, AR {len(points_ar)}")
        partial_condition = r[idx["Partial-credit condition (EN)"]] or ""
        template, core, central, conditional, flags = c1.draft_core(code, comp, points_en, partial_condition)
        central_source = "partial-credit condition (draft, SME-reviewed)"
        if code in CENTRAL_PROPOSALS:
            central, central_source = CENTRAL_PROPOSALS[code][0], CENTRAL_PROPOSALS[code][1]
            flags = [f for f in flags if not f.startswith("ALL_CENTRAL")] + [
                "CENTRAL_PROPOSED: " + CENTRAL_PROPOSALS[code][1]]
        if "central" in amend:
            central, central_source = sorted(amend["central"]), "SME amendment"
        if "conditional" in amend:
            conditional = sorted(amend["conditional"])
        mapping = {"template": template, "central": central, "central_source": central_source,
                   "total_points": len(points_en)}
        if conditional:
            mapping["conditional"] = conditional
        for key in ("partial", "exception", "binary_justification"):
            if key in amend:
                mapping[key] = amend[key]
        classification[code] = {
            "core": core,
            "review_status": ("MGMT_AUTHORISED" if authorisation else "PRE_REVIEW") if pre_review
            else "SME_" + decided(code),
            "mapping": mapping,
        }
        if flags:
            flags_out[code] = flags
        questions.append({
            "role": c1.ROLE_EN,
            "role_code": c1.ROLE_CODE,
            "sector": SECTOR,
            "seq": seq,
            "question_code": code,
            "source": "expansion",
            "competency_code": comp,
            "competency_en": COMPETENCY_EN[comp],
            "criticality": c1.COMPETENCIES[comp][1],
            "screening_eligible": bool(screening),
            "question_en": amend.get("question_en") or c1.proposed_en(code, en),
            "question_ar": amend.get("question_ar") or c1.proposed_ar(code, ar, is_task),
            "must_include_en": "; ".join(points_en) + ".",
            "must_include_ar": "؛ ".join(points_ar) + ".",
            "ideal_keywords": r[idx["Ideal keywords"]] or "",
            # One negative indicator per question in the handoff: kept whole
            # (";" ending) so the importer does not split it on its commas.
            "negative_indicators": (amend.get("negative_indicators") or r[idx["Negative indicators"]]).rstrip(" .;") + ";",
            "score_note": GENERIC_NOTE,
            "training_module": r[idx["Training module"]] or "",
            "exclusion_group": group_of.get(code, ""),
            "review_status": ("MGMT_AUTHORISED" if authorisation else "PRE_REVIEW") if pre_review
            else "SME_" + decided(code),
        })

    pool, screening_pool = Counter(), Counter()
    for q in questions:
        pool[q["competency_code"]] += 1
        screening_pool[q["competency_code"]] += q["screening_eligible"]
    for tier, counts in (("FULL", pool), ("SCREENING", screening_pool)):
        for comp, need in c1.ALLOCATION[tier].items():
            if counts[comp] < need:
                raise SystemExit(f"{tier}: {comp} needs {need}, pool has {counts[comp]}")

    criticality = {comp: crit for comp, (_, crit, _) in c1.COMPETENCIES.items()}
    profile = {
        "role": c1.ROLE_EN,
        "role_ar": c1.ROLE_AR,
        "sector": SECTOR,
        "criticality": criticality,
        "screening_count": 7,
        "full_count": 21,
        "allocation": c1.ALLOCATION,
        "allocation_rationale": "Cooking work centres on kitchen safety, cooking tasks and food hygiene (all Critical); "
                                "integrity and communication are evidenced with 3 and 2 questions. Screening covers "
                                "the Critical competencies plus one Communication question.",
        "exclusion_groups": list(groups.values()),
        "new_role": True,
        # Package coverage on activation: the same as the Housekeeper role
        # (household sector). See activate_question_bank_version.
        "coverage_like": "domestic_worker",
        # activate_question_bank_version refuses a bank whose profile needs a
        # sign-off that is not recorded.
        "requires_sign_off": True,
        "sign_off": signed,
    }
    status = (f"DRAFT - AUTHORISED: activation authorised by management on {authorisation} without SME and bilingual "
              "review; built from the C1 proposals; loads inactive until activated" if authorisation else
              "DRAFT - PRE-REVIEW BUILD from the C1 proposals for staging tests; SME and bilingual decisions not "
              "recorded; cannot be activated" if pre_review else
              "DRAFT - SME and bilingual review recorded; loads inactive; activation needs management approval")
    package = {
        "version": VERSION,
        "rule_set_version": RULE_SET_VERSION,
        "status": status,
        "based_on": "MeritLense_Cooking_Skill_Question_Bank_Technical_Handoff_v1.0.xlsx; C1 SME review workbook",
        "questions_per_role": len(questions),
        "scoring": {
            "framework": "5/3/0 generic note scored by the approved GOV2.0 rule templates (22 Oct 2026)",
            "aggregation": "RESPONSE_SUM",
            "negative_severity": "Every negative indicator is a critical-failure indicator (S-07), as on live roles.",
        },
        "sme_decisions": sme_decisions if not pre_review else {},
        "review_flags": flags_out,
        "role_code_map": {c1.ROLE_EN: c1.ROLE_CODE},
        "role_profiles": [profile],
        "questions": questions,
    }

    stage = "mgmt-authorised" if authorisation else ("pre-review" if pre_review else "sme-reviewed")
    gov_specs = json.loads(GOV_SPECS.read_text(encoding="utf-8"))
    specs = {
        "spec_version": f"{VERSION}-rubrics-{stage}",
        "bank_version": VERSION,
        "authority": "Rulebook v1.0 GOV-06, SCR-01 to SCR-08; GOV2.0 generic 5/3/0 note and rule templates "
                     "(management decisions of 20 and 22 Oct 2026) applied unchanged to the Cooking bank.",
        "ordinals": "Point numbers are 1-based positions in the question's English Must Include list.",
        "generic_530": copy.deepcopy(gov_specs["generic_530"]),
        "questions": {},
    }
    specs["generic_530"]["applies_to"] = "Every Cooking question (all use the generic 5/3/0 note)."
    gov_class = json.loads(GOV_CLASSIFICATION.read_text(encoding="utf-8"))
    core_points = {
        "bank_version": VERSION,
        "classification_version": f"{VERSION}-core-{stage}",
        "status": "TEMPLATES_APPROVED",
        "source": "C1 SME review workbook draft rule columns" + ("" if pre_review else " as decided by the SME"),
        "decision": copy.deepcopy(gov_class["decision"]),
        "activation": gov_class["activation"],
        # The five approved templates, reused verbatim (same versions).
        "templates": copy.deepcopy(gov_class["templates"]),
        "questions": classification,
    }
    return package, specs, core_points, flags_out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--handoff", required=True)
    parser.add_argument("--review", required=True, help="The decided C1 SME review workbook")
    parser.add_argument("--amendments", help="JSON: question code -> amended fields (AMEND rows)")
    parser.add_argument("--pre-review", action="store_true",
                        help="Build from the proposals for staging tests (no sign-off; cannot be activated)")
    parser.add_argument("--management-authorisation", metavar="DATE",
                        help="Build from the proposals and record management's authorisation (YYYY-MM-DD) as "
                             "the sign-off, so the bank can be activated without the SME/bilingual review")
    parser.add_argument("--out-dir", default=str(FIXTURES))
    args = parser.parse_args()
    amendments = json.loads(Path(args.amendments).read_text(encoding="utf-8")) if args.amendments else {}
    package, specs, core_points, flags = build(args.handoff, args.review, amendments, args.pre_review,
                                               args.management_authorisation)
    out = Path(args.out_dir)
    for name, data in (("cooking_v1_0.json", package), ("rubric_specs_cook1_0.json", specs),
                       ("rubric_core_points_cook1_0.json", core_points)):
        (out / name).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    comp = Counter(q["competency_code"] for q in package["questions"])
    scr = Counter(q["competency_code"] for q in package["questions"] if q["screening_eligible"])
    print(f"{package['version']}: {len(package['questions'])} questions; pool {dict(comp)}; screening {dict(scr)}; "
          f"{len(package['role_profiles'][0]['exclusion_groups'])} exclusion groups; "
          f"{len(flags)} questions flagged for the SME; sign-off "
          f"{'recorded' if package['role_profiles'][0]['sign_off'] else 'NOT recorded'}")


if __name__ == "__main__":
    main()
