from datetime import timedelta
from decimal import Decimal

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from api.accounts.models import TeamMemberProfile, User
from api.audit.models import AuditLog
from api.core.constants import AuditLogAction, JobRoles, Languages, Nationalities, Roles
from api.payments.models import Customer, Invoice, Payment
from api.payments.tests import _link_company_profile, make_company

from .models import Commission, Influencer, Payout, Referral
from .services import CommissionService, PayoutService, ReferralService

_seq = {"n": 0}


def _next():
    _seq["n"] += 1
    return _seq["n"]


def make_user(role=Roles.B2C, email=None, **extra):
    n = _next()
    return User.objects.create_user(
        email=email or f"user{n}@example.com", password="Password123!", first_name="Cust", last_name=f"{n}",
        role=role, is_verified=True, **extra,
    )


def make_superadmin():
    return make_user(role=Roles.SUPERADMIN, is_staff=True)


def make_influencer(**overrides):
    n = _next()
    data = dict(
        name=f"Sara {n}", email=f"sara{n}@influencer.test", code=f"SARA{n}",
        b2b_commission_rate=Decimal("10.00"), b2c_commission_rate=Decimal("10.00"),
        onboarding_status=Influencer.ACTIVE,
    )
    data.update(overrides)
    return Influencer.objects.create(**data)


def pay_invoice(user, amount="100.00", paid_at=None, payment=None, **extra):
    customer, _ = Customer.objects.get_or_create(user=user, defaults={"stripe_customer_id": f"cus_{user.id}", "email": user.email})
    n = _next()
    return Invoice.objects.create(
        user=user, customer=customer, stripe_invoice_id=f"in_{n}", number=f"ML-{n}", status="PAID",
        amount_due=Decimal(amount), amount_paid=Decimal(amount), amount_remaining=Decimal("0"),
        currency="eur", paid_at=paid_at or timezone.now(), stripe_payment_intent=payment, **extra,
    )


def make_payment(user, amount="100.00"):
    customer, _ = Customer.objects.get_or_create(user=user, defaults={"stripe_customer_id": f"cus_{user.id}", "email": user.email})
    n = _next()
    return Payment.objects.create(
        user=user, customer=customer, stripe_payment_intent_id=f"pi_{n}", amount=Decimal(amount), currency="eur",
        status="SUCCEEDED", paid_at=timezone.now(),
    )


class RegistrationReferralTests(APITestCase):
    def setUp(self):
        self.superadmin = make_superadmin()
        self.influencer = make_influencer(code="SARA25")

    def _register(self, email, code):
        payload = {
            "email": email, "first_name": "New", "last_name": "Customer", "password": "Password123!",
            "confirm_password": "Password123!", "terms_accepted": True, "passport_id": f"REF-{_next()}",
            "job_role": JobRoles.SOFTWARE_ENGINEER, "nationality": Nationalities.US,
            "preferred_language": Languages.ENGLISH, "phone_number": f"+1555{_next():07d}",
        }
        if code is not None:
            payload["referral_code"] = code
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post("/api/v1/auth/register/b2c", payload, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        return User.objects.get(email=email)

    def test_registration_through_a_link_is_linked_and_admins_are_told(self):
        mail.outbox.clear()
        user = self._register("referred@example.com", "sara25")  # case-insensitive
        referral = Referral.objects.get(user=user)
        self.assertEqual(referral.influencer, self.influencer)
        self.assertEqual(referral.source, Referral.SOURCE_LINK)
        self.assertEqual(referral.account_type, Roles.B2C)
        subjects = [m.subject for m in mail.outbox if self.superadmin.email in m.to]
        self.assertTrue(any("New referred registration" in s for s in subjects), subjects)

    def test_unknown_or_paused_codes_never_block_registration(self):
        self.assertFalse(Referral.objects.filter(user=self._register("nocode@example.com", "NOPE")).exists())
        self.influencer.is_active = False
        self.influencer.save()
        self.assertFalse(Referral.objects.filter(user=self._register("paused@example.com", "SARA25")).exists())
        self.assertFalse(Referral.objects.filter(user=self._register("plain@example.com", None)).exists())

    def test_influencer_cannot_refer_themselves(self):
        user = self._register(self.influencer.email, "SARA25")
        self.assertFalse(Referral.objects.filter(user=user).exists())


class CommissionRuleTests(TestCase):
    def setUp(self):
        self.superadmin = make_superadmin()
        self.influencer = make_influencer(b2b_commission_rate=Decimal("12.50"), b2c_commission_rate=Decimal("12.50"))
        self.customer = make_user()
        self.referral = Referral.objects.create(influencer=self.influencer, user=self.customer, customer_name="Cust")

    def test_first_paid_invoice_creates_one_commission_with_a_hold(self):
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            invoice = pay_invoice(self.customer, "80.00")
        commission = Commission.objects.get(referral=self.referral)
        self.assertEqual(commission.invoice, invoice)
        self.assertEqual(commission.purchase_amount, Decimal("80.00"))
        self.assertEqual(commission.commission_rate, Decimal("12.50"))
        self.assertEqual(commission.amount, Decimal("10.00"))
        self.assertEqual(commission.payable_at, invoice.paid_at + timedelta(days=14))
        self.assertEqual(commission.effective_status, Commission.PENDING)
        self.assertTrue(any("First purchase" in m.subject for m in mail.outbox))

        # Later purchases and a later rate change earn nothing / change nothing.
        self.influencer.b2b_commission_rate = Decimal("50.00")
        self.influencer.b2c_commission_rate = Decimal("50.00")
        self.influencer.save()
        pay_invoice(self.customer, "500.00")
        self.assertEqual(Commission.objects.count(), 1)
        commission.refresh_from_db()
        self.assertEqual(commission.amount, Decimal("10.00"))

    def test_unpaid_or_free_invoices_do_not_count(self):
        pay_invoice(self.customer, "0.00")
        open_invoice = pay_invoice(self.customer, "40.00")
        Invoice.objects.filter(pk=open_invoice.pk).update(status="OPEN")
        Commission.objects.all().delete()
        CommissionService.evaluate_account(self.customer)
        self.assertFalse(Commission.objects.exists())

    def test_unreferred_customers_earn_nothing(self):
        pay_invoice(make_user(), "99.00")
        self.assertFalse(Commission.objects.exists())

    def test_package_request_invoice_flipped_to_paid_counts(self):
        customer, _ = Customer.objects.get_or_create(user=self.customer, defaults={"stripe_customer_id": "cus_x", "email": self.customer.email})
        invoice = Invoice.objects.create(
            user=self.customer, customer=customer, stripe_invoice_id="pkgreq_x", number="ML-PKG", status="OPEN",
            amount_due=Decimal("1000.00"), amount_paid=Decimal("0"), amount_remaining=Decimal("1000.00"), currency="eur",
        )
        self.assertFalse(Commission.objects.exists())
        invoice.status = "PAID"
        invoice.amount_paid = invoice.amount_due
        invoice.paid_at = timezone.now()
        invoice.save(update_fields=["status", "amount_paid", "paid_at", "updated_at"])
        self.assertEqual(Commission.objects.get().amount, Decimal("125.00"))

    def test_team_member_purchase_is_the_companys_first_purchase(self):
        owner = make_user(role=Roles.B2B)
        company = make_company(owner)
        _link_company_profile(owner, company)
        Referral.objects.create(influencer=self.influencer, user=owner, customer_name=company.name)
        member = make_user(role=Roles.B2B_TEAM_MEMBER)
        TeamMemberProfile.objects.create(user=member, company=company)
        pay_invoice(member, "200.00")
        commission = Commission.objects.get(referral__user=owner)
        self.assertEqual(commission.amount, Decimal("25.00"))

    def test_refund_cancels_unpaid_commission(self):
        payment = make_payment(self.customer)
        pay_invoice(self.customer, "100.00", payment=payment)
        payment.status = "REFUNDED"
        payment.refunded_at = timezone.now()
        payment.save(update_fields=["status", "refunded_at", "updated_at"])
        commission = Commission.objects.get()
        self.assertEqual(commission.status, Commission.CANCELLED)
        self.assertIn(payment.stripe_payment_intent_id, commission.status_reason)

    def test_refund_after_payout_is_flagged_to_recover(self):
        payment = make_payment(self.customer)
        pay_invoice(self.customer, "100.00", paid_at=timezone.now() - timedelta(days=20), payment=payment)
        commission = Commission.objects.get()
        PayoutService.record(
            influencer=self.influencer, commissions=[commission], paid_on=timezone.localdate(), method=Payout.METHOD_BANK_TRANSFER,
            reference="TX-1", note="", actor=self.superadmin,
        )
        payment.status = "REFUNDED"
        payment.save()
        commission.refresh_from_db()
        self.assertEqual(commission.status, Commission.TO_RECOVER)
        CommissionService.mark_recovered(commission, actor=self.superadmin, note="Deducted from next payout")
        self.assertEqual(commission.status, Commission.RECOVERED)

    def test_manual_attach_after_a_purchase_credits_the_first_purchase(self):
        late = make_user()
        first = pay_invoice(late, "60.00", paid_at=timezone.now() - timedelta(days=3))
        pay_invoice(late, "300.00")
        referral = ReferralService.attach_manually(influencer=self.influencer, user=late, actor=self.superadmin, note="Forgot link")
        commission = referral.commission
        self.assertEqual(commission.invoice, first)
        self.assertEqual(commission.amount, Decimal("7.50"))
        self.assertTrue(AuditLog.objects.filter(action=AuditLogAction.REFERRAL_ATTACHED).exists())
        with self.assertRaises(ValueError):
            ReferralService.attach_manually(influencer=self.influencer, user=late, actor=self.superadmin)


class PayoutTests(TestCase):
    def setUp(self):
        self.superadmin = make_superadmin()
        self.influencer = make_influencer()
        self.customer = make_user()
        Referral.objects.create(influencer=self.influencer, user=self.customer, customer_name="Cust")

    def test_commission_in_its_hold_cannot_be_paid(self):
        pay_invoice(self.customer, "100.00")
        with self.assertRaisesMessage(ValueError, "hold period"):
            PayoutService.record(
                influencer=self.influencer, commissions=[Commission.objects.get()], paid_on=timezone.localdate(),
                method=Payout.METHOD_BANK_TRANSFER, reference="", note="", actor=self.superadmin,
            )

    @override_settings(REFERRAL_COMMISSION_HOLD_DAYS=0)
    def test_payout_marks_commissions_paid_once(self):
        pay_invoice(self.customer, "100.00")
        commission = Commission.objects.get()
        payout = PayoutService.record(
            influencer=self.influencer, commissions=[commission], paid_on=timezone.localdate(),
            method=Payout.METHOD_BANK_TRANSFER, reference="BANK-42", note="", actor=self.superadmin,
        )
        commission.refresh_from_db()
        self.assertEqual(commission.status, Commission.PAID)
        self.assertEqual(payout.amount, Decimal("10.00"))
        with self.assertRaises(ValueError):
            PayoutService.record(
                influencer=self.influencer, commissions=[commission], paid_on=timezone.localdate(),
                method=Payout.METHOD_BANK_TRANSFER, reference="again", note="", actor=self.superadmin,
            )


class AdminApiTests(APITestCase):
    def setUp(self):
        self.superadmin = make_superadmin()
        self.client.force_authenticate(self.superadmin)

    def test_only_superadmins_can_use_the_referral_admin(self):
        self.client.force_authenticate(make_user(role=Roles.ADMIN))
        self.assertEqual(self.client.get("/api/v1/referrals/admin/influencers").status_code, 403)
        self.client.force_authenticate(make_user(role=Roles.B2B))
        self.assertEqual(self.client.get("/api/v1/referrals/admin/statement").status_code, 403)

    def test_create_influencer_with_a_generated_code_link_and_qr(self):
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/v1/referrals/admin/influencers",
                {"name": "Omar Khalid", "email": "Omar@Influencer.test", "b2b_commission_rate": "15", "b2c_commission_rate": "15", "is_active": True},
                format="json",
            )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertRegex(response.data["code"], r"^OMAR\d{2}$")
        self.assertTrue(response.data["referral_url"].endswith(f"?ref={response.data['code']}"))
        self.assertEqual(response.data["email"], "omar@influencer.test")
        self.assertTrue(AuditLog.objects.filter(action=AuditLogAction.INFLUENCER_SAVED).exists())
        # A new influencer is an invitation: link and QR stay off until onboarding completes.
        self.assertEqual(response.data["onboarding_status"], Influencer.INVITED)
        self.assertFalse(response.data["is_active"])
        self.assertTrue(any("omar@influencer.test" in m.to for m in mail.outbox))
        blocked = self.client.get(f"/api/v1/referrals/admin/influencers/{response.data['id']}/qr")
        self.assertEqual(blocked.status_code, 409)
        Influencer.objects.filter(public_id=response.data["id"]).update(onboarding_status=Influencer.ACTIVE, is_active=True)

        qr = self.client.get(f"/api/v1/referrals/admin/influencers/{response.data['id']}/qr")
        self.assertEqual(qr.status_code, 200)
        self.assertEqual(qr["Content-Type"], "image/png")
        self.assertTrue(qr.content.startswith(b"\x89PNG"))

        duplicate = self.client.post(
            "/api/v1/referrals/admin/influencers",
            {"name": "Other", "email": "other@influencer.test", "b2c_commission_rate": "5", "code": response.data["code"].lower()},
            format="json",
        )
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("code", duplicate.data)

        bad_rate = self.client.post(
            "/api/v1/referrals/admin/influencers",
            {"name": "Rate", "email": "rate@influencer.test", "b2b_commission_rate": "120"}, format="json",
        )
        self.assertEqual(bad_rate.status_code, 400)

    @override_settings(REFERRAL_COMMISSION_HOLD_DAYS=0)
    def test_statement_and_payout_flow(self):
        influencer = make_influencer(b2b_commission_rate=Decimal("10"), b2c_commission_rate=Decimal("10"))
        buyer, browser = make_user(), make_user()
        Referral.objects.create(influencer=influencer, user=buyer, customer_name="Buyer Co")
        Referral.objects.create(influencer=influencer, user=browser, customer_name="Browser")
        pay_invoice(buyer, "250.00")
        commission = Commission.objects.get()

        listed = self.client.get(f"/api/v1/referrals/admin/commissions?influencer={influencer.public_id}&status=payable")
        self.assertEqual(listed.status_code, 200)
        items = listed.data["results"] if isinstance(listed.data, dict) else listed.data
        self.assertEqual([c["id"] for c in items], [str(commission.public_id)])

        statement = self.client.get(f"/api/v1/referrals/admin/statement?influencer={influencer.public_id}").data
        row = statement["influencers"][0]
        self.assertEqual(row["referred_registrations"], 2)
        self.assertEqual(row["purchasing_customers"], 1)
        self.assertEqual(Decimal(row["total_purchase_value"]), Decimal("250.00"))
        self.assertEqual(Decimal(row["commission_earned"]), Decimal("25.00"))
        self.assertEqual(Decimal(row["commission_paid"]), Decimal("0"))
        self.assertEqual(Decimal(row["outstanding"]), Decimal("25.00"))

        paid = self.client.post(
            "/api/v1/referrals/admin/payouts",
            {"influencer": str(influencer.public_id), "commission_ids": [str(commission.public_id)],
             "paid_on": timezone.localdate().isoformat(), "method": "BANK_TRANSFER", "reference": "TX-77"},
            format="json",
        )
        self.assertEqual(paid.status_code, 201, paid.data)
        row = self.client.get(f"/api/v1/referrals/admin/statement?influencer={influencer.public_id}").data["influencers"][0]
        self.assertEqual(Decimal(row["commission_paid"]), Decimal("25.00"))
        self.assertEqual(Decimal(row["outstanding"]), Decimal("0"))

        csv_response = self.client.get("/api/v1/referrals/admin/statement?export=csv")
        self.assertEqual(csv_response.status_code, 200)
        body = csv_response.content.decode("utf-8-sig")
        self.assertIn("Buyer Co", body)
        self.assertIn("TX-77", body)

        pdf = self.client.get(f"/api/v1/referrals/admin/statement?influencer={influencer.public_id}&export=pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b"%PDF"))

    def test_manual_referral_and_reassign_via_api(self):
        first, second = make_influencer(), make_influencer()
        customer = make_user()
        created = self.client.post(
            "/api/v1/referrals/admin/referrals",
            {"influencer": str(first.public_id), "customer_email": customer.email.upper(), "note": "Forgot the link"},
            format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["source"], Referral.SOURCE_MANUAL)
        moved = self.client.post(
            f"/api/v1/referrals/admin/referrals/{created.data['id']}/reassign",
            {"influencer": str(second.public_id)}, format="json",
        )
        self.assertEqual(moved.status_code, 200, moved.data)
        self.assertEqual(moved.data["influencer_code"], second.code)
        missing = self.client.post(
            "/api/v1/referrals/admin/referrals",
            {"influencer": str(first.public_id), "customer_email": "nobody@example.com"}, format="json",
        )
        self.assertEqual(missing.status_code, 400)
