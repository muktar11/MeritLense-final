"""The customer discount must be shown clearly on the invoice PDF: package
price, discount (with its name and %), and the amount actually payable
(manager request, 14 Dec 2026)."""
from decimal import Decimal

from django.template.loader import render_to_string
from django.test import TestCase

from api.accounts.models import User
from api.core.constants import Roles
from api.core.pdf_fonts import arabic_font_context
from api.payments.invoice_services import SUPPLIER, _build_snapshot, _logo_data_uri, _render_pdf
from api.payments.models import Customer, Invoice
from api.payments.tests_package_discounts import make_discount, make_price


def _html(snapshot, arabic=False):
    context = {"invoice": snapshot, "supplier": SUPPLIER, "bank": {}, "logo_data_uri": _logo_data_uri()}
    if arabic:
        context.update(arabic_font_context())
    return render_to_string("payments/invoice_ar.html" if arabic else "payments/invoice.html", context)


class InvoiceDiscountPdfTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="invoice-discount@example.com", password="Password123!",
            first_name="Disc", last_name="Ount", role=Roles.B2C, is_verified=True,
        )
        self.customer = Customer.objects.create(user=self.user, stripe_customer_id="cus_inv_disc")
        self.discount = make_discount(make_price())  # Launch offer, 25% off

    def _invoice(self, metadata=None, amount=Decimal("150.00"), number="INV-DISC-1"):
        return Invoice.objects.create(
            user=self.user, customer=self.customer, stripe_invoice_id=f"in_{number}",
            number=number, status="PAID", amount_due=amount, amount_paid=amount,
            amount_remaining=Decimal("0.00"), currency="eur", metadata=metadata or {},
        )

    def _discounted(self):
        return self._invoice(metadata={"discount": {
            "original_amount": "200.00", "discount_amount": "50.00",
            "package_discount": "25% off", "package_discount_id": str(self.discount.public_id),
        }})

    def test_snapshot_shows_price_discount_and_payable_amount(self):
        snapshot = _build_snapshot(self._discounted())

        self.assertTrue(snapshot["has_discount"])
        self.assertEqual(snapshot["line_items"][0]["unit_price"], "200.00")
        self.assertEqual(snapshot["subtotal"], "200.00")
        self.assertEqual(snapshot["discount_amount"], "50.00")
        self.assertEqual(snapshot["discount_name"], "Launch offer")
        self.assertEqual(snapshot["discount_percent"], "25")
        self.assertEqual(snapshot["net_after_discount"], "150.00")
        self.assertEqual(snapshot["total"], "150.00")
        self.assertEqual(snapshot["amount_paid"], "150.00")
        self.assertEqual(snapshot["amount_due_display"], "0.00")

    def test_english_pdf_lists_the_discount(self):
        html = _html(_build_snapshot(self._discounted()))

        self.assertIn("Package price", html)
        self.assertIn("Discount (Launch offer, 25%)", html)
        self.assertIn("&minus;&euro;50.00", html)
        self.assertIn("Subtotal after discount (net)", html)

    def test_arabic_pdf_lists_the_discount(self):
        snapshot = _build_snapshot(self._discounted())
        html = _html(snapshot, arabic=True)

        self.assertIn("سعر الباقة", html)
        self.assertIn("الخصم (Launch offer", html)
        self.assertIn("المجموع بعد الخصم", html)
        self.assertIn("&minus;&euro;50.00", html)

    def test_discount_without_a_stored_promotion_still_shows_amount_and_percent(self):
        invoice = self._invoice(metadata={"discount": {
            "original_amount": "200.00", "discount_amount": "20.00",
            "package_discount": "10% off", "package_discount_id": "",
        }}, amount=Decimal("180.00"), number="INV-DISC-2")
        snapshot = _build_snapshot(invoice)

        self.assertEqual(snapshot["discount_name"], "")
        self.assertEqual(snapshot["discount_percent"], "10")
        self.assertEqual(snapshot["subtotal"], "200.00")
        self.assertEqual(snapshot["total"], "180.00")
        self.assertIn("Discount (10%)", _html(snapshot))

    def test_invoice_without_discount_is_unchanged(self):
        snapshot = _build_snapshot(self._invoice(number="INV-DISC-3"))
        html = _html(snapshot)

        self.assertFalse(snapshot["has_discount"])
        self.assertEqual(snapshot["subtotal"], "150.00")
        self.assertEqual(snapshot["total"], "150.00")
        self.assertIn("Subtotal (net)", html)
        self.assertNotIn("Package price", html)
        self.assertNotIn("Discount", html)

    def test_snapshot_stored_before_this_change_still_renders(self):
        snapshot = _build_snapshot(self._invoice(number="INV-DISC-4"))
        for key in ("has_discount", "discount_amount", "discount_name", "discount_percent", "net_after_discount"):
            snapshot.pop(key)

        self.assertIn("Subtotal (net)", _html(snapshot))
        self.assertIn("المجموع قبل الضريبة", _html(snapshot, arabic=True))

    def test_pdf_renders(self):
        pdf, digest = _render_pdf(_build_snapshot(self._discounted()))
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertEqual(len(digest), 64)
