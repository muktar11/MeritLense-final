"""Time-limited package discounts (PackageDiscount).

One-time packages: the PaymentIntent is created for the discounted amount.
Recurring packages: a Stripe coupon with duration='once' is attached to the
new subscription, so only the first invoice is reduced and every renewal is
charged at the package's normal price (management decision, 11 Dec 2026).
"""
import logging
from decimal import Decimal

import stripe
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import PackageDiscount

logger = logging.getLogger(__name__)


def discount_metadata(discount, original_amount, charged_amount):
    """Snapshot stored on the Stripe object and the local Payment, so the
    price actually paid stays explainable after the discount ends."""
    return {
        'package_discount_id': str(discount.public_id),
        'package_discount': discount.describe(),
        'original_amount': str(original_amount),
        'discounted_amount': str(charged_amount),
    }


def _coupon_params(discount):
    price = discount.price
    params = {
        'duration': 'once',
        'name': (discount.label or 'Package discount')[:40],
        'applies_to': {'products': [price.stripe_product_id]},
        'metadata': {
            'package_discount_id': str(discount.public_id),
            'price_id': str(price.public_id),
        },
    }
    # A last guard on Stripe's side: the coupon can't be redeemed after the
    # window closes even if a stale checkout page is submitted late.
    redeem_by = int(discount.ends_at.timestamp())
    if redeem_by > int(timezone.now().timestamp()):
        params['redeem_by'] = redeem_by
    if discount.discount_type == PackageDiscount.PERCENT:
        params['percent_off'] = float(discount.percent_off)
    else:
        params['amount_off'] = int(discount.amount_off * 100)
        params['currency'] = price.currency
    return params


def ensure_stripe_coupon(discount):
    """The discount's Stripe coupon, created on first use. Locked so two
    simultaneous first purchases don't mint two coupons."""
    if discount.stripe_coupon_id:
        return discount.stripe_coupon_id
    with transaction.atomic():
        locked = PackageDiscount.objects.select_for_update().get(pk=discount.pk)
        if not locked.stripe_coupon_id:
            stripe.api_key = settings.STRIPE_SECRET_KEY
            coupon = stripe.Coupon.create(**_coupon_params(locked))
            locked.stripe_coupon_id = coupon.id
            locked.save(update_fields=['stripe_coupon_id', 'updated_at'])
        discount.stripe_coupon_id = locked.stripe_coupon_id
    return discount.stripe_coupon_id


def retire_stripe_coupon(discount):
    """Delete the coupon on Stripe (existing subscriptions keep the discount
    they already received) and forget it, so changed terms get a fresh one."""
    if not discount.stripe_coupon_id:
        return
    try:
        stripe.api_key = settings.STRIPE_SECRET_KEY
        stripe.Coupon.delete(discount.stripe_coupon_id)
    except stripe.error.StripeError as exc:
        logger.warning("Could not delete Stripe coupon %s: %s", discount.stripe_coupon_id, exc)
    discount.stripe_coupon_id = ''


# ── What an invoice was discounted by (one place, for every report) ────────

def stripe_invoice_discount(invoice_data):
    """From a Stripe invoice payload: the discount it carries, as the dict
    stored in Invoice.metadata['discount'], or None. `subtotal` is the price
    before the discount; total_discount_amounts holds what the coupon took
    off. The label comes from the subscription's metadata (set by
    create_subscription from the PackageDiscount)."""
    try:
        discounts = invoice_data.get('total_discount_amounts') or []
        discount_cents = sum(int(d.get('amount') or 0) for d in discounts)
        if discount_cents <= 0:
            return None
        subtotal = invoice_data.get('subtotal')
        parent = invoice_data.get('parent') or {}
        sub_meta = ((parent.get('subscription_details') or {}).get('metadata')
                    or invoice_data.get('subscription_details', {}).get('metadata') or {})
        return {
            'original_amount': str(Decimal(int(subtotal)) / 100) if subtotal is not None else None,
            'discount_amount': str(Decimal(discount_cents) / 100),
            'package_discount': sub_meta.get('package_discount', ''),
            'package_discount_id': sub_meta.get('package_discount_id', ''),
        }
    except (TypeError, ValueError, AttributeError):
        logger.warning("Could not read the discount of Stripe invoice %s", invoice_data.get('id'))
        return None


def payment_discount(payment):
    """The discount snapshot stored on a one-time Payment (discount_metadata),
    as the dict stored in Invoice.metadata['discount'], or None."""
    meta = (payment.metadata or {}) if payment is not None else {}
    if not meta.get('original_amount') or not meta.get('discounted_amount'):
        return None
    original = Decimal(meta['original_amount'])
    charged = Decimal(meta['discounted_amount'])
    if original <= charged:
        return None
    return {
        'original_amount': str(original),
        'discount_amount': str(original - charged),
        'package_discount': meta.get('package_discount', ''),
        'package_discount_id': meta.get('package_discount_id', ''),
    }


def invoice_amounts(invoice):
    """List price, discount and amount collected for one invoice, excluding
    VAT (MeritLense OÜ charges none today). The influencer commission and the
    finance reports both use this, so they always agree.

    Returns {'list_amount', 'discount_amount', 'collected_amount' (Decimal),
    'discount_label' (str)}."""
    cent = Decimal('0.01')
    collected = Decimal(invoice.amount_paid or 0).quantize(cent)
    info = (invoice.metadata or {}).get('discount')
    if not info and invoice.stripe_payment_intent_id:
        info = payment_discount(invoice.stripe_payment_intent)
    discount = Decimal('0.00')
    label = ''
    if info:
        try:
            discount = Decimal(str(info.get('discount_amount') or 0)).quantize(cent)
        except ArithmeticError:
            discount = Decimal('0.00')
        label = info.get('package_discount') or ''
    if discount < 0:
        discount = Decimal('0.00')
    return {
        'list_amount': (collected + discount).quantize(cent),
        'discount_amount': discount,
        'collected_amount': collected,
        'discount_label': label,
    }
