"""Time-limited package discounts set by the SuperAdmin (PackageDiscount)."""
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APITestCase

from api.accounts.models import User
from api.core.constants import Roles
from api.payments.models import Customer, PackageDiscount, Payment, Price, Promotion, PromotionChange
from api.payments.services import StripeService


def make_price(**overrides):
    defaults = dict(
        name="Growth Package",
        stripe_price_id=f"price_{timezone.now().timestamp()}",
        stripe_product_id="prod_growth",
        target_user_type="BOTH",
        unit_amount=Decimal("200.00"),
        currency="eur",
        interval="MONTHLY",
        interval_count=1,
        billing_type="RECURRING",
    )
    defaults.update(overrides)
    return Price.objects.create(**defaults)


def make_discount(price, **overrides):
    now = timezone.now()
    defaults = dict(
        price=price,
        label="Launch offer",
        discount_type=PackageDiscount.PERCENT,
        percent_off=Decimal("25"),
        starts_at=now - timedelta(days=1),
        ends_at=now + timedelta(days=6),
    )
    defaults.update(overrides)
    discount = PackageDiscount(**defaults)
    discount.full_clean()
    discount.save()
    return discount


class PackageDiscountRuleTests(TestCase):
    def setUp(self):
        self.price = make_price()

    def test_percent_and_fixed_amount_are_applied_to_the_cent(self):
        percent = PackageDiscount(price=self.price, discount_type=PackageDiscount.PERCENT, percent_off=Decimal("12.5"))
        fixed = PackageDiscount(price=self.price, discount_type=PackageDiscount.AMOUNT, amount_off=Decimal("49.99"))
        self.assertEqual(percent.apply(Decimal("199.99")), Decimal("174.99"))
        self.assertEqual(fixed.apply(Decimal("200.00")), Decimal("150.01"))

    def test_only_the_discount_inside_its_window_and_switched_on_is_active(self):
        now = timezone.now()
        make_discount(self.price, starts_at=now + timedelta(days=10), ends_at=now + timedelta(days=12))
        self.assertIsNone(self.price.get_active_discount())

        running = make_discount(self.price)
        self.assertEqual(self.price.get_active_discount(), running)
        self.assertIsNone(self.price.get_active_discount(at=running.ends_at))

        running.is_active = False
        running.save()
        self.assertIsNone(self.price.get_active_discount())

    def test_discounted_price_cannot_drop_below_the_card_minimum(self):
        with self.assertRaises(ValidationError):
            make_discount(self.price, discount_type=PackageDiscount.AMOUNT, amount_off=Decimal("199.60"), percent_off=None)

    def test_percent_must_be_above_0_and_below_100(self):
        for value in ("0", "100", "-5"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                make_discount(self.price, percent_off=Decimal(value))

    def test_end_must_follow_start(self):
        now = timezone.now()
        with self.assertRaises(ValidationError):
            make_discount(self.price, starts_at=now, ends_at=now)

    def test_two_active_discounts_on_one_package_cannot_overlap(self):
        first = make_discount(self.price)
        with self.assertRaises(ValidationError):
            make_discount(self.price, starts_at=first.ends_at - timedelta(hours=1), ends_at=first.ends_at + timedelta(days=3))
        # Back to back is fine, and so is another package.
        make_discount(self.price, starts_at=first.ends_at, ends_at=first.ends_at + timedelta(days=3))
        make_discount(make_price(name="Other", stripe_price_id="price_other"))


class DiscountedPurchaseTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="discount-buyer@example.com", password="Password123!",
            first_name="Disc", last_name="Buyer", role=Roles.B2C, is_verified=True,
        )
        self.customer = Customer.objects.create(user=self.user, stripe_customer_id="cus_disc", email=self.user.email)
        self.one_time = make_price(
            name="Single Assessment", stripe_price_id="price_one", stripe_product_id="prod_one",
            billing_type="ONE_TIME", unit_amount=Decimal("80.00"),
        )
        self.recurring = make_price()
        self.service = StripeService()
        patcher = patch.object(StripeService, "get_or_create_customer", return_value=self.customer)
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch("api.payments.services.stripe.PaymentIntent.create")
    def test_one_time_purchase_is_charged_the_discounted_amount(self, create_intent):
        discount = make_discount(self.one_time, discount_type=PackageDiscount.AMOUNT, amount_off=Decimal("30"), percent_off=None)
        create_intent.return_value = SimpleNamespace(id="pi_disc", client_secret="secret")

        self.service.create_payment_intent(self.user, price_id=str(self.one_time.public_id))

        kwargs = create_intent.call_args.kwargs
        self.assertEqual(kwargs["amount"], 5000)
        self.assertEqual(kwargs["metadata"]["package_discount_id"], str(discount.public_id))
        self.assertEqual(kwargs["metadata"]["original_amount"], "80.00")
        payment = Payment.objects.get(stripe_payment_intent_id="pi_disc")
        self.assertEqual(payment.amount, Decimal("50.00"))
        self.assertEqual(payment.metadata["discounted_amount"], "50.00")

    @patch("api.payments.services.stripe.PaymentIntent.create")
    def test_full_price_outside_the_discount_window(self, create_intent):
        now = timezone.now()
        make_discount(self.one_time, starts_at=now - timedelta(days=5), ends_at=now - timedelta(days=1))
        create_intent.return_value = SimpleNamespace(id="pi_full", client_secret="secret")

        self.service.create_payment_intent(self.user, price_id=str(self.one_time.public_id))

        self.assertEqual(create_intent.call_args.kwargs["amount"], 8000)
        self.assertNotIn("package_discount_id", create_intent.call_args.kwargs["metadata"])

    @patch("api.payments.services.stripe.Subscription.create")
    @patch("api.payments.discount_services.stripe.Coupon.create")
    def test_recurring_purchase_gets_a_first_invoice_only_coupon_reused_across_buyers(self, create_coupon, create_sub):
        discount = make_discount(self.recurring)
        create_coupon.return_value = SimpleNamespace(id="coupon_launch")
        create_sub.return_value = SimpleNamespace(
            id="sub_disc", status="active", metadata={}, latest_invoice=None, trial_start=None, trial_end=None,
        )

        self.service.create_subscription(self.user, str(self.recurring.public_id))

        coupon_kwargs = create_coupon.call_args.kwargs
        self.assertEqual(coupon_kwargs["duration"], "once")
        self.assertEqual(coupon_kwargs["percent_off"], 25.0)
        self.assertEqual(coupon_kwargs["applies_to"], {"products": ["prod_growth"]})
        self.assertEqual(coupon_kwargs["redeem_by"], int(discount.ends_at.timestamp()))
        sub_kwargs = create_sub.call_args.kwargs
        self.assertEqual(sub_kwargs["discounts"], [{"coupon": "coupon_launch"}])
        self.assertEqual(sub_kwargs["metadata"]["discounted_amount"], "150.00")

        create_sub.return_value = SimpleNamespace(
            id="sub_disc_2", status="active", metadata={}, latest_invoice=None, trial_start=None, trial_end=None,
        )
        self.service.create_subscription(self.user, str(self.recurring.public_id))
        create_coupon.assert_called_once()
        discount.refresh_from_db()
        self.assertEqual(discount.stripe_coupon_id, "coupon_launch")

    @patch("api.payments.services.stripe.Subscription.create")
    @patch("api.payments.discount_services.stripe.Coupon.create")
    def test_recurring_purchase_without_a_discount_has_no_coupon(self, create_coupon, create_sub):
        create_sub.return_value = SimpleNamespace(
            id="sub_plain", status="active", metadata={}, latest_invoice=None, trial_start=None, trial_end=None,
        )
        self.service.create_subscription(self.user, str(self.recurring.public_id))
        create_coupon.assert_not_called()
        self.assertNotIn("discounts", create_sub.call_args.kwargs)


class AdminPackageDiscountEndpointTests(APITestCase):
    URL = "/api/v1/payments/admin/package-discounts"

    def setUp(self):
        self.superadmin = User.objects.create_user(
            email="discount-superadmin@example.com", password="Password123!",
            first_name="Disc", last_name="Super", role=Roles.SUPERADMIN, is_verified=True, is_staff=True,
        )
        self.client.force_authenticate(self.superadmin)
        self.price = make_price()
        now = timezone.now()
        self.window = {
            "starts_at": (now - timedelta(hours=1)).isoformat(),
            "ends_at": (now + timedelta(days=7)).isoformat(),
        }

    def test_superadmin_creates_a_discount_and_the_customer_price_list_shows_it(self):
        response = self.client.post(self.URL, {
            "price": str(self.price.public_id), "label": "Launch offer",
            "discount_type": "PERCENT", "percent_off": "20", **self.window,
        }, format="json")

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["discounted_amount"], "160.00")
        self.assertEqual(response.data["status"], "RUNNING")
        discount = PackageDiscount.objects.get(public_id=response.data["id"])
        self.assertEqual(discount.created_by, self.superadmin)

        self.client.force_authenticate(None)
        public = self.client.get("/api/v1/payments/prices/public")
        row = next(r for r in public.data if r["id"] == self.price.id)
        self.assertEqual(row["discounted_amount"], "160.00")
        self.assertEqual(row["discount"]["label"], "Launch offer")
        self.assertTrue(row["discount"]["first_payment_only"])

    def test_price_list_has_no_discount_when_none_runs(self):
        self.client.force_authenticate(None)
        public = self.client.get("/api/v1/payments/prices/public")
        row = next(r for r in public.data if r["id"] == self.price.id)
        self.assertIsNone(row["discount"])
        self.assertIsNone(row["discounted_amount"])

    def test_only_superadmin_can_manage_discounts(self):
        admin = User.objects.create_user(
            email="discount-admin@example.com", password="Password123!",
            first_name="Disc", last_name="Admin", role=Roles.ADMIN, is_verified=True, is_staff=True,
        )
        self.client.force_authenticate(admin)
        response = self.client.post(self.URL, {
            "price": str(self.price.public_id), "discount_type": "PERCENT", "percent_off": "20", **self.window,
        }, format="json")
        self.assertEqual(response.status_code, 403)

    def test_rule_errors_come_back_as_400(self):
        make_discount(self.price)
        overlap = self.client.post(self.URL, {
            "price": str(self.price.public_id), "discount_type": "PERCENT", "percent_off": "10", **self.window,
        }, format="json")
        self.assertEqual(overlap.status_code, 400)

        too_deep = self.client.post(self.URL, {
            "price": str(make_price(name="Small", stripe_price_id="price_small", unit_amount=Decimal("1.00")).public_id),
            "discount_type": "AMOUNT", "amount_off": "0.80", **self.window,
        }, format="json")
        self.assertEqual(too_deep.status_code, 400)

    @patch("api.payments.discount_services.stripe.Coupon.delete")
    def test_changing_the_amount_retires_the_old_stripe_coupon(self, delete_coupon):
        discount = make_discount(self.price, stripe_coupon_id="coupon_old")
        response = self.client.patch(f"{self.URL}/{discount.public_id}", {"percent_off": "30"}, format="json")

        self.assertEqual(response.status_code, 200, response.data)
        delete_coupon.assert_called_once_with("coupon_old")
        discount.refresh_from_db()
        self.assertEqual(discount.percent_off, Decimal("30"))
        self.assertEqual(discount.stripe_coupon_id, "")

    @patch("api.payments.discount_services.stripe.Coupon.delete")
    def test_relabelling_keeps_the_stripe_coupon(self, delete_coupon):
        discount = make_discount(self.price, stripe_coupon_id="coupon_keep")
        self.client.patch(f"{self.URL}/{discount.public_id}", {"label": "Winter offer"}, format="json")
        delete_coupon.assert_not_called()
        discount.refresh_from_db()
        self.assertEqual(discount.stripe_coupon_id, "coupon_keep")

    def test_deleting_a_started_discount_switches_it_off(self):
        discount = make_discount(self.price)
        response = self.client.delete(f"{self.URL}/{discount.public_id}")
        self.assertEqual(response.status_code, 200)
        discount.refresh_from_db()
        self.assertFalse(discount.is_active)
        self.assertIsNone(self.price.get_active_discount())

    def test_deleting_a_scheduled_discount_removes_it(self):
        now = timezone.now()
        discount = make_discount(self.price, starts_at=now + timedelta(days=3), ends_at=now + timedelta(days=5))
        response = self.client.delete(f"{self.URL}/{discount.public_id}")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(PackageDiscount.objects.filter(pk=discount.pk).exists())

    def test_list_filters_by_package_and_status(self):
        now = timezone.now()
        make_discount(self.price)
        make_discount(self.price, starts_at=now + timedelta(days=10), ends_at=now + timedelta(days=12))
        other = make_price(name="Other", stripe_price_id="price_other2")
        make_discount(other)

        mine = self.client.get(self.URL, {"price": str(self.price.public_id)})
        self.assertEqual(mine.data["count"], 2)
        scheduled = self.client.get(self.URL, {"status": "scheduled"})
        self.assertEqual(scheduled.data["count"], 1)


class PromotionEndpointTests(APITestCase):
    """One promotion over several packages or a whole section (POST bulk),
    ended in one step (POST end-campaign). Each package keeps its own row
    and its normal price."""
    URL = "/api/v1/payments/admin/package-discounts"

    def setUp(self):
        self.superadmin = User.objects.create_user(
            email="promo-superadmin@example.com", password="Password123!",
            first_name="Promo", last_name="Super", role=Roles.SUPERADMIN, is_verified=True, is_staff=True,
        )
        self.client.force_authenticate(self.superadmin)
        one_time = dict(billing_type="ONE_TIME", interval="MONTHLY", target_user_type="B2C")
        self.basic = make_price(name="Basic", stripe_price_id="price_p_basic", unit_amount=Decimal("60"), **one_time)
        self.essential = make_price(name="Essential", stripe_price_id="price_p_ess", unit_amount=Decimal("100"), **one_time)
        self.growth = make_price(name="Growth", stripe_price_id="price_p_growth", unit_amount=Decimal("2000"), target_user_type="B2B")
        self.retired = make_price(name="Old", stripe_price_id="price_p_old", target_user_type="B2C", is_active=False)
        now = timezone.now()
        self.terms = {
            "label": "Winter offer", "discount_type": "PERCENT", "percent_off": "20",
            "starts_at": (now - timedelta(hours=1)).isoformat(),
            "ends_at": (now + timedelta(days=7)).isoformat(),
        }

    def test_selected_packages_get_one_discount_each_in_one_promotion(self):
        response = self.client.post(f"{self.URL}/bulk", {
            "prices": [str(self.basic.public_id), str(self.growth.public_id)], **self.terms,
        }, format="json")

        self.assertEqual(response.status_code, 201, response.data)
        rows = PackageDiscount.objects.filter(campaign=response.data["campaign"])
        self.assertEqual({r.price_id for r in rows}, {self.basic.id, self.growth.id})
        self.assertTrue(all(r.created_by == self.superadmin for r in rows))
        amounts = {r["price_name"]: r["discounted_amount"] for r in response.data["results"]}
        self.assertEqual(amounts, {"Basic": "48.00", "Growth": "1600.00"})
        # The packages' own prices are untouched.
        self.basic.refresh_from_db()
        self.assertEqual(self.basic.unit_amount, Decimal("60"))

    def test_section_scope_covers_only_active_packages_of_that_section(self):
        response = self.client.post(f"{self.URL}/bulk", {"scope": "B2C", **self.terms}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        names = sorted(r["price_name"] for r in response.data["results"])
        self.assertEqual(names, ["Basic", "Essential"])

        self.client.force_authenticate(None)
        public = {r["id"]: r for r in self.client.get("/api/v1/payments/prices/public").data}
        self.assertEqual(public[self.essential.id]["discounted_amount"], "80.00")
        self.assertIsNone(public[self.growth.id]["discount"])

    def test_one_package_breaking_a_rule_creates_nothing_and_is_named(self):
        make_discount(self.essential)
        response = self.client.post(f"{self.URL}/bulk", {"scope": "B2C", **self.terms}, format="json")

        self.assertEqual(response.status_code, 400)
        self.assertIn("Essential", response.data["packages"])
        self.assertFalse(PackageDiscount.objects.filter(price=self.basic).exists())

    def test_shared_term_errors_are_reported_once(self):
        response = self.client.post(f"{self.URL}/bulk", {"scope": "ALL", **self.terms, "percent_off": "120"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("packages", response.data)

    def test_packages_or_scope_but_not_both_or_neither(self):
        both = self.client.post(f"{self.URL}/bulk", {"scope": "B2C", "prices": [str(self.basic.public_id)], **self.terms}, format="json")
        neither = self.client.post(f"{self.URL}/bulk", self.terms, format="json")
        inactive = self.client.post(f"{self.URL}/bulk", {"prices": [str(self.retired.public_id)], **self.terms}, format="json")
        self.assertEqual((both.status_code, neither.status_code, inactive.status_code), (400, 400, 400))

    def test_ending_a_promotion_stops_running_and_cancels_scheduled_rows(self):
        created = self.client.post(f"{self.URL}/bulk", {"scope": "ALL", **self.terms}, format="json").data
        now = timezone.now()
        later = self.client.post(f"{self.URL}/bulk", {
            "prices": [str(self.basic.public_id)], **self.terms,
            "starts_at": (now + timedelta(days=10)).isoformat(), "ends_at": (now + timedelta(days=12)).isoformat(),
        }, format="json").data

        current = self.client.get(self.URL, {"status": "current"})
        self.assertEqual(current.data["count"], 4)
        self.assertEqual(self.client.get(self.URL, {"campaign": created["campaign"]}).data["count"], 3)

        ended = self.client.post(f"{self.URL}/end-campaign", {"campaign": created["campaign"]}, format="json")
        self.assertEqual(ended.status_code, 200, ended.data)
        self.assertEqual(ended.data["ended"], 3)
        self.assertFalse(PackageDiscount.objects.filter(campaign=created["campaign"], is_active=True).exists())
        self.assertIsNone(self.growth.get_active_discount())

        scheduled = self.client.post(f"{self.URL}/end-campaign", {"campaign": later["campaign"]}, format="json")
        self.assertEqual(scheduled.status_code, 200)
        # Kept for the record, switched off, and the promotion is cancelled.
        self.assertFalse(PackageDiscount.objects.filter(campaign=later["campaign"], is_active=True).exists())
        self.assertEqual(Promotion.objects.get(public_id=later["campaign"]).state, Promotion.CANCELLED)

        again = self.client.post(f"{self.URL}/end-campaign", {"campaign": created["campaign"]}, format="json")
        self.assertEqual(again.status_code, 404)

    def test_a_promotion_row_can_still_be_ended_on_its_own(self):
        created = self.client.post(f"{self.URL}/bulk", {"scope": "B2C", **self.terms}, format="json").data
        row = next(r for r in created["results"] if r["price_name"] == "Basic")
        self.client.delete(f"{self.URL}/{row['id']}")
        self.assertIsNone(self.basic.get_active_discount())
        self.assertIsNotNone(self.essential.get_active_discount())

    def test_only_superadmin_can_create_promotions(self):
        admin = User.objects.create_user(
            email="promo-admin@example.com", password="Password123!",
            first_name="Promo", last_name="Admin", role=Roles.ADMIN, is_verified=True, is_staff=True,
        )
        self.client.force_authenticate(admin)
        response = self.client.post(f"{self.URL}/bulk", {"scope": "ALL", **self.terms}, format="json")
        self.assertEqual(response.status_code, 403)


class PromotionManagementTests(APITestCase):
    """Edit, pause, resume, start now, end and cancel a promotion
    (admin/promotions), with a history of every change. Pricing still reads
    the per-package rows only, so these tests check what customers are
    charged through Price.get_active_discount."""
    URL = "/api/v1/payments/admin/promotions"

    def setUp(self):
        self.superadmin = User.objects.create_user(
            email="manage-superadmin@example.com", password="Password123!",
            first_name="Manage", last_name="Super", role=Roles.SUPERADMIN, is_verified=True, is_staff=True,
        )
        self.client.force_authenticate(self.superadmin)
        one_time = dict(billing_type="ONE_TIME", interval="MONTHLY", target_user_type="B2C")
        self.basic = make_price(name="Basic", stripe_price_id="price_m_basic", unit_amount=Decimal("60"), **one_time)
        self.advanced = make_price(name="Advanced", stripe_price_id="price_m_adv", unit_amount=Decimal("150"), **one_time)
        self.growth = make_price(name="Growth", stripe_price_id="price_m_growth", unit_amount=Decimal("2000"), target_user_type="B2B")
        self.now = timezone.now()

    def create(self, starts=-1, ends=7, prices=None, **extra):
        body = {
            "prices": [str(p.public_id) for p in (prices or [self.basic, self.advanced])],
            "label": "Special offer", "discount_type": "PERCENT", "percent_off": "20",
            "starts_at": (self.now + timedelta(hours=starts)).isoformat(),
            "ends_at": (self.now + timedelta(days=ends)).isoformat(),
            **extra,
        }
        response = self.client.post(self.URL, body, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def act(self, promotion, name):
        return self.client.post(f"{self.URL}/{promotion['id']}/{name}", format="json")

    def actions(self, data):
        return {name for name, allowed in data["actions"].items() if allowed}

    def test_create_lists_packages_saving_actions_and_history(self):
        data = self.create()
        self.assertEqual(data["status"], "RUNNING")
        self.assertEqual({p["name"]: p["discounted_amount"] for p in data["packages"]},
                         {"Basic": "48.00", "Advanced": "120.00"})
        self.assertEqual(data["saving"], {"min": "12.00", "max": "30.00", "currency": "eur"})
        self.assertEqual(self.actions(data), {"edit", "pause", "end"})
        self.assertEqual([h["action"] for h in data["history"]], ["CREATED"])
        self.assertEqual(self.basic.get_active_discount().apply(Decimal("60")), Decimal("48.00"))

    def test_edit_terms_label_dates_and_packages_in_place(self):
        data = self.create()
        new_end = (self.now + timedelta(days=20)).replace(microsecond=0)
        response = self.client.patch(f"{self.URL}/{data['id']}", {
            "percent_off": "30", "label": "Bigger offer", "ends_at": new_end.isoformat(),
            "prices": [str(self.basic.public_id), str(self.growth.public_id)],
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["changed"])
        self.assertEqual({p["name"]: p["discounted_amount"] for p in response.data["packages"]},
                         {"Basic": "42.00", "Growth": "1400.00"})
        # Same promotion, no new one; Advanced is out and back at full price.
        self.assertEqual(Promotion.objects.count(), 1)
        self.assertIsNone(self.advanced.get_active_discount())
        self.assertEqual(self.basic.get_active_discount().label, "Bigger offer")
        self.assertEqual(self.basic.get_active_discount().ends_at, new_end)
        edit = response.data["history"][0]
        self.assertEqual(edit["action"], "EDITED")
        self.assertEqual(edit["changes"]["percent_off"], {"from": "20", "to": "30"})
        self.assertEqual(edit["changes"]["packages_added"], ["Growth"])
        self.assertEqual(edit["changes"]["packages_removed"], ["Advanced"])
        self.assertEqual(edit["user_name"], "Manage Super")
        # The package's own price never changes.
        self.basic.refresh_from_db()
        self.assertEqual(self.basic.unit_amount, Decimal("60"))

    def test_edit_with_no_change_records_nothing(self):
        data = self.create()
        response = self.client.patch(f"{self.URL}/{data['id']}", {"percent_off": "20"}, format="json")
        self.assertFalse(response.data["changed"])
        self.assertEqual(len(response.data["history"]), 1)

    def test_edit_keeps_the_pricing_rules(self):
        data = self.create()
        below_minimum = self.client.patch(f"{self.URL}/{data['id']}", {"discount_type": "AMOUNT", "amount_off": "59.80"}, format="json")
        self.assertEqual(below_minimum.status_code, 400)
        self.assertIn("Basic", below_minimum.data["packages"])
        past_end = self.client.patch(f"{self.URL}/{data['id']}", {"ends_at": (self.now - timedelta(minutes=1)).isoformat()}, format="json")
        self.assertEqual(past_end.status_code, 400)
        make_discount(self.growth)
        overlap = self.client.patch(f"{self.URL}/{data['id']}", {"prices": [str(self.growth.public_id)]}, format="json")
        self.assertEqual(overlap.status_code, 400)
        # Nothing was changed by the refused edits.
        self.assertEqual(self.basic.get_active_discount().percent_off, Decimal("20"))

    def test_pause_and_resume(self):
        data = self.create()
        paused = self.act(data, "pause")
        self.assertEqual(paused.data["status"], "PAUSED")
        self.assertEqual(self.actions(paused.data), {"edit", "resume", "end"})
        self.assertIsNone(self.basic.get_active_discount())
        # A paused promotion can still be edited, and stays paused.
        edited = self.client.patch(f"{self.URL}/{data['id']}", {"percent_off": "25"}, format="json")
        self.assertEqual(edited.data["status"], "PAUSED")
        self.assertIsNone(self.basic.get_active_discount())

        resumed = self.act(data, "resume")
        self.assertEqual(resumed.data["status"], "RUNNING")
        self.assertEqual(self.basic.get_active_discount().percent_off, Decimal("25"))
        self.assertEqual([h["action"] for h in resumed.data["history"]], ["RESUMED", "EDITED", "PAUSED", "CREATED"])

    def test_resume_refused_when_another_discount_took_the_package(self):
        data = self.create(prices=[self.basic])
        self.act(data, "pause")
        make_discount(self.basic)
        response = self.act(data, "resume")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Promotion.objects.get(public_id=data["id"]).state, Promotion.PAUSED)

    def test_scheduled_promotion_can_be_started_now_or_cancelled_but_not_ended(self):
        data = self.create(starts=48)
        self.assertEqual(data["status"], "SCHEDULED")
        self.assertEqual(self.actions(data), {"edit", "pause", "start_now", "cancel"})
        self.assertEqual(self.act(data, "end").status_code, 400)

        started = self.act(data, "start-now")
        self.assertEqual(started.data["status"], "RUNNING")
        self.assertIsNotNone(self.basic.get_active_discount())
        self.assertIn("starts_at", started.data["history"][0]["changes"])

        later = self.create(starts=48, prices=[self.growth])
        cancelled = self.act(later, "cancel")
        self.assertEqual(cancelled.data["status"], "CANCELLED")
        self.assertEqual(self.actions(cancelled.data), set())
        self.assertTrue(PackageDiscount.objects.filter(promotion__public_id=later["id"]).exists())

    def test_end_running_promotion_keeps_planned_dates_and_blocks_changes(self):
        data = self.create()
        self.assertEqual(self.act(data, "cancel").status_code, 400)
        ended = self.act(data, "end")
        self.assertEqual(ended.data["status"], "ENDED")
        self.assertIsNotNone(ended.data["closed_at"])
        self.assertEqual(ended.data["ends_at"], data["ends_at"])
        self.assertIsNone(self.basic.get_active_discount())
        for name in ("pause", "resume", "end", "cancel", "start-now"):
            self.assertEqual(self.act(data, name).status_code, 400, name)
        self.assertEqual(self.client.patch(f"{self.URL}/{data['id']}", {"label": "x"}, format="json").status_code, 400)

    def test_status_filters(self):
        running = self.create(prices=[self.basic])
        scheduled = self.create(starts=48, prices=[self.advanced])
        paused = self.create(prices=[self.growth])
        self.act(paused, "pause")
        cancelled = self.create(starts=24 * 10, ends=12, prices=[self.basic])
        self.act(cancelled, "cancel")

        def ids(status):
            return {p["id"] for p in self.client.get(self.URL, {"status": status}).data["results"]}
        self.assertEqual(ids("RUNNING"), {running["id"]})
        self.assertEqual(ids("SCHEDULED"), {scheduled["id"]})
        self.assertEqual(ids("PAUSED"), {paused["id"]})
        self.assertEqual(ids("CANCELLED"), {cancelled["id"]})
        self.assertEqual(ids("CURRENT"), {running["id"], scheduled["id"], paused["id"]})
        self.assertEqual(ids("PAST"), {cancelled["id"]})

    def test_package_dialog_discount_is_a_one_package_promotion(self):
        response = self.client.post("/api/v1/payments/admin/package-discounts", {
            "price": str(self.basic.public_id), "label": "Solo", "discount_type": "PERCENT", "percent_off": "10",
            "starts_at": (self.now - timedelta(hours=1)).isoformat(),
            "ends_at": (self.now + timedelta(days=3)).isoformat(),
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        promotion = Promotion.objects.get(public_id=response.data["campaign"])
        self.assertEqual(promotion.discounts.count(), 1)
        # Its terms are changed from the Promotions panel, not row by row.
        patch_row = self.client.patch(f"/api/v1/payments/admin/package-discounts/{response.data['id']}", {"percent_off": "50"}, format="json")
        self.assertEqual(patch_row.status_code, 400)

    def test_removing_the_last_package_ends_the_promotion(self):
        data = self.create(prices=[self.basic])
        row = data["packages"][0]["discount_id"]
        response = self.client.delete(f"/api/v1/payments/admin/package-discounts/{row}")
        self.assertEqual(response.status_code, 200)
        promotion = Promotion.objects.get(public_id=data["id"])
        self.assertEqual(promotion.state, Promotion.ENDED)
        self.assertEqual(list(promotion.changes.values_list("action", flat=True)), ["ENDED", "PACKAGE_REMOVED", "CREATED"])

    def test_only_superadmin(self):
        admin = User.objects.create_user(
            email="manage-admin@example.com", password="Password123!",
            first_name="Manage", last_name="Admin", role=Roles.ADMIN, is_verified=True, is_staff=True,
        )
        self.client.force_authenticate(admin)
        self.assertEqual(self.client.get(self.URL).status_code, 403)


class PromotionMigrationTests(TestCase):
    """0021 turns the discounts already on production into promotions. The
    migration's function is run on rows made the way 0020 left them."""

    def test_existing_discounts_become_promotions(self):
        import importlib
        from django.apps import apps
        migration = importlib.import_module("api.payments.migrations.0021_promotions")
        now = timezone.now()
        a = make_price(name="A", stripe_price_id="price_mig_a", unit_amount=Decimal("60"))
        b = make_price(name="B", stripe_price_id="price_mig_b", unit_amount=Decimal("90"))
        c = make_price(name="C", stripe_price_id="price_mig_c", unit_amount=Decimal("90"))
        campaign = uuid.uuid4()
        terms = dict(discount_type="PERCENT", percent_off=Decimal("40"), label="Launch",
                     starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=6))
        PackageDiscount.objects.create(price=a, campaign=campaign, **terms)
        PackageDiscount.objects.create(price=b, campaign=campaign, is_active=False, **terms)  # ended on its own
        PackageDiscount.objects.create(price=c, is_active=False, **terms)  # single, switched off

        migration.discounts_to_promotions(apps, None)

        launch = Promotion.objects.get(public_id=campaign)
        self.assertEqual(launch.state, Promotion.ACTIVE)
        self.assertEqual(launch.display_status(), "RUNNING")
        rows = {r.price.name: r for r in launch.discounts.all()}
        self.assertIsNone(rows["A"].removed_at)
        self.assertIsNotNone(rows["B"].removed_at)
        single = PackageDiscount.objects.get(price__name="C")
        self.assertEqual(single.promotion.state, Promotion.ENDED)
        self.assertEqual(single.campaign, single.promotion.public_id)
        self.assertTrue(PromotionChange.objects.filter(promotion=launch, action="CREATED").exists())
