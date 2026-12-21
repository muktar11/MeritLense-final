"""Influencer statement for a period - built on demand from the records,
so nothing has to run at month end and a past month always reads the same
(commission amounts and rates are snapshots).

Per influencer, for [start, end] (dates, inclusive):
- referred registrations: referrals created in the period;
- purchasing customers / list value / discounts / total purchase value
  (the amount collected, after any discount, excluding VAT - the commission
  base) / commission earned: first purchases made in the period (cancelled
  ones excluded);
- commission paid: payouts dated in the period;
- outstanding: everything earned up to `end` and not yet paid (pending or
  payable), whenever it was earned;
- to recover: paid commission whose purchase was refunded later.
"""
import csv
import io
from datetime import datetime, time
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import F, Sum
from django.db.models.functions import Coalesce
from django.template.loader import render_to_string
from django.utils import timezone

from .models import Commission, Influencer, Payout, Referral
from .services import hold_days

ZERO = Decimal("0.00")
EARNED_STATUSES = [Commission.PENDING, Commission.PAID, Commission.TO_RECOVER]


def _bounds(start, end):
    tz = timezone.get_current_timezone()
    return (
        timezone.make_aware(datetime.combine(start, time.min), tz),
        timezone.make_aware(datetime.combine(end, time.max), tz),
    )


def _sum(qs, field):
    return qs.aggregate(total=Sum(field))["total"] or ZERO


def _money(value):
    """Two decimal places whatever the database returns. SQLite drops the scale on
    aggregates ("100" for 100.00), so statements must not rely on it."""
    return str(Decimal(value or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def influencer_summary(influencer, start, end):
    start_dt, end_dt = _bounds(start, end)
    earned = Commission.objects.filter(
        influencer=influencer, purchased_at__gte=start_dt, purchased_at__lte=end_dt, status__in=EARNED_STATUSES,
    )
    return {
        "influencer_id": str(influencer.public_id),
        "influencer_name": influencer.name,
        "influencer_code": influencer.code,
        "b2b_commission_rate": str(influencer.b2b_commission_rate) if influencer.b2b_commission_rate is not None else None,
        "b2c_commission_rate": str(influencer.b2c_commission_rate) if influencer.b2c_commission_rate is not None else None,
        "commission_rates": influencer.rates_display,
        "referred_registrations": Referral.objects.filter(
            influencer=influencer, created_at__gte=start_dt, created_at__lte=end_dt,
        ).count(),
        "purchasing_customers": earned.count(),
        "list_value": _money(earned.aggregate(total=Sum(Coalesce("list_amount", F("purchase_amount"))))["total"]),
        "discount_total": _money(_sum(earned, "discount_amount")),
        "total_purchase_value": _money(_sum(earned, "purchase_amount")),
        "commission_earned": _money(_sum(earned, "amount")),
        "commission_paid": _money(_sum(
            Payout.objects.filter(influencer=influencer, paid_on__gte=start, paid_on__lte=end), "amount",
        )),
        "outstanding": _money(_sum(
            Commission.objects.filter(influencer=influencer, status=Commission.PENDING, purchased_at__lte=end_dt),
            "amount",
        )),
        "to_recover": _money(_sum(Commission.objects.filter(influencer=influencer, status=Commission.TO_RECOVER), "amount")),
    }


def statement_lines(influencer, start, end):
    start_dt, end_dt = _bounds(start, end)
    qs = Commission.objects.select_related("referral", "referral__user", "payout", "influencer").filter(
        purchased_at__gte=start_dt, purchased_at__lte=end_dt,
    )
    if influencer is not None:
        qs = qs.filter(influencer=influencer)
    return list(qs.order_by("purchased_at"))


def build_statement(influencer, start, end):
    """`influencer` None = every influencer with any activity in the period
    or anything outstanding."""
    if influencer is not None:
        influencers = [influencer]
    else:
        influencers = list(Influencer.objects.order_by("name"))
    rows = [influencer_summary(i, start, end) for i in influencers]
    if influencer is None:
        rows = [
            r for r in rows
            if r["referred_registrations"] or r["purchasing_customers"] or Decimal(r["commission_paid"])
            or Decimal(r["outstanding"]) or Decimal(r["to_recover"])
        ]
    keys = ["list_value", "discount_total", "total_purchase_value", "commission_earned", "commission_paid",
            "outstanding", "to_recover"]
    totals = {k: _money(sum((Decimal(r[k]) for r in rows), ZERO)) for k in keys}
    totals["referred_registrations"] = sum(r["referred_registrations"] for r in rows)
    totals["purchasing_customers"] = sum(r["purchasing_customers"] for r in rows)

    lines = statement_lines(influencer, start, end)
    currencies = sorted({c.currency.upper() for c in lines}) or ["EUR"]
    return {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "currency": currencies[0] if len(currencies) == 1 else "MIXED",
        "influencers": rows,
        "totals": totals,
        "lines": [
            {
                "influencer_name": c.influencer.name,
                "customer_name": c.referral.customer_name,
                "invoice_number": c.invoice_number,
                "purchased_at": c.purchased_at.date().isoformat(),
                "customer_type": c.customer_type or c.referral.customer_type,
                "list_amount": _money(c.list_amount if c.list_amount is not None else c.purchase_amount),
                "discount_amount": _money(c.discount_amount),
                "discount_label": c.discount_label,
                "purchase_amount": _money(c.purchase_amount),
                "currency": c.currency.upper(),
                "commission_rate": str(c.commission_rate),
                "amount": _money(c.amount),
                "status": c.effective_status,
                "paid_on": c.payout.paid_on.isoformat() if c.payout_id else None,
                "payout_reference": c.payout.reference if c.payout_id else "",
            }
            for c in lines
        ],
    }


STATUS_LABELS = {
    Commission.PENDING: "Pending (hold)",
    Commission.PAYABLE: "Payable",
    Commission.PAID: "Paid",
    Commission.CANCELLED: "Cancelled",
    Commission.TO_RECOVER: "Paid - to recover",
    Commission.RECOVERED: "Recovered",
}


def statement_csv(statement):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Influencer statement", statement["period_start"], statement["period_end"]])
    w.writerow([])
    w.writerow([
        "Influencer", "Code", "B2B rate %", "B2C rate %", "Referred registrations", "Purchasing customers",
        "Package prices (excl. VAT)", "Customer discounts", "Amount collected (excl. VAT)",
        "Commission earned", "Commission paid", "Outstanding", "To recover",
    ])
    for r in statement["influencers"]:
        w.writerow([
            r["influencer_name"], r["influencer_code"], r["b2b_commission_rate"] or "not covered",
            r["b2c_commission_rate"] or "not covered", r["referred_registrations"],
            r["purchasing_customers"], r["list_value"], r["discount_total"], r["total_purchase_value"],
            r["commission_earned"], r["commission_paid"], r["outstanding"], r["to_recover"],
        ])
    w.writerow([])
    w.writerow([
        "Influencer", "Customer", "Customer type", "Invoice", "Purchase date", "Package price (excl. VAT)",
        "Discount", "Discount name", "Amount collected (excl. VAT)", "Currency", "Rate %",
        "Commission", "Status", "Paid on", "Payout reference",
    ])
    for line in statement["lines"]:
        w.writerow([
            line["influencer_name"], line["customer_name"], line["customer_type"], line["invoice_number"],
            line["purchased_at"], line["list_amount"], line["discount_amount"], line["discount_label"],
            line["purchase_amount"], line["currency"], line["commission_rate"], line["amount"],
            STATUS_LABELS.get(line["status"], line["status"]), line["paid_on"] or "", line["payout_reference"],
        ])
    # BOM so Excel opens the UTF-8 (e.g. Arabic names) correctly.
    return "﻿" + out.getvalue()


def statement_pdf(statement, influencer=None):
    from weasyprint import HTML

    from api.payments.invoice_services import _logo_data_uri

    lines = [dict(line, status_label=STATUS_LABELS.get(line["status"], line["status"])) for line in statement["lines"]]
    html = render_to_string("referrals/statement.html", {
        "s": statement,
        "lines": lines,
        "single": influencer,
        "logo_data_uri": _logo_data_uri(),
        "generated_on": timezone.localdate(),
        "hold_days": hold_days(),
    })
    return HTML(string=html).write_pdf()
