"""Time-limited package discounts (PackageDiscount).

One-time packages: the PaymentIntent is created for the discounted amount.
Recurring packages: a Stripe coupon with duration='once' is attached to the
new subscription, so only the first invoice is reduced and every renewal is
charged at the package's normal price (management decision, 11 Dec 2026).
"""
import logging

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
