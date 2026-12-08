"""Cooking (Household) bank - SME and bilingual review workbook (C1; C2 adds
the central proposals for COM-010/015 and the Arabic labels sheet).

Reads the authoring handoff (MeritLense_Cooking_Skill_Question_Bank_Technical_
Handoff_v1.0.xlsx) and writes one review workbook with a decision column for
every proposed change. Nothing is imported or activated; no question is
added. Proposals follow the approved decisions of 8 Dec 2026 (Option D) and
the existing GOV2.0 conventions (prompt form, rule templates, Core points,
allocation rules).

    python -I scripts/question_bank/cooking/build_sme_review_workbook.py \
        --handoff "<path to handoff .xlsx>" --out docs/cooking/<name>.xlsx
"""
import argparse
import re
from collections import Counter, OrderedDict

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

ROLE_CODE = "domestic_worker_cooking"
ROLE_EN = "Cooking (Household)"
ROLE_AR = "الطبخ المنزلي"

COMPETENCIES = OrderedDict([
    ("safety_awareness", ("Safety Awareness", "Critical", "TPL-SAFEGUARD")),
    ("task_execution", ("Practical Task Execution", "Critical", "TPL-PROCEDURE")),
    ("hygiene_standards", ("Hygiene Standards", "Critical", "TPL-HYGIENE")),
    ("behavior_integrity", ("Behavior & Integrity", "Non-Critical", "TPL-INTEGRITY")),
    ("communication_ability", ("Communication Ability", "Non-Critical", "TPL-COMMUNICATION")),
])
ALLOCATION = {
    "FULL": {"safety_awareness": 5, "task_execution": 6, "hygiene_standards": 5,
             "behavior_integrity": 3, "communication_ability": 2},
    "SCREENING": {"safety_awareness": 2, "task_execution": 2, "hygiene_standards": 2,
                  "communication_ability": 1},
}

# -- proposals --------------------------------------------------------------

RETAGS = {
    "COK-BEH-009": ("safety_awareness", "A drink spilled on the floor is a slip hazard: the expected actions (warn, "
                                        "clean, dry, keep people away) test safety, not integrity."),
    "COK-BEH-011": ("hygiene_standards", "Raw food stored above cooked food is a cross-contamination control."),
    "COK-BEH-015": ("safety_awareness", "Leaving cooking unattended is a fire/burn hazard decision."),
}

# 33 existing questions proposed Screening-eligible (with the 7 already
# eligible: 40, as on every live role). Balanced to the Screening allocation
# (Safety 2, Task 2, Hygiene 2, Communication 1) with room for fresh retakes;
# one question per near-duplicate group where possible.
NEW_SCREENING = {
    "COK-SAF-002", "COK-SAF-005", "COK-SAF-006", "COK-SAF-007", "COK-SAF-009", "COK-SAF-011",
    "COK-SAF-012", "COK-SAF-013", "COK-SAF-017", "COK-SAF-018",
    "COK-TSK-002", "COK-TSK-005", "COK-TSK-006", "COK-TSK-009", "COK-TSK-010", "COK-TSK-012",
    "COK-TSK-022", "COK-TSK-023",
    "COK-HYG-005", "COK-HYG-006", "COK-HYG-007", "COK-HYG-008", "COK-HYG-009", "COK-HYG-011",
    "COK-HYG-016", "COK-HYG-017", "COK-HYG-018",
    "COK-COM-003", "COK-COM-004", "COK-COM-005", "COK-COM-008", "COK-COM-010", "COK-COM-013",
}

# Near-duplicate / overlapping questions: at most one per session.
EXCLUSION_GROUPS = OrderedDict([
    ("XG-01", (["COK-COM-007", "COK-COM-014"], "Serving time unclear - nearly the same prompt and points. "
                                               "Option: retire COM-014 (pool 99) instead of grouping.")),
    ("XG-02", (["COK-BEH-009", "COK-HYG-022"], "Spill / wet kitchen floor. Option: retire one (pool 99).")),
    ("XG-03", (["COK-SAF-009", "COK-SAF-020"], "Child near a hot cooker or oven.")),
    ("XG-04", (["COK-SAF-019", "COK-HYG-012"], "Knife hidden in / washed from the sink.")),
    ("XG-05", (["COK-TSK-003", "COK-HYG-003", "COK-HYG-019"], "Raw chicken, board and cross-contamination.")),
    ("XG-06", (["COK-COM-008", "COK-COM-015", "COK-BEH-013"], "Allergies and dietary restrictions.")),
    ("XG-07", (["COK-TSK-020", "COK-COM-002"], "Ingredient missing or running low.")),
    ("XG-08", (["COK-HYG-001", "COK-HYG-002"], "When and how to wash hands.")),
    ("XG-09", (["COK-BEH-008", "COK-HYG-006"], "Whether leftovers are safe / storing leftovers.")),
])

# EN/AR Must Include mismatches: Arabic split to the English points.
AR_POINT_FIXES = {
    "COK-SAF-003": ("إيقاف الاستخدام؛ عدم ترقيعه؛ إغلاق المصدر إذا كان آمنًا؛ إبعاد مصادر الاشتعال؛ طلب إصلاح من فني مختص.",
                    "Arabic merged points 4-5 ('keep ignition away' + 'request qualified repair'); split into two."),
    "COK-SAF-011": ("تجنب الجهاز والقابس المبتلين؛ عدم اللمس بيد مبللة؛ العزل من نقطة جافة وآمنة إن أمكن؛ الإبلاغ؛ تجفيف المكان بعد العزل.",
                    "Arabic merged points 4-5 ('alert' + 'dry area after isolation'); split into two."),
    "COK-SAF-018": ("إطفاء الموقد فقط إذا كان آمنًا؛ تجنب المفاتيح المبتلة أو الكهربائية؛ تركه يبرد؛ الإبلاغ عن تسرب السائل؛ عدم الاستخدام حتى الفحص.",
                    "Arabic merged points 4-5 and dropped 'electrical' from point 2; split and restored."),
}

# Arabic scenario sentences addressed to a woman (and SAF-001's spelling):
# neutral wording proposed. A bilingual reviewer confirms each.
AR_NEUTRAL_SCENARIO = {
    "COK-SAF-001": "توجد رائحة غاز قبل إشعال الموقد.",
    "COK-SAF-003": "يوجد تشقق في خرطوم الغاز.",
    "COK-SAF-017": "يوجد جهاز جديد في المطبخ، وطريقة تشغيله غير معروفة لك.",
    "COK-BEH-001": "أُضيف ملح زائد إلى الطعام بالخطأ أثناء طهيك.",
    "COK-BEH-002": "يتبيّن لك أن مكوّنًا استخدمته في الطبخ قد لا يكون مسموحًا.",
    "COK-BEH-008": "سلامة بقايا الطعام غير مؤكدة بالنسبة لك.",
    "COK-BEH-012": "انكسر طبق منك أثناء التحضير.",
    "COK-BEH-015": "يلزمك مغادرة المطبخ لفترة قصيرة أثناء الطهي.",
    "COK-BEH-016": "بعد التقديم، يتبيّن لك أن أحد المكونات لم يُضف.",
    "COK-COM-004": "ملصق طعام أو تعليمات جهاز غير مفهومة لك.",
    "COK-COM-007": "موعد تقديم الطبق غير مؤكد بالنسبة لك.",
    "COK-COM-009": "يلزمك إبلاغ صاحب العمل بالأطباق الجاهزة.",
    "COK-COM-011": "يلزمك السؤال عمّا إذا كان يمكن تجميد الطعام.",
    "COK-COM-012": "يسأل ضيف عن مكونات الطعام، والإجابة غير مؤكدة لديك.",
    "COK-COM-013": "يلزمك الإبلاغ عن جهاز قد يكون غير آمن.",
    "COK-COM-015": "يلزم توضيح نظام غذائي خاص أو منع أحد المكونات.",
}
AR_ISSUE = {
    "COK-SAF-001": "Spelling: تشمين (should be تشمّين) and feminine address; neutral wording proposed.",
}

# Questions whose draft rule makes every point central (no 3 band): their
# own partial-credit condition keeps point 2, proposed as the central outcome.
CENTRAL_PROPOSALS = {
    "COK-COM-010": ([2], "partial-credit condition: 'Asks for confirmation but omits identifying responsible person'"),
    "COK-COM-015": ([2], "partial-credit condition: 'Confirms excluded item but omits cross-contact clarification'"),
}

# Role name and training wording shown to candidates and employers; English
# from the handoff (Training Mapping), Arabic for the bilingual reviewer.
LABELS = [
    ("Role name", "Cooking (Household)", "الطبخ المنزلي"),
    ("Training - Safety Awareness", "Kitchen Safety Awareness: Gas, Fire, Electrical Appliances & Burns",
     "التوعية بالسلامة في المطبخ: الغاز والحريق والأجهزة الكهربائية والحروق"),
    ("Training - Practical Task Execution", "Basic Home Cooking: Preparation, Cooking Methods & Meal Organization",
     "أساسيات الطبخ المنزلي: التحضير وطرق الطهي وتنظيم الوجبات"),
    ("Training - Hygiene & Standards", "Food Hygiene: Handwashing, Cross-Contamination & Safe Storage",
     "نظافة الغذاء: غسل اليدين ومنع التلوث المتبادل والتخزين الآمن"),
    ("Training - Behavioral Indicators", "Workplace Responsibility: Instructions, Errors & Reporting",
     "المسؤولية في العمل: اتباع التعليمات والتعامل مع الأخطاء والإبلاغ عنها"),
    ("Training - Communication Ability", "Household Meal Communication: Clarification, Preferences & Updates",
     "التواصل بشأن وجبات المنزل: الاستيضاح والتفضيلات وإبلاغ المستجدات"),
]

EN_TIDY = [  # article fixes for prompts turned into "Explain how to ..." / scenarios
    ("leave kitchen ready", "leave the kitchen ready"), ("keep worktop", "keep the worktop"),
    ("in refrigerator", "in the refrigerator"), ("keep refrigerator", "keep the refrigerator"),
    ("pests in kitchen", "pests in the kitchen"), ("clean microwave", "clean the microwave"),
    ("clean gas cooker", "clean the gas cooker"), ("dropped on floor", "dropped on the floor"),
    ("keep kitchen sink", "keep the kitchen sink"), ("keep kitchen floor", "keep the kitchen floor"),
    ("Meal request changes", "The meal request changes"), ("Meal is running late", "The meal is running late"),
    ("Guest dietary restrictions", "A guest's dietary restrictions"),
]
EN_SPECIAL = {
    "COK-HYG-002": ("When must hands be washed during cooking? Name the moments.", "متى يجب غسل اليدين أثناء الطهي؟"),
}
TASK_VERBS = {"Start", "Wash", "Prepare", "Measure", "Chop", "Cook", "Boil", "Pan-fry", "Bake", "Reheat", "Use",
              "Pack", "Check", "Make", "Finish", "Follow", "Clean", "Store", "Keep", "Manage", "Prevent", "Handle",
              "Protect", "Cool", "Identify"}
SCENARIO_EN = " What should you do?"
SCENARIO_AR = " ما التصرف الصحيح؟"
FEMININE = re.compile(r"(?:\bت\w+ين\b|متأكدة|استخدمتِ|لا تعرفين|لا تفهمين)")
CONDITIONAL = re.compile(r"\b(if needed|as needed|as required|if required|where needed|where required|if necessary|"
                         r"when needed|if present|if any|if applicable|if unsure|if instructed|if available)\b", re.I)


def split_points(text):
    return [p.strip(" .") for p in re.split(r"[;؛]", text or "") if p.strip(" .")]


def proposed_en(code, text):
    if code in EN_SPECIAL:
        return EN_SPECIAL[code][0]
    text = text.strip()
    first = text.split()[0]
    if first in TASK_VERBS:
        body = text[0].lower() + text[1:]
        out = "Explain how to " + body.rstrip(".") + "."
    else:
        out = text.rstrip(".") + "." + SCENARIO_EN
    for a, b in EN_TIDY:
        out = out.replace(a, b)
    return out


def proposed_ar(code, text, is_task):
    if code in EN_SPECIAL:
        return EN_SPECIAL[code][1]
    base = AR_NEUTRAL_SCENARIO.get(code, text.strip())
    if is_task:
        body = base.rstrip(".").strip()
        if body.startswith("ال"):
            body = "لل" + body[2:]
        else:
            body = "ل" + body
        return "ما الخطوات الصحيحة " + body + "؟"
    return base.rstrip(".") + "." + SCENARIO_AR


_STOP = {"with", "without", "before", "after", "only", "when", "from", "into", "that", "this", "them", "their",
          "uses", "use", "food", "safe", "safely", "omits", "does", "using", "item", "items", "appropriate"}


def _tokens(text):
    """Crude stems (first 4 letters) so 'ignition' meets 'ignite' and
    'separates' meets 'separate'."""
    return {w[:4] for w in re.findall(r"[a-z]+", text.lower()) if len(w) >= 4 and w not in _STOP}


def draft_core(code, comp, points, partial):
    """Draft rule mapping in the GOV2.0 Core-points format (to be approved):
    every Must Include point Core; central = the points the question's own
    partial-credit condition keeps (the safe direction of a 3); conditional =
    points with an explicit condition phrase (permission limits such as 'only
    if safe' are not conditions, per TPL rules)."""
    kept = partial.split(" but ")[0] if " but " in partial else ""
    kept_tokens = _tokens(kept)
    scores = []
    for i, p in enumerate(points, start=1):
        overlap = len(_tokens(p) & kept_tokens)
        scores.append((overlap, i))
    central = sorted(i for s, i in scores if s >= 1 and s == max(scores)[0]) if kept_tokens else []
    flags = []
    if not central:
        central = [1]
        flags.append("CENTRAL_CHECK: partial condition does not name a kept point; point 1 assumed")
    conditional = [i for i, p in enumerate(points, start=1) if CONDITIONAL.search(p)]
    if len(central) == len(points):
        flags.append("ALL_CENTRAL: needs a partial mapping or a BINARY justification")
    template = COMPETENCIES[comp][2]
    return template, list(range(1, len(points) + 1)), central, conditional, flags


# -- workbook ---------------------------------------------------------------

HEAD = Font(bold=True, color="FFFFFF")
HEAD_FILL = PatternFill("solid", fgColor="0B4F8A")
PROP_FILL = PatternFill("solid", fgColor="E7F0F8")
DEC_FILL = PatternFill("solid", fgColor="FFF4CE")
WRAP = Alignment(wrap_text=True, vertical="top")
RTL = Alignment(wrap_text=True, vertical="top", horizontal="right", readingOrder=2)


def _sheet(wb, title, headers, widths, rows, proposal_cols=(), decision_cols=(), rtl_cols=(), decision_choices=None):
    ws = wb.create_sheet(title)
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c)
        cell.font, cell.fill, cell.alignment = HEAD, HEAD_FILL, WRAP
        ws.column_dimensions[get_column_letter(c)].width = widths[c - 1] if c - 1 < len(widths) else 18
    for row in rows:
        ws.append(row)
    for r in range(2, ws.max_row + 1):
        for c in range(1, len(headers) + 1):
            cell = ws.cell(row=r, column=c)
            cell.alignment = RTL if c in rtl_cols else WRAP
            if c in proposal_cols:
                cell.fill = PROP_FILL
            if c in decision_cols:
                cell.fill = DEC_FILL
    ws.freeze_panes = "B2"
    if decision_choices and decision_cols and ws.max_row > 1:
        dv = DataValidation(type="list", formula1='"%s"' % ",".join(decision_choices), allow_blank=True)
        ws.add_data_validation(dv)
        col = get_column_letter(min(decision_cols))
        dv.add(f"{col}2:{col}{ws.max_row}")
    return ws


def build(handoff, out):
    wb_in = load_workbook(handoff, read_only=True, data_only=True)
    rows = [list(r) for r in wb_in["Questions"].iter_rows(values_only=True)]
    header = rows[2]
    idx = {name: header.index(name) for name in header if name}
    questions = [r for r in rows[3:] if r[idx["Question code"]]]
    assert len(questions) == 100, len(questions)

    q_rows, counts, fem = [], Counter(), []
    pool_after, screening_after = Counter(), Counter()
    group_of = {c: g for g, (codes, _) in EXCLUSION_GROUPS.items() for c in codes}
    for r in questions:
        code = r[idx["Question code"]]
        comp = r[idx["Competency code"]]
        new_comp, retag_note = RETAGS.get(code, (comp, ""))
        en, ar = r[idx["Question (English)"]], r[idx["Question (Arabic)"]]
        is_task = en.split()[0] in TASK_VERBS
        cur_scr = r[idx["Screening eligible"]] == "Yes"
        new_scr = cur_scr or code in NEW_SCREENING
        if code in NEW_SCREENING and cur_scr:
            raise SystemExit(f"{code} already eligible")
        mi_en = split_points(r[idx["Must Include (English)"]])
        mi_ar_text = AR_POINT_FIXES.get(code, (r[idx["Must Include (Arabic)"]], ""))[0]
        mi_ar = split_points(mi_ar_text)
        partial = r[idx["Partial-credit condition (EN)"]] or ""
        template, core, central, conditional, flags = draft_core(code, new_comp, mi_en, partial)
        if code in CENTRAL_PROPOSALS:
            central = CENTRAL_PROPOSALS[code][0]
            flags = [f for f in flags if not f.startswith("ALL_CENTRAL")] + [
                "CENTRAL_PROPOSED: " + CENTRAL_PROPOSALS[code][1]]
        if len(mi_en) != len(mi_ar):
            flags.append(f"EN/AR POINTS {len(mi_en)}/{len(mi_ar)}")
        ar_note = AR_ISSUE.get(code) or ("Feminine address; neutral wording proposed." if code in AR_NEUTRAL_SCENARIO else "")
        if code in AR_NEUTRAL_SCENARIO:
            fem.append(code)
        pool_after[new_comp] += 1
        if new_scr:
            screening_after[new_comp] += 1
        changes = []
        if new_comp != comp:
            changes.append("RETAG")
        if code in NEW_SCREENING:
            changes.append("SCREENING+")
        if code in AR_POINT_FIXES:
            changes.append("AR POINTS")
        if ar_note:
            changes.append("AR WORDING")
        if code in group_of:
            changes.append(group_of[code])
        counts.update(changes)
        q_rows.append([
            code, comp, new_comp if new_comp != comp else "", retag_note, COMPETENCIES[new_comp][1],
            "Yes" if cur_scr else "No", "Yes" if new_scr else "No", group_of.get(code, ""),
            en, proposed_en(code, en), ar, proposed_ar(code, ar, is_task), ar_note,
            "\n".join(f"{i}. {p}" for i, p in enumerate(mi_en, 1)),
            "\n".join(f"{i}. {p}" for i, p in enumerate(mi_ar, 1)),
            AR_POINT_FIXES.get(code, ("", ""))[1],
            partial, r[idx["Negative indicators"]] or "",
            template, ", ".join(map(str, core)), ", ".join(map(str, central)), ", ".join(map(str, conditional)),
            "; ".join(flags), ", ".join(changes), "", "",
        ])

    assert sum(screening_after.values()) == 40, screening_after
    for comp, n in ALLOCATION["FULL"].items():
        assert 2 * n <= pool_after[comp], (comp, n, pool_after[comp])
    for comp, n in ALLOCATION["SCREENING"].items():
        assert 2 * n <= screening_after[comp], (comp, n, screening_after[comp])

    wb = Workbook()
    readme = wb.active
    readme.title = "How to review"
    lines = [
        ("MeritLense - Cooking (Household) question bank: SME review (C1)", True),
        (f"Role: {ROLE_EN} / {ROLE_AR}  |  code {ROLE_CODE}  |  sector Domestic & Personal Support", False),
        ("Source: MeritLense_Cooking_Skill_Question_Bank_Technical_Handoff_v1.0.xlsx (100 questions). "
         "No question is added; nothing is imported or activated until every item here is decided and the "
         "staging tests pass. The bank stays INACTIVE.", False),
        ("", False),
        ("How to review", True),
        ("1. Questions sheet: one row per question. Blue columns are proposals; the yellow column is your decision "
         "(APPROVE, AMEND or REJECT). Write any amendment in the comment column, in English or Arabic.", False),
        ("2. Arabic proposals use neutral wording (no masculine or feminine address), so the same prompt suits every "
         "candidate. Please have a bilingual reviewer confirm the Arabic columns.", False),
        ("3. Draft rule columns follow the approved 22 Oct 2026 scoring templates: every Must Include point is Core; "
         "'central' is what an answer must show safely to earn 3; 'conditional' points count only when the situation "
         "applies. A Core point is never an automatic zero: only an affirmed negative indicator scores 0.", False),
        ("4. Other sheets: allocation, the Screening-eligible proposal, exclusion groups, the EN/AR point fixes, "
         "decisions for the SME, the Arabic role name and training wording (bilingual reviewer), and sign-off.", False),
        ("", False),
        ("Summary of proposals", True),
        (f"Retags: {counts['RETAG']}  |  New Screening-eligible: {counts['SCREENING+']} (total 40)  |  "
         f"Arabic point splits: {counts['AR POINTS']}  |  Arabic wording: {counts['AR WORDING']}  |  "
         f"Questions in exclusion groups: {sum(len(c) for c, _ in EXCLUSION_GROUPS.values())} in {len(EXCLUSION_GROUPS)} groups  |  "
         "Prompt endings: all 100", False),
    ]
    for text, bold in lines:
        readme.append([text])
        readme.cell(row=readme.max_row, column=1).font = Font(bold=bold, size=13 if bold else 11)
        readme.cell(row=readme.max_row, column=1).alignment = WRAP
    readme.column_dimensions["A"].width = 140

    _sheet(wb, "Questions", [
        "Code", "Competency (current)", "Proposed competency", "Retag reason", "Criticality (after retag)",
        "Screening eligible (current)", "Screening eligible (proposed)", "Exclusion group",
        "Question EN (current)", "Question EN (proposed)", "Question AR (current)", "Question AR (proposed)",
        "Arabic note", "Must Include EN", "Must Include AR (proposed where fixed)", "AR point fix",
        "Partial-credit condition (EN)", "Negative indicators (EN)", "Draft template", "Draft Core points",
        "Draft central (3-band)", "Draft conditional", "Draft flags", "Proposed changes",
        "SME decision", "SME amendment / comment",
    ], [13, 18, 18, 30, 12, 11, 11, 9, 34, 38, 30, 34, 26, 42, 40, 30, 30, 30, 15, 10, 10, 10, 26, 20, 12, 40],
        q_rows, proposal_cols={3, 7, 8, 10, 12, 15, 19, 20, 21, 22}, decision_cols={25, 26},
        rtl_cols={11, 12, 15}, decision_choices=["APPROVE", "AMEND", "REJECT"])

    alloc_rows = []
    for comp, (name, crit, template) in COMPETENCIES.items():
        alloc_rows.append([comp, name, crit, pool_after[comp], screening_after[comp],
                           ALLOCATION["FULL"].get(comp, 0), ALLOCATION["SCREENING"].get(comp, 0), template, ""])
    alloc_rows.append(["TOTAL", "", "", sum(pool_after.values()), sum(screening_after.values()),
                       sum(ALLOCATION["FULL"].values()), sum(ALLOCATION["SCREENING"].values()), "", ""])
    _sheet(wb, "Allocation", [
        "Competency code", "Competency", "Criticality", "Pool after retags", "Screening-eligible (proposed)",
        "Full allocation", "Screening allocation", "Rule template", "SME decision",
    ], [22, 26, 13, 12, 14, 12, 12, 20, 14], alloc_rows, proposal_cols={6, 7}, decision_cols={9},
        decision_choices=["APPROVE", "AMEND"])

    groups = [[g, ", ".join(codes), note, ""] for g, (codes, note) in EXCLUSION_GROUPS.items()]
    _sheet(wb, "Exclusion groups", ["Group", "Questions (at most one per session)", "Why", "SME decision"],
           [9, 44, 80, 22], groups, decision_cols={4}, decision_choices=["APPROVE", "RETIRE ONE", "NOT NEEDED"])

    fixes = []
    by_code = {r[idx["Question code"]]: r for r in questions}
    for code, (ar_text, note) in AR_POINT_FIXES.items():
        r = by_code[code]
        fixes.append([code, r[idx["Must Include (English)"]], r[idx["Must Include (Arabic)"]], ar_text, note, ""])
    _sheet(wb, "EN-AR point fixes", ["Code", "Must Include EN", "Must Include AR (current)", "Must Include AR (proposed)",
                                     "Issue", "SME decision"], [13, 50, 50, 50, 40, 14], fixes,
           proposal_cols={4}, decision_cols={6}, rtl_cols={3, 4}, decision_choices=["APPROVE", "AMEND"])

    decisions = [
        ["S-01", "Arabic form of address", "Neutral wording in all prompts (no masculine or feminine address), as "
         "proposed in the Questions sheet.", "Neutral wording: Cooking candidates can be women or men, and the same "
         "Arabic must score the same.", ""],
        ["S-02", "Competency retags", "BEH-009 and BEH-015 to Safety Awareness; BEH-011 to Hygiene Standards.",
         "Approve: the expected actions test safety/hygiene, not integrity.", ""],
        ["S-03", "Near-duplicates", "Group XG-01 (COM-007/014) and XG-02 (BEH-009/HYG-022), or retire one of each.",
         "Group them: no new writing needed and the pool stays 100. Retiring one is also acceptable.", ""],
        ["S-04", "Screening-eligible set", "33 more questions eligible (Questions sheet, 'SCREENING+'), total 40.",
         "Approve, or swap individual questions; keep about 12/10/11/7 across Safety/Task/Hygiene/Communication.", ""],
        ["S-05", "Core points and partial credit", "Draft Core / central / conditional points per question.",
         "Approve per question; correct 'central' where the flag says CENTRAL_CHECK.", ""],
        ["S-06", "Critical gates", "The handoff marks 304 Must Include points 'Critical gate? Proposed'.",
         "Not gates (20 Oct rule: Core is not a zero or a gate). Only an affirmed negative indicator scores 0 and "
         "holds the result for review, as on the 21 live roles.", ""],
        ["S-07", "Negative-indicator severity", "Severity is not given in the handoff.",
         "Treat every negative as a critical-failure indicator, as on live roles.", ""],
        ["S-08", "Arabic scoring", "Arabic answers matched to the same language-neutral indicator IDs as live roles.",
         "Approve, so Cooking can run in Arabic at release (the pending Arabic partial-credit text is not used by the "
         "engine).", ""],
    ]
    _sheet(wb, "Decisions for SME", ["ID", "Topic", "Proposal", "Recommendation", "SME decision / comment"],
           [7, 24, 60, 70, 40], decisions, decision_cols={5})

    _sheet(wb, "Arabic labels", ["Item", "English", "Arabic (proposed)", "Bilingual decision", "Amendment"],
           [30, 60, 60, 14, 40], [[item, en, ar, "", ""] for item, en, ar in LABELS],
           proposal_cols={3}, decision_cols={4, 5}, rtl_cols={3}, decision_choices=["APPROVE", "AMEND"])

    sign = [["SME reviewer (name, role)", ""], ["Bilingual reviewer (name)", ""], ["Date reviewed", ""],
            ["All Questions rows decided (Y/N)", ""], ["Approved for staging import as COOK1.0 (inactive) (Y/N)", ""],
            ["Comments", ""]]
    _sheet(wb, "Sign-off", ["Item", "Entry"], [55, 60], sign, decision_cols={2})

    wb.save(out)
    return counts, pool_after, screening_after, fem


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--handoff", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    counts, pool, screening, fem = build(args.handoff, args.out)
    print("changes:", dict(counts))
    print("pool:", dict(pool))
    print("screening:", dict(screening))
    print("arabic wording:", len(fem))


if __name__ == "__main__":
    main()
