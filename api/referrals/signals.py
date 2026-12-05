"""Hooks into the existing payment flow without touching it.

Every way a purchase is paid - a one-time card purchase, a subscription
invoice (webhook), a package request paid online or confirmed as a bank
transfer - ends with an Invoice saved as PAID, and every refund (admin
refund action or a refund from the Stripe Dashboard) ends with the Payment
saved as REFUNDED. Listening on those two saves covers all of them, and a
failure here is logged, never raised, so a referral bug can never fail a
payment or a refund.
"""
import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from api.core.constants import InvoiceStatus, PaymentStatus
from api.payments.models import Invoice, Payment

from .services import CommissionService

logger = logging.getLogger(__name__)


@receiver(post_save, sender=Invoice, dispatch_uid="referrals_invoice_paid")
def invoice_paid(sender, instance, **kwargs):
    if kwargs.get("raw") or instance.status != InvoiceStatus.PAID or not instance.amount_paid:
        return
    try:
        with transaction.atomic():
            CommissionService.evaluate_account(instance.user)
    except Exception:
        logger.exception("Referral commission check failed for invoice %s", instance.pk)


@receiver(post_save, sender=Payment, dispatch_uid="referrals_payment_refunded")
def payment_refunded(sender, instance, **kwargs):
    if kwargs.get("raw") or instance.status != PaymentStatus.REFUNDED:
        return
    try:
        with transaction.atomic():
            CommissionService.handle_payment_refunded(instance)
    except Exception:
        logger.exception("Referral refund check failed for payment %s", instance.pk)
