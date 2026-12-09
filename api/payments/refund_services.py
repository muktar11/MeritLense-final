from django.conf import settings
from django.db import transaction
from django.utils import timezone
import stripe

from api.audit.services import AuditLogService
from api.core.constants import AuditLogAction, AuditLogCategory, PaymentStatus
from .models import BalanceTransaction, PackageBalance, SlotReservation

PLATFORM_ERROR = "PLATFORM_ERROR"
CONFIRMED_BILLING_ERROR = "CONFIRMED_BILLING_ERROR"
OVERRIDE_REASON_CODES = {PLATFORM_ERROR, CONFIRMED_BILLING_ERROR}


class RefundEligibilityService:
    """Refund Eligibility Policy: B2C is refundable only with zero Slots/
    Points consumed on that specific purchase (no partial refunds, no time
    window, each purchase independent); B2B/Enterprise's current billing
    period is never refundable by default (cancellation != refund) since
    their balances are pooled per-company, not tied to one payment."""

    @classmethod
    def check(cls, payment):
        """Returns (eligible: bool, reason_code: str)."""
        if payment.refunded_at:
            return False, "ALREADY_REFUNDED"
        if payment.status != PaymentStatus.SUCCEEDED:
            return False, "NOT_SUCCEEDED"
        # A B2C one-time purchase also gets a bookkeeping Subscription row
        # (stripe_subscription_id="one_time_<payment_intent_id>", so the
        # existing usage/limit machinery built for real Subscriptions can be
        # reused - see _grant_one_time_package()) - so subscription_id alone
        # doesn't distinguish B2B from B2C. billing_type on the linked
        # Price does: RECURRING is a real B2B subscription payment, whose
        # current billing period is never refundable by default; ONE_TIME
        # is a B2C purchase, judged on its own consumption below instead.
        if payment.subscription_id and payment.subscription.stripe_price and payment.subscription.stripe_price.billing_type == 'RECURRING':
            return False, "B2B_CURRENT_PERIOD_NOT_REFUNDABLE"
        for balance in PackageBalance.objects.filter(source_payment=payment):
            if balance.current_balance < balance.fixed_amount:
                return False, "ALREADY_CONSUMED"
        return True, "ELIGIBLE"


class RefundService:
    @classmethod
    def refund_payment(cls, *, payment, actor, override_reason_code=None):
        """Manual/admin-only refund (Package Architecture Sign-Off, Section
        6 + Refund Eligibility Policy). Checks eligibility before the
        refund reaches Stripe; an override_reason_code can unblock an
        otherwise-ineligible refund, but never changes how much entitlement
        gets revoked - that's always capped to whatever's still unused."""
        eligible, reason = RefundEligibilityService.check(payment)
        if reason == "ALREADY_REFUNDED":
            raise ValueError("This payment has already been refunded")
        if not eligible and override_reason_code not in OVERRIDE_REASON_CODES:
            raise ValueError(f"Not eligible for refund ({reason}) - an override_reason_code is required")

        stripe.api_key = settings.STRIPE_SECRET_KEY
        stripe.Refund.create(payment_intent=payment.stripe_payment_intent_id)

        with transaction.atomic():
            payment.status = PaymentStatus.REFUNDED
            payment.refunded_at = timezone.now()
            payment.save(update_fields=["status", "refunded_at", "updated_at"])
            cls.revoke_unused_entitlement(payment)

        AuditLogService.log(
            user=actor,
            action=AuditLogAction.PAYMENT_REFUNDED,
            category=AuditLogCategory.PAYMENT,
            description=f"Payment refunded: {payment.stripe_payment_intent_id}",
            resource=payment,
            data={
                'eligibility_reason': reason,
                'override_reason_code': override_reason_code,
                'amount': str(payment.amount),
            },
        )
        return payment

    @classmethod
    def revoke_unused_entitlement(cls, payment):
        """Revokes whatever's left of a refunded one-time purchase - never
        negative, never touches what's already consumed. B2B/recurring
        payments aren't tied to a single PackageBalance (pooled,
        period-based) - nothing to revoke here for those. Called from both
        the admin refund action and the charge.refunded webhook, so it must
        be idempotent - naturally is, since it only touches rows that still
        have something left (current_balance__gt=0).

        Entitlement Backing (Slot Reservation Lifecycle spec, Section 7):
        a Reservation drawn from this payment's balance can't remain valid
        once that balance's purchase is reversed - No valid entitlement ->
        No valid Reservation. Cancelling those sessions first (which
        releases their reservation, crediting the Slot back into
        current_balance the normal way) means the zeroing loop below
        naturally picks up and revokes that credited-back amount too,
        without a separate no-credit code path."""
        cls._cancel_sessions_losing_entitlement_backing(payment)

        for balance in PackageBalance.objects.select_for_update().filter(source_payment=payment, current_balance__gt=0):
            credit = balance.current_balance
            balance.current_balance = 0
            balance.save(update_fields=["current_balance", "updated_at"])
            BalanceTransaction.objects.create(
                balance=balance,
                transaction_type=BalanceTransaction.REFUND,
                amount=-credit,
                balance_after=0,
                reference=f"refund:{payment.stripe_payment_intent_id}",
            )

    @classmethod
    def revoke_package_request(cls, package_request, *, reference):
        """Reverses a fully refunded package request (Payment Link or bank
        transfer) - management decision A8, 9 Dec 2026. Its Subscription is
        cancelled and its DealRecord deactivated, so nothing more can be
        drawn from it. When the company has no other active plan, sessions
        still holding a reserved Slot from the company's balances are
        cancelled (their Slot goes back to the balance) and what remains is
        revoked; consumed Slots/Points are never touched. Idempotent:
        returns False when there was nothing left to revoke."""
        from .entitlement_services import EntitlementService
        from .models import Subscription

        with transaction.atomic():
            subscriptions = list(
                Subscription.objects.select_for_update()
                .filter(metadata__package_request_id=str(package_request.public_id))
                .exclude(status="CANCELED")
            )
            deal = package_request.deal_record
            deal_active = deal is not None and deal.is_active
            if not subscriptions and not deal_active:
                return False
            now = timezone.now()
            for subscription in subscriptions:
                subscription.status = "CANCELED"
                subscription.canceled_at = now
                subscription.save(update_fields=["status", "canceled_at", "updated_at"])
            if deal_active:
                deal.is_active = False
                deal.save(update_fields=["is_active", "updated_at"])

            company = package_request.company
            if EntitlementService._active_recurring_subscription(company) is None:
                cls._cancel_reservations(
                    SlotReservation.objects.filter(
                        owner_company=company, status=SlotReservation.RESERVED,
                    ),
                    reference=reference,
                )
                for balance in PackageBalance.objects.select_for_update().filter(
                    owner_company=company, current_balance__gt=0,
                ):
                    credit = balance.current_balance
                    balance.current_balance = 0
                    balance.save(update_fields=["current_balance", "updated_at"])
                    BalanceTransaction.objects.create(
                        balance=balance,
                        transaction_type=BalanceTransaction.REFUND,
                        amount=-credit,
                        balance_after=0,
                        reference=f"refund:{reference}",
                    )

        AuditLogService.log_system(
            action=AuditLogAction.PAYMENT_REFUNDED,
            category=AuditLogCategory.PAYMENT,
            description=(
                f"Package request {package_request.public_id} refunded: plan cancelled and remaining "
                f"entitlement revoked ({reference})"
            ),
            resource=package_request,
            data={
                "package_request_id": str(package_request.public_id),
                "subscriptions_cancelled": [s.id for s in subscriptions],
                "deal_record_id": deal.id if deal is not None else None,
                "reference": reference,
            },
        )
        return True

    @classmethod
    def _cancel_sessions_losing_entitlement_backing(cls, payment):
        cls._cancel_reservations(
            SlotReservation.objects.filter(
                balance__source_payment=payment,
                status=SlotReservation.RESERVED,
            ),
            reference=payment.stripe_payment_intent_id,
            payment_id=payment.id,
        )

    @classmethod
    def _cancel_reservations(cls, reservations, *, reference, payment_id=None):
        # Deferred import: api.sessions.services also imports from this
        # app (api.payments.entitlement_services), so importing it at
        # module load time here would risk a circular import at Django
        # app-loading time even though there's no real logical cycle
        # between these two specific modules.
        from api.payments.notifications import send_reservation_invalidated_email
        from api.sessions.services import InterviewSessionService

        reservations = reservations.select_related("session", "session__candidate")
        for reservation in reservations:
            session = reservation.session
            InterviewSessionService.cancel_session(
                session, reason="Underlying package purchase was refunded",
            )
            AuditLogService.log_system(
                action=AuditLogAction.SESSION_CANCELLED,
                category=AuditLogCategory.SESSION,
                description=(
                    f"Interview session cancelled for {session.candidate.get_full_name()} - its Slot "
                    f"reservation lost entitlement backing when payment {reference} was refunded"
                ),
                resource=session,
                data={"session_id": str(session.public_id), "payment_id": payment_id, "reference": reference},
            )
            send_reservation_invalidated_email(
                candidate=session.candidate, created_by=session.created_by, company=session.candidate.company,
            )
