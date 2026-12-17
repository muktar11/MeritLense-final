"""Multi-Role Workforce Readiness Report as a PDF (design approved 11 Dec 2026).

Built from the same payload as the employer page (assessment_payload), so
the page and the PDF always show the same results. Each role keeps its own
readiness: there is no combined score, overall verdict or ranking (decision
A1, review point 2). The verifiable documents are each role's own report; the
PDF carries a QR code per role that opens that report's verification page.
"""
import math
from datetime import datetime

from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.dateparse import parse_datetime

TEXT = {
    "title": ("Multi-Role Workforce Readiness Report", "تقرير الجاهزية متعدد الأدوار للقوى العاملة"),
    "candidate": ("Candidate", "المرشح"),
    "report_date": ("Report Date", "تاريخ التقرير"),
    "reference": ("Reference", "المرجع"),
    "banner_title": ("Readiness by Role", "الجاهزية حسب الدور"),
    "banner_note": (
        "Each role is judged on its own. There is no combined score, overall verdict or ranking.",
        "يُقيَّم كل دور بمفرده. لا توجد درجة مجمّعة ولا حكم إجمالي ولا ترتيب.",
    ),
    "overview": ("Role Readiness Overview", "نظرة عامة على جاهزية الأدوار"),
    "all_roles": ("All Roles", "كل الأدوار"),
    "overall_score": ("Overall Score", "الدرجة الإجمالية"),
    "of": ("{a} of {b}", "{a} من {b}"),
    "competencies_assessed": ("Competencies Assessed", "كفاءات مُقيَّمة"),
    "matrix": ("Competency Matrix", "مصفوفة الكفاءات"),
    "competency": ("Competency", "الكفاءة"),
    "status_guide": ("Status Guide", "دليل الحالات"),
    "strengths": ("Strengths", "نقاط القوة"),
    "gaps": ("Gaps & Training Recommendations", "الفجوات وتوصيات التدريب"),
    "next_steps": ("Next Steps", "الخطوات التالية"),
    "no_strengths": ("No competency met the standard yet.", "لم تستوفِ أي كفاءة المعيار بعد."),
    "no_gaps": ("No gaps identified in the competencies assessed.", "لم تُحدَّد فجوات في الكفاءات المُقيَّمة."),
    "recommended": ("Recommended:", "التدريب الموصى به:"),
    "priority": ("{p} Priority", "أولوية {p}"),
    # AI-Led Assessment (Option B; 17 Dec 2026): no Human Review wording.
    "human_review": ("Result Processing", "معالجة النتيجة"),
    "human_review_none": ("Fully automatic AI-Led Assessment for every role",
                          "تقييم آلي بالكامل يقوده الذكاء الاصطناعي لكل دور"),
    "human_review_held": ("On hold: {roles}", "معلّقة: {roles}"),
    "verify": ("Verify Report", "التحقق من التقرير"),
    "verify_note": ("Scan a role's QR code to check its report.", "امسح رمز QR للدور للتحقق من تقريره."),
    "identity": ("Identity verification", "التحقق من الهوية"),
    "verified": ("Verified", "تم التحقق"),
    "not_verified": ("Not verified", "لم يتم التحقق"),
    "separate": ("separate from readiness", "مستقل عن نتيجة الجاهزية"),
    "screening_only": (
        "Initial screening only: for each role, this screening assesses that role's Critical competencies. "
        "It is not a full assessment of all five competencies, and no certificate is issued.",
        "فحص أولي فقط: يقيّم هذا الفحص لكل دور الكفاءات الحرجة لذلك الدور. "
        "ليس تقييمًا كاملًا للكفاءات الخمس، ولا تُصدر شهادة.",
    ),
    "earlier_rule": (
        "{role}: scored before the zero-score rule (OUT-07) went live on 8 Dec 2026. Under the current rule it "
        "would be Partially Ready; the stored result is not changed.",
        "{role}: قُيِّمت قبل تفعيل قاعدة الدرجة الصفرية (OUT-07) في 8 ديسمبر 2026. وفق القاعدة الحالية تكون "
        "\"جاهز جزئيًا\"؛ لم تُغيَّر النتيجة المحفوظة.",
    ),
    "generated": ("Generated {when} UTC · MeritLense", "أُنشئ في {when} بالتوقيت العالمي · MeritLense"),
}

READINESS = {
    "READY": (("Ready", "جاهز"), "ready"),
    "PARTIALLY_READY": (("Partially Ready", "جاهز جزئيًا"), "partial"),
    "NOT_READY": (("Not Ready", "غير جاهز"), "notready"),
    "INCOMPLETE": (("Incomplete", "غير مكتمل"), "muted"),
}

ROLE_STATE = {
    "NOT_STARTED": ("Not started", "لم يبدأ"),
    "IN_PROGRESS": ("In progress", "قيد التنفيذ"),
    "PROCESSING": ("Processing", "قيد المعالجة"),
    "UNDER_REVIEW": ("Under review", "قيد المراجعة"),
    "INSUFFICIENT_EVIDENCE": ("Insufficient Evidence", "أدلة غير كافية"),
    "INCOMPLETE": ("Incomplete", "غير مكتمل"),
    "CANCELLED": ("Cancelled", "ملغى"),
}

CELL = {
    "MEETS_STANDARD": (("Assessed", "مُقيَّمة"), "ok"),
    "GAP_CONFIRMED": (("Gap confirmed", "فجوة مؤكدة"), "gap"),
    "NOT_ASSESSED": (("Not assessed", "غير مقيَّمة"), "na"),
    "NOT_APPLICABLE": (("Not applicable", "غير منطبقة"), "off"),
}

GUIDE = [
    (("Assessed – meets standard", "مُقيَّمة – تستوفي المعيار"), "ok"),
    (("Gap confirmed", "فجوة مؤكدة"), "gap"),
    (("Not assessed", "غير مقيَّمة"), "na"),
    (("Not applicable", "غير منطبقة"), "off"),
]

NEXT_STEP = {
    "PROCEED": ("Proceed for this role", "المتابعة لهذا الدور"),
    "PROCEED_WITH_TRAINING": (
        "Proceed, with training for the confirmed gap, then reassess",
        "المتابعة مع التدريب على الفجوة المؤكدة ثم إعادة التقييم",
    ),
    "TRAIN_THEN_REASSESS": ("Train on the confirmed gap, then reassess", "التدريب على الفجوة المؤكدة ثم إعادة التقييم"),
    "NOT_SUITABLE_NOW": ("Not ready now; train before any reassessment", "غير جاهز حاليًا؛ التدريب قبل أي إعادة تقييم"),
    "COMPLETE_ASSESSMENT": ("Reassess this role to get a result", "أعد تقييم هذا الدور للحصول على نتيجة"),
}

# Card tints, in role order (mockup: blue, then purple).
TINTS = ["blue", "purple", "teal", "amber"]

ICONS = {
    "car": '<path d="M5 17h14M6 17v2M18 17v2M4 13l2-5a2 2 0 0 1 1.9-1.4h8.2A2 2 0 0 1 18 8l2 5v4H4z"/>'
           '<circle cx="8" cy="14" r="1"/><circle cx="16" cy="14" r="1"/>',
    "home": '<path d="M3 11 12 4l9 7"/><path d="M5 10v10h5v-6h4v6h5V10"/>',
    "chef": '<path d="M17 21a1 1 0 0 0 1-1v-5.35c0-.46.32-.84.73-1.04a4 4 0 0 0-2.14-7.59 5 5 0 0 0-9.18 0 '
            '4 4 0 0 0-2.14 7.59c.41.2.73.58.73 1.04V20a1 1 0 0 0 1 1Z"/><path d="M6 17h12"/>',
    "heart": '<path d="M19 14c1.5-1.5 3-3.2 3-5.5A5.5 5.5 0 0 0 12 5 5.5 5.5 0 0 0 2 8.5c0 2.3 1.5 4 3 5.5l7 7Z"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "briefcase": '<rect x="2" y="7" width="20" height="14" rx="2"/><path d="M16 21V5a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v16"/>',
}


def role_icon(role_code):
    code = (role_code or "").lower()
    for keys, icon in (
        (("driver",), "car"),
        (("cook", "chef", "restaurant", "kitchen"), "chef"),
        (("housekeeper", "domestic", "cleaner", "home_care"), "home"),
        (("care", "nurs", "patient", "child"), "heart"),
        (("security", "guard"), "shield"),
    ):
        if any(k in code for k in keys):
            return icon
    return "briefcase"


RING_RADIUS = 52
RING_LENGTH = 2 * math.pi * RING_RADIUS


def _date(value, ar):
    if isinstance(value, str):
        value = parse_datetime(value)
    if not isinstance(value, datetime):
        return ""
    months_ar = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر",
                 "أكتوبر", "نوفمبر", "ديسمبر"]
    if ar:
        return f"{value.day} {months_ar[value.month - 1]} {value.year}"
    return value.strftime("%b %d, %Y")


def build_context(data, role_names, *, language="en"):
    """Template context for one assessment. `data` is assessment_payload(...,
    include_qr=True); `role_names` maps role_code to the name to show."""
    ar = language == "ar"
    t = {key: pair[1 if ar else 0] for key, pair in TEXT.items()}
    sep = "، " if ar else ", "

    roles = []
    for index, role in enumerate(data["roles"]):
        name = role_names.get(role["role_code"]) or role["role_name"]
        has_result = role["state"] == "RESULT"
        readiness = READINESS.get(role.get("readiness_status") or "")
        matrix = role.get("competency_matrix") or []
        assessed = [row for row in matrix if row.get("assessed")]
        pct = role.get("overall_percentage")
        roles.append({
            "name": name,
            "code": role["role_code"],
            "icon": ICONS[role_icon(role["role_code"])],
            "tint": TINTS[index % len(TINTS)],
            "has_result": has_result,
            "pill": (readiness[0][1 if ar else 0] if has_result and readiness
                     else ROLE_STATE.get(role["state"], ("", ""))[1 if ar else 0]),
            "pill_class": readiness[1] if has_result and readiness else "muted",
            "score": f"{pct:.2f}%" if has_result and pct is not None else "—",
            "ring_dash": f"{RING_LENGTH * max(0.0, min(100.0, pct or 0)) / 100:.2f}" if has_result else "0",
            "ring_length": f"{RING_LENGTH:.2f}",
            # In scope for this screening: every assessed competency plus any
            # Critical one that could not be assessed.
            "assessed_text": t["of"].format(
                a=len(assessed), b=sum(1 for row in matrix if row.get("assessed") or row.get("critical")),
            ) if has_result else "—",
            "matrix": {row["competency_code"]: row for row in matrix},
            "strengths": role.get("strengths") or [],
            "gaps": role.get("gaps") or [],
            "next_step": NEXT_STEP.get(role.get("next_step") or "", ("", ""))[1 if ar else 0],
            "held": bool(role.get("held_for_human_review")),
            "identity": (t["verified"] if role.get("identity_verified") else t["not_verified"])
            if role.get("identity_verified") is not None else "",
            "earlier_rule": t["earlier_rule"].format(role=name) if role.get("earlier_rule_note") else "",
            "report_number": role.get("report_number") or "",
            "qr": role.get("verification_qr") or "",
        })

    # Competency rows: the report's five, in order, from the first role with a matrix.
    first = next((r for r in data["roles"] if r.get("competency_matrix")), None)
    with_matrix = [r for r in roles if r["matrix"]]
    rows = []
    for i, row in enumerate((first or {}).get("competency_matrix") or []):
        code = row["competency_code"]
        cells = []
        for role in with_matrix:
            cell = role["matrix"].get(code) or {"state": "NOT_APPLICABLE"}
            (label, css) = CELL.get(cell["state"], CELL["NOT_APPLICABLE"])
            text = label[1 if ar else 0]
            if cell["state"] == "GAP_CONFIRMED" and cell.get("priority_display"):
                text = f"{text} · {cell['priority_display']}"
            cells.append({"text": text, "css": css, "critical": bool(cell.get("critical"))})
        guide = GUIDE[i] if i < len(GUIDE) else None
        rows.append({
            "label": row["label"],
            "code": code,
            "cells": cells,
            "guide": {"text": guide[0][1 if ar else 0], "css": guide[1]} if guide else None,
        })

    multi = len(roles) > 1
    # One line per role keeps a 3-4 role report on one page.
    strengths = ([f"{r['name']}: {sep.join(r['strengths'])}" for r in roles if r["has_result"] and r["strengths"]]
                 if multi else [s for r in roles if r["has_result"] for s in r["strengths"]])
    gaps = [{**g, "role": r["name"], "icon": r["icon"], "tint": r["tint"],
             "priority_text": t["priority"].format(p=g.get("priority_display") or g.get("priority"))
             if (g.get("priority_display") or g.get("priority")) else ""}
            for r in roles if r["has_result"] for g in r["gaps"]]
    steps = [f"{r['name']}: {r['next_step']}" for r in roles if r["has_result"] and r["next_step"]]
    held = [r["name"] for r in roles if r["held"]]

    dates = [parse_datetime(r["report_generated_at"]) for r in data["roles"] if r.get("report_generated_at")]
    report_date = max([d for d in dates if d], default=None) or data["created_at"]

    return {
        "lang": "ar" if ar else "en",
        "dir": "rtl" if ar else "ltr",
        # Physical sides for the PDF engine, which ignores logical CSS properties.
        "s": "right" if ar else "left",
        "e": "left" if ar else "right",
        "cols": 3 if len(roles) == 3 else 2,
        "t": t,
        "candidate": data["candidate"]["name"],
        "reference": data["reference"],
        "report_date": _date(report_date, ar),
        "summary": [{"name": r["name"], "pill": r["pill"], "css": r["pill_class"]} for r in roles],
        "roles": roles,
        "matrix_roles": [r["name"] for r in with_matrix],
        "rows": rows,
        "strengths": strengths,
        "gaps": gaps,
        "steps": steps,
        "human_review": t["human_review_held"].format(roles=sep.join(held)) if held else t["human_review_none"],
        "verify_roles": [r for r in roles if r["qr"]],
        "identity_rows": [r for r in roles if r["identity"]],
        "earlier_rules": [r["earlier_rule"] for r in roles if r["earlier_rule"]],
        "generated": t["generated"].format(when="⁦" + timezone.now().strftime("%Y-%m-%d %H:%M") + "⁩"),
    }


def render_pdf(data, role_names, *, language="en"):
    from api.reports.services import EvaluationReportService

    context = build_context(data, role_names, language=language)
    from api.core.pdf_fonts import arabic_font_context, latin_font_context

    context["logo_data_uri"] = EvaluationReportService._logo_data_uri()
    context.update(latin_font_context())
    if language == "ar":
        context.update(arabic_font_context())
    html = render_to_string("multi_role/readiness_report.html", context)
    return EvaluationReportService._render_html_to_pdf(html), html
