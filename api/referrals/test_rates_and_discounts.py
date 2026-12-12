"""Separate B2B / B2C commission rates, and customer discounts in the
commission base, statements and finance figures (12 Dec 2026)."""
from decimal import Decimal

from django.core import mail
from django.template.loader import render_to_string
from django.test import TestCase
from rest_framework.test import APITestCase

from api.core.constants import Roles
from api.payments.discount_services import invoice_amounts, stripe_invoice_discount

from .models import Commission, Referral
from .services import ReferralService
from .statements import build_statement, statement_csv
from .tests import make_influencer, make_payment, make_superadmin, make_user, pay_invoice

ADMIN = "/api/v1/referrals/admin"


def refer(influencer, role):
    user = make_user(role=role)
    Referral.objects.create(influencer=influencer, user=user, account_type=role, customer_name=f"Customer {user.id}")
    return user


def discounted_payment(user, list_price, charged, label="Launch offer"):
    payment = make_payment(user, charged)
    payment.metadata = {
        "package_discount": label, "package_discount_id": "x",
        "original_amount": list_price, "discounted_amount": charged,
    }
    payment.save(update_fields=["metadata"])
    return payment


class SeparateRatesTests(TestCase):
    def setUp(self):
        self.influencer = make_influencer(b2b_commission_rate=Decimal("8"), b2c_commission_rate=Decimal("15"))

    def test_each_customer_type_earns_its_own_rate(self):
        company = refer(self.influencer, Roles.B2B)
        person = refer(self.influencer, Roles.B2C)
        pay_invoice(company, "2000.00")
        pay_invoice(person, "100.00")
        b2b = Commission.objects.get(referral__user=company)
        b2c = Commission.objects.get(referral__user=person)
        self.assertEqual((b2b.customer_type, b2b.commission_rate, b2b.amount), ("B2B", Decimal("8"), Decimal("160.00")))
        self.assertEqual((b2c.customer_type, b2c.commission_rate, b2c.amount), ("B2C", Decimal("15"), Decimal("15.00")))

    def test_a_type_the_agreement_does_not_cover_earns_nothing(self):
        self.influencer.b2c_commission_rate = None
        self.influencer.save()
        person = refer(self.influencer, Roles.B2C)
        pay_invoice(person, "100.00")
        self.assertFalse(Commission.objects.filter(referral__user=person).exists())
        # An admin can't attach or move an uncovered customer to it either.
        other = make_user(role=Roles.B2C)
        with self.assertRaisesMessage(ValueError, "does not cover individual (B2C) customers"):
            ReferralService.attach_manually(influencer=self.influencer, user=other, actor=make_superadmin())

    def test_rate_change_is_prospective(self):
        first = refer(self.influencer, Roles.B2C)
        pay_invoice(first, "100.00")
        self.influencer.b2c_commission_rate = Decimal("30")
        self.influencer.save()
        second = refer(self.influencer, Roles.B2C)
        pay_invoice(second, "100.00")
        self.assertEqual(Commission.objects.get(referral__user=first).amount, Decimal("15.00"))
        self.assertEqual(Commission.objects.get(referral__user=second).amount, Decimal("30.00"))

    def test_team_member_account_counts_as_b2b(self):
        self.assertEqual(Referral(account_type=Roles.B2B_TEAM_MEMBER).customer_type, "B2B")
        self.assertEqual(Referral(account_type="").customer_type, "B2C")


class DiscountTests(TestCase):
    def setUp(self):
        self.influencer = make_influencer(b2b_commission_rate=Decimal("10"), b2c_commission_rate=Decimal("10"))

    def test_commission_is_on_the_amount_collected_after_the_discount(self):
        person = refer(self.influencer, Roles.B2C)
        payment = discounted_payment(person, "100.00", "80.00")
        invoice = pay_invoice(person, "80.00", payment=payment)
        commission = Commission.objects.get(referral__user=person)
        self.assertEqual(commission.list_amount, Decimal("100.00"))
        self.assertEqual(commission.discount_amount, Decimal("20.00"))
        self.assertEqual(commission.discount_label, "Launch offer")
        self.assertEqual(commission.purchase_amount, Decimal("80.00"))
        self.assertEqual(commission.amount, Decimal("8.00"))
        # The finance figures for that invoice are the same.
        amounts = invoice_amounts(invoice)
        self.assertEqual(
            (amounts["list_amount"], amounts["discount_amount"], amounts["collected_amount"]),
            (commission.list_amount, commission.discount_amount, commission.purchase_amount),
        )

    def test_statement_shows_price_discount_and_collected(self):
        person = refer(self.influencer, Roles.B2C)
        pay_invoice(person, "80.00", payment=discounted_payment(person, "100.00", "80.00"))
        today = Commission.objects.get().purchased_at.date()
        statement = build_statement(self.influencer, today, today)
        row, line = statement["influencers"][0], statement["lines"][0]
        self.assertEqual((row["list_value"], row["discount_total"], row["total_purchase_value"]), ("100.00", "20.00", "80.00"))
        self.assertEqual((line["list_amount"], line["discount_amount"], line["purchase_amount"]), ("100.00", "20.00", "80.00"))
        self.assertEqual(line["customer_type"], "B2C")
        csv = statement_csv(statement)
        self.assertIn("Customer discounts", csv)
        self.assertIn("Launch offer", csv)

    def test_subscription_invoice_discount_is_read_from_stripe(self):
        info = stripe_invoice_discount({
            "id": "in_1", "subtotal": 200000, "total_discount_amounts": [{"amount": 40000, "discount": "di_1"}],
            "parent": {"subscription_details": {"metadata": {"package_discount": "20% off", "package_discount_id": "p"}}},
        })
        self.assertEqual(info["original_amount"], "2000")
        self.assertEqual(info["discount_amount"], "400")
        self.assertEqual(info["package_discount"], "20% off")
        self.assertIsNone(stripe_invoice_discount({"id": "in_2", "subtotal": 1000, "total_discount_amounts": []}))

        company = refer(self.influencer, Roles.B2B)
        invoice = pay_invoice(company, "1600.00", metadata={"discount": info})
        commission = Commission.objects.get(referral__user=company)
        self.assertEqual((commission.list_amount, commission.discount_amount, commission.amount),
                         (Decimal("2000.00"), Decimal("400.00"), Decimal("160.00")))
        self.assertEqual(invoice_amounts(invoice)["list_amount"], Decimal("2000.00"))

    def test_no_discount_means_list_equals_collected(self):
        person = refer(self.influencer, Roles.B2C)
        pay_invoice(person, "60.00")
        commission = Commission.objects.get()
        self.assertEqual((commission.list_amount, commission.discount_amount), (Decimal("60.00"), Decimal("0.00")))


class AdminRatesApiTests(APITestCase):
    def setUp(self):
        self.client.force_authenticate(make_superadmin())

    def test_create_with_one_type_and_require_at_least_one(self):
        with self.captureOnCommitCallbacks(execute=True):
            created = self.client.post(f"{ADMIN}/influencers", {
                "name": "B2B Only", "email": "b2b@creator.test", "b2b_commission_rate": "7.5",
            }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["coverage"], "B2B")
        self.assertEqual(created.data["rates_display"], "B2B 7.5% (B2C not covered)")
        invite = next(m for m in mail.outbox if "registration" in m.subject.lower())
        self.assertIn("7.5% for company (B2B) customers", invite.body)
        self.assertNotIn("individual (B2C)", invite.body)

        neither = self.client.post(f"{ADMIN}/influencers", {"name": "None", "email": "none@creator.test"}, format="json")
        self.assertEqual(neither.status_code, 400)
        self.assertIn("b2b_commission_rate", neither.data)

    def test_rate_change_of_a_live_influencer_is_emailed_and_audited(self):
        influencer = make_influencer(b2b_commission_rate=Decimal("10"), b2c_commission_rate=Decimal("10"))
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(f"{ADMIN}/influencers/{influencer.public_id}",
                                         {"b2c_commission_rate": None}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["coverage"], "B2B")
        to_influencer = [m for m in mail.outbox if influencer.email in m.to]
        self.assertEqual(len(to_influencer), 1)
        self.assertIn("B2B 10% · B2C 10%", to_influencer[0].body)
        self.assertIn("B2B 10% (B2C not covered)", to_influencer[0].body)

    def test_referral_list_flags_uncovered_customers(self):
        influencer = make_influencer(b2b_commission_rate=Decimal("10"), b2c_commission_rate=None)
        refer(influencer, Roles.B2C)
        rows = self.client.get(f"{ADMIN}/referrals").data
        rows = rows["results"] if isinstance(rows, dict) else rows
        self.assertEqual((rows[0]["customer_type"], rows[0]["covered"]), ("B2C", False))


class FinanceReportTests(APITestCase):
    """MeritLense's own invoice figures agree with the influencer statement."""

    def test_admin_invoices_and_csv_show_discount_collected_and_commission(self):
        influencer = make_influencer(b2b_commission_rate=Decimal("10"), b2c_commission_rate=Decimal("10"))
        person = refer(influencer, Roles.B2C)
        invoice = pay_invoice(person, "80.00", payment=discounted_payment(person, "100.00", "80.00"))
        pay_invoice(make_user(role=Roles.B2C), "60.00")  # not referred, no discount
        self.client.force_authenticate(make_superadmin())

        rows = self.client.get("/api/v1/payments/admin/invoices").data
        rows = rows["results"] if isinstance(rows, dict) else rows
        row = next(r for r in rows if r["id"] == str(invoice.public_id))
        self.assertEqual((row["list_amount"], row["discount_amount"], row["collected_amount"]),
                         ("100.00", "20.00", "80.00"))
        self.assertEqual(row["discount_label"], "Launch offer")
        self.assertEqual(row["referral_commission"]["amount"], "8.00")
        self.assertEqual(row["referral_commission"]["influencer_code"], influencer.code)

        today = invoice.paid_at.date().isoformat()
        response = self.client.get(f"/api/v1/payments/admin/invoices/finance-report?paid_from={today}&paid_to={today}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"finance-report-{today}_{today}.csv", response["Content-Disposition"])
        lines = response.content.decode().strip().splitlines()
        self.assertEqual(len(lines), 4)  # header, two invoices, total
        self.assertIn("100.00,20.00,Launch offer,80.00,0.00," + influencer.code, response.content.decode())
        self.assertTrue(lines[-1].startswith("Total,"))
        self.assertIn(",160.00,20.00,,140.00,0.00,,,,8.00,", lines[-1])


class AgreementWordingTests(TestCase):
    def _render(self, terms):
        return render_to_string("referrals/influencer_agreement.html", {"t": terms, "pdf": False})

    def test_v11_states_coverage_rates_and_the_discount_rule(self):
        html = self._render({"coverage": "B2B", "b2b_commission_rate": "8", "b2c_commission_rate": None,
                             "commission_rates": "B2B 8% (B2C not covered)", "reference": "ML-INF-X"})
        self.assertIn("Company (B2B) customers only", html)
        self.assertIn("B2C Commission Rate: <span class=\"fill\">Not covered", html)
        self.assertIn("after any discount, promotion or price reduction", html)

    def test_v10_agreements_still_read_as_signed(self):
        html = self._render({"commission_rate": "10", "reference": "ML-INF-OLD"})
        self.assertIn("Commission Rate: <span class=\"fill\">10%", html)
        self.assertNotIn("Agreement Covers", html)
