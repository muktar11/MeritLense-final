import base64
import hashlib
import re
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from django.template.loader import render_to_string

from api.core.constants import PackageRequestBilling, PaymentMethodConstants
from api.core.pdf_fonts import arabic_font_context

# The full icon+wordmark lockup (not the icon-only mark
# certificate_services.py/reports use) - the invoice header shows the
# brand name as part of the logo image itself, with the tagline as
# separate text below it, matching the approved letterhead design.
_LOGO_PATH = Path(__file__).resolve().parents[1] / "evaluations" / "assets" / "meritlense-logo-full.png"
_logo_data_uri_cache = None


def _logo_data_uri():
    global _logo_data_uri_cache
    if _logo_data_uri_cache is None:
        encoded = base64.b64encode(_LOGO_PATH.read_bytes()).decode()
        _logo_data_uri_cache = f"data:image/png;base64,{encoded}"
    return _logo_data_uri_cache


# Static "Supplier / From" box content - MeritLense's own info never varies
# per-invoice. Tax / VAT ID is still genuinely not finalized (kept here as
# a single place to fill in once it is) - the registered address is final.
SUPPLIER = {
    "name": "MeritLense OÜ",
    "description": "Workforce Readiness Assessment Platform",
    "description_ar": "منصة تقييم جاهزية القوى العاملة",
    "address": "Ruunaoja tn 3, 11415 Tallinn, Estonia",
    "tax_id": None,
    "email": "info@meritlense.com",
}

BANK_DETAILS = {
    "account_holder": "MeritLense OÜ",
    "iban": "BE46 9059 9855 0036",
    "bic_swift": "TRWIBEB1XXX",
    "bank_name": "Wise Europe SA",
    "bank_address": "Rue du Trône 100, 3rd floor, Brussels, 1050, Belgium",
}

# MeritLense OÜ is not currently VAT-registered. While that's true, no
# invoice should represent a transaction as "0% VAT" - that implies a real,
# zero-rated VAT treatment, which is a different legal claim than "VAT does
# not apply because the supplier isn't registered". Once registration
# happens, the applicable rate/treatment must be computed per-transaction
# (customer type/location) - never hard-coded back to a single flag/rate
# here; this constant only governs today's genuinely-uniform not-registered
# state.
SUPPLIER_VAT_REGISTERED = False


class InvoicePdfError(Exception):
    pass


def _invoice_language(invoice):
    profile = getattr(invoice.user, "company_profile", None) or getattr(invoice.user, "individual_profile", None)
    language = getattr(profile, "preferred_language", None) or "EN"
    return "ar" if str(language).upper() == "AR" else "en"


def _is_arabic_text(text):
    return bool(text) and bool(re.search(r"[؀-ۿ]", text))


def _translate_address_to_arabic(address):
    """Company/individual addresses are stored in whatever script the
    profile was filled in with (almost always English/Latin - city and
    country names, street names) - on an Arabic invoice this read as
    English text sitting inside an Arabic document, not a translated one.
    Live-translates via the same TranslationService/Google provider
    already used for Evidence Summary phrases (see
    TranslationService.translate_indicator_phrase) - no caching table here
    since addresses are per-company and generated rarely (once per
    invoice), unlike the unbounded free-form rubric vocabulary that needed
    one. Never raises: falls back to the original address on any failure
    (missing provider config, network error, etc.), same non-blocking
    contract every other translation call in report/certificate
    generation already follows."""
    if not address or _is_arabic_text(address):
        return address
    try:
        from api.translation.services import TranslationService

        result = TranslationService.translate(text=address, source_language="en", target_language="ar")
        return result.get("translated_text") or address
    except Exception:
        return address


def _billing_party_context(invoice):
    """Billing name/address/email for the "Customer / Bill To" box.
    CompanyEmployerProfile/IndividualEmployerProfile are read directly (not
    via CompanyEmployerProfile.company, a separate, optional, nullable
    verified-Company record) - these profiles are the actual data attached
    to Invoice.user. No structured VAT/Tax-ID field exists anywhere in the
    codebase (only an uploaded tax document file, not usable as inline
    text), so tax_id always renders as not-provided."""
    user = invoice.user
    company_profile = getattr(user, "company_profile", None)
    individual_profile = getattr(user, "individual_profile", None)

    if company_profile is not None:
        name = company_profile.company_name or user.get_full_name()
        address_parts = [company_profile.address, company_profile.city, company_profile.country]
    elif individual_profile is not None:
        name = user.get_full_name()
        address_parts = [individual_profile.address]
    else:
        name = user.get_full_name()
        address_parts = []

    address = ", ".join(part for part in address_parts if part) or None
    return {"name": name, "address": address, "tax_id": None, "email": user.email}


def _package_description(price):
    """"MeritLense <Package>[ Monthly Subscription] — <N> Assessment(s)" -
    built from the actual purchased Price, not a generic "MeritLense
    subscription"/raw internal price name. No Full/Screening qualifier -
    evaluation tier is chosen per candidate assessment, not a property of
    the package itself, so the invoice line item doesn't call it out
    either. "Monthly Subscription" only for recurring (B2B) plans, never
    for a one-time purchase - the actual billing period itself is shown
    separately as its own Service Period line (see _line_items_context),
    so it isn't repeated here as a trailing "/ Month"."""
    if price is None:
        return None
    base_name = re.sub(r"\s+package$", "", price.name or "", flags=re.IGNORECASE).strip().title()
    if not base_name:
        return None
    if price.billing_type == "RECURRING":
        base_name = f"{base_name} Monthly Subscription"
    count = price.slot_grant
    if not count:
        return f"MeritLense {base_name}"
    unit = "Assessment" if count == 1 else "Assessments"
    return f"MeritLense {base_name} — {count} {unit}"


def _package_description_for_package_request(package_request):
    """Same "MeritLense <Package>[ Monthly Subscription] — <N>
    Assessment(s)" shape as _package_description, but for the unpaid
    invoice PackageRequestService.approve() creates at approval time -
    before Stripe confirms payment, there is no Subscription/Price row yet
    for the normal path to read from, only the PackageRequest's own
    approved terms."""
    base_name = package_request.get_deal_type_display()
    # "Starter (Per Agreement)" is admin-screen chrome explaining how that
    # tier is priced - not invoice copy.
    base_name = re.sub(r"\s*\([^)]*\)\s*$", "", base_name).strip()
    if not base_name:
        return None
    if package_request.billing_type == PackageRequestBilling.RECURRING:
        base_name = f"{base_name} Monthly Subscription"
    count = package_request.approved_slot_grant
    if not count:
        return f"MeritLense {base_name}"
    unit = "Assessment" if count == 1 else "Assessments"
    return f"MeritLense {base_name} — {count} {unit}"


def _payment_method_label(invoice):
    """"Visa •••• 4242" / "Bank Transfer" for the paid-invoice confirmation
    box - None (line omitted) when no payment method is resolvable, per
    the spec's own "Payment Method, where available" qualifier."""
    payment = invoice.stripe_payment_intent
    method = getattr(payment, "stripe_payment_method", None) if payment else None
    if method is not None:
        if method.method_type == PaymentMethodConstants.CARD and method.card_brand and method.card_last4:
            return f"{method.card_brand.title()} •••• {method.card_last4}"
        return method.get_method_type_display()
    # A PackageRequest-flow invoice (custom B2B deal) never gets a
    # stripe_payment_intent linked, whether paid via the Pay Online link or
    # manually confirmed - its payment method instead lives on the
    # PackageRequest itself (see PackageRequestService._activate).
    package_request = getattr(invoice, "source_package_request", None)
    if package_request is not None and package_request.payment_method:
        return package_request.get_payment_method_display()
    return None


def _invoice_discount(invoice):
    """The customer discount on this invoice, for the PDF: {'amount' (Decimal),
    'name' (the promotion's customer-facing label, may be ''), 'percent'
    (str like '20', or '' for a fixed-amount discount)}, or None.

    Read from the same snapshot the finance report and commission use
    (Invoice.metadata['discount'], else the one-time Payment's metadata),
    so the PDF and the reports always show the same figure."""
    from .discount_services import payment_discount
    from .models import PackageDiscount

    info = (invoice.metadata or {}).get("discount")
    if not info and invoice.stripe_payment_intent_id:
        info = payment_discount(invoice.stripe_payment_intent)
    if not info:
        return None
    try:
        amount = Decimal(str(info.get("discount_amount") or 0)).quantize(Decimal("0.01"))
    except ArithmeticError:
        return None
    if amount <= 0:
        return None
    name = ""
    percent = ""
    discount_id = info.get("package_discount_id")
    if discount_id:
        discount = PackageDiscount.objects.filter(public_id=discount_id).first()
        if discount is not None:
            name = discount.label or ""
            if discount.discount_type == PackageDiscount.PERCENT and discount.percent_off is not None:
                percent = f"{discount.percent_off.normalize():f}"
    if not percent:
        match = re.match(r"^\s*([\d.]+)%", info.get("package_discount") or "")
        if match:
            percent = match.group(1)
    return {"amount": amount, "name": name, "percent": percent}


def _line_items_context(invoice, discount=None):
    """One synthetic line item per invoice - no LineItem model exists.
    VAT is always 0%/0.00, matching MeritLense not charging VAT today -
    the template decides whether to even display a VAT breakdown based on
    SUPPLIER_VAT_REGISTERED, so this stays a neutral, always-correct value
    rather than something the template has to reinterpret.
    Service period is shown only when the linked Subscription actually
    carries a genuine, distinct start/end (its real billing or purchase-
    validity window) - never a same-day issue/due-date fallback, which
    previously produced a misleading "period" of a single repeated date."""
    price = invoice.subscription.stripe_price if (invoice.subscription_id and invoice.subscription) else None
    description = _package_description(price)
    if description is None:
        # The unpaid invoice PackageRequestService.approve() creates at
        # approval time has no Subscription/Price yet (that pair is only
        # created once Stripe confirms payment) - read the actual approved
        # package terms directly from the PackageRequest instead of
        # falling back to a generic label.
        package_request = getattr(invoice, "source_package_request", None)
        if package_request is not None:
            description = _package_description_for_package_request(package_request)
    description = description or "MeritLense subscription"

    show_service_period = False
    period_start = period_end = None
    if invoice.subscription_id and invoice.subscription:
        subscription = invoice.subscription
        if (
            subscription.current_period_start
            and subscription.current_period_end
            and subscription.current_period_start != subscription.current_period_end
        ):
            period_start = subscription.current_period_start
            period_end = subscription.current_period_end
            show_service_period = True
    elif invoice.stripe_payment_intent_id:
        # A B2C one-time purchase has no Subscription at all - show its
        # 12-month validity window (approved B2C policy) instead, reusing
        # the same Service Period row. Only the SLOTS balance carries
        # expires_at meaningfully (POINTS is a separate add-on currency,
        # never shown on the invoice); a pre-policy purchase has
        # expires_at=None and simply shows no period, same as before.
        from api.payments.models import PackageBalance

        balance = PackageBalance.objects.filter(
            source_payment_id=invoice.stripe_payment_intent_id,
            balance_type=PackageBalance.SLOTS,
            expires_at__isnull=False,
        ).first()
        if balance is not None:
            period_start = balance.created_at
            period_end = balance.expires_at
            show_service_period = True

    # The line shows the package's own price; a customer discount is shown
    # as its own row under it (see _build_snapshot), so the customer sees
    # price, discount and amount payable separately.
    net_amount = invoice.amount_due + (discount["amount"] if discount else Decimal("0.00"))
    return [
        {
            "description": description,
            "qty": 1,
            "unit_price": net_amount,
            "net_amount": net_amount,
            "vat_percent": Decimal("0.00"),
            "vat_amount": Decimal("0.00"),
            "show_service_period": show_service_period,
            "period_start": period_start.strftime("%Y-%m-%d") if period_start else "",
            "period_end": period_end.strftime("%Y-%m-%d") if period_end else "",
        }
    ]


def _money(value):
    return f"{Decimal(value):,.2f}"


def _build_snapshot(invoice):
    issue_date = invoice.paid_at or invoice.created_at
    due_date = invoice.due_date or issue_date
    discount = _invoice_discount(invoice)
    line_items = _line_items_context(invoice, discount)
    subtotal = sum((item["net_amount"] for item in line_items), Decimal("0.00"))
    discount_amount = discount["amount"] if discount else Decimal("0.00")
    vat_total = sum((item["vat_amount"] for item in line_items), Decimal("0.00"))
    # The totals-section "VAT (X%)" label must read the rate that was
    # actually applied to these line items, not a literal string baked
    # into the template - otherwise a future non-zero/mixed transaction
    # tax treatment would render next to a stale "0%" label. Only
    # collapses to a single rate when every line item agrees; a future
    # multi-rate invoice (mixed VAT treatments in one invoice) falls back
    # to no percentage in the summary label, since the per-line VAT %
    # column already shows the real breakdown for that case.
    distinct_vat_percents = {item["vat_percent"] for item in line_items}
    vat_rate_label = str(next(iter(distinct_vat_percents))) if len(distinct_vat_percents) == 1 else None
    language = _invoice_language(invoice)
    billing_party = _billing_party_context(invoice)
    if language == "ar":
        # The company/individual's own name is a proper noun (like
        # "MeritLense" itself, never translated on this document) and
        # stays as entered - only the address (city/country/street names)
        # gets translated, since that's descriptive text, not an identity.
        billing_party["address"] = _translate_address_to_arabic(billing_party["address"])
    # Drives whether invoice_ar.html isolates this as an LTR run - only
    # needed when translation didn't happen/failed and the address is
    # still Latin script; real Arabic text must stay in the normal RTL
    # flow, not be forced into an LTR box.
    billing_party["address_is_latin"] = bool(billing_party["address"]) and not _is_arabic_text(billing_party["address"])

    # A PAID invoice must never show payment instructions/bank details -
    # those are actionable only while money is still owed. It shows a
    # confirmation box instead; method/date are individually omitted if
    # not resolvable rather than blocking the PAID status itself.
    is_paid = invoice.amount_remaining <= Decimal("0.00")
    payment_method_label = _payment_method_label(invoice) if is_paid else None
    payment_date = invoice.paid_at.strftime("%Y-%m-%d") if (is_paid and invoice.paid_at) else None
    # A real online-payment link for this specific outstanding balance -
    # only ever meaningful while unpaid; never surfaced once is_paid.
    pay_online_url = invoice.hosted_invoice_url if (not is_paid and invoice.hosted_invoice_url) else None
    if pay_online_url:
        from .short_links import short_url

        pay_online_url = short_url(pay_online_url, purpose="invoice_payment")

    return {
        "language": language,
        "invoice_number": invoice.number or invoice.stripe_invoice_id,
        "issue_date": issue_date.strftime("%Y-%m-%d") if issue_date else "",
        "supply_date": issue_date.strftime("%Y-%m-%d") if issue_date else "",
        "due_date": due_date.strftime("%Y-%m-%d") if due_date else "",
        "payable_by": due_date.strftime("%Y-%m-%d") if due_date else "",
        "currency": invoice.currency.upper(),
        "billing_party": billing_party,
        "is_paid": is_paid,
        "payment_method_label": payment_method_label,
        "payment_date": payment_date,
        "pay_online_url": pay_online_url,
        "vat_registered": SUPPLIER_VAT_REGISTERED,
        "line_items": [
            {
                "description": item["description"],
                "qty": item["qty"],
                "unit_price": _money(item["unit_price"]),
                "net_amount": _money(item["net_amount"]),
                "vat_percent": str(item["vat_percent"]),
                "vat_amount": _money(item["vat_amount"]),
                "show_service_period": item["show_service_period"],
                "period_start": item["period_start"],
                "period_end": item["period_end"],
            }
            for item in line_items
        ],
        "subtotal": _money(subtotal),
        # Customer discount (package promotion). has_discount=False on
        # invoices without one, and on snapshots stored before this field
        # existed, so those render exactly as before.
        "has_discount": discount is not None,
        "discount_amount": _money(discount_amount),
        "discount_name": discount["name"] if discount else "",
        "discount_percent": discount["percent"] if discount else "",
        "net_after_discount": _money(subtotal - discount_amount),
        "vat_total": _money(vat_total),
        "vat_rate_label": vat_rate_label,
        "total": _money(subtotal - discount_amount + vat_total),
        "amount_paid": _money(invoice.amount_paid),
        "amount_due_display": _money(invoice.amount_remaining),
    }


def _render_pdf(snapshot):
    from weasyprint import HTML

    language = snapshot["language"]
    template_name = "payments/invoice_ar.html" if language == "ar" else "payments/invoice.html"
    context = {"invoice": snapshot, "supplier": SUPPLIER, "bank": BANK_DETAILS, "logo_data_uri": _logo_data_uri()}
    if language == "ar":
        context.update(arabic_font_context())
    html_string = render_to_string(template_name, context)
    pdf_bytes = HTML(string=html_string, base_url=str(getattr(settings, "BASE_DIR", ""))).write_pdf()
    return pdf_bytes, hashlib.sha256(pdf_bytes).hexdigest()


def generate_invoice_pdf(invoice):
    """Builds the local bilingual PDF for `invoice` from live data, snapshots
    the exact render context into pdf_render_snapshot, and saves both. Safe
    to call again later (e.g. via the generate_invoice_pdfs management
    command) - each call re-derives a fresh snapshot from current data. Use
    render_existing_invoice_pdf() instead to reproduce a previously issued
    PDF byte-for-byte from what was actually snapshotted."""
    snapshot = _build_snapshot(invoice)
    pdf_bytes, pdf_hash = _render_pdf(snapshot)
    filename = f"{snapshot['invoice_number']}.pdf"
    invoice.pdf_render_snapshot = snapshot
    invoice.pdf_hash = pdf_hash
    invoice.local_pdf_file.save(filename, ContentFile(pdf_bytes), save=False)
    invoice.save(update_fields=["pdf_render_snapshot", "pdf_hash", "local_pdf_file", "updated_at"])
    return invoice


def render_existing_invoice_pdf(invoice):
    """Rebuilds PDF bytes from the STORED snapshot - used by the download
    endpoint when local_pdf_file is missing (e.g. storage was wiped) but a
    snapshot still exists. Mirrors EvaluationReportService.render_existing_pdf."""
    if not invoice.pdf_render_snapshot:
        raise InvoicePdfError(
            "This invoice PDF is unavailable and cannot be rebuilt because its stored snapshot is missing."
        )
    return _render_pdf(invoice.pdf_render_snapshot)
