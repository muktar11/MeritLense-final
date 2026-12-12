import logging
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from api.audit.services import AuditLogService
from api.core.constants import AuditLogAction, AuditLogCategory, InvoiceStatus, Roles
from api.core.permisssions import get_user_company

from .models import CUSTOMER_B2B, Commission, Influencer, Payout, Referral, format_rate

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")


def hold_days():
    return int(getattr(settings, "REFERRAL_COMMISSION_HOLD_DAYS", 14))


def _money(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _notify_admins_on_commit(subject, message):
    from api.accounts.utils import notify_superadmins

    transaction.on_commit(lambda: notify_superadmins(subject, message, action="admin_referrals"))


def _customer_name(user):
    company = get_user_company(user)
    if company is not None:
        return company.name
    return user.get_full_name() or user.email


def _account_users_q(user):
    """Every user whose purchases count as the referred account's: the
    account itself, plus - for a company - its admin and team members, so a
    package bought by a team member is still the company's first purchase."""
    q = Q(user=user)
    company = get_user_company(user)
    if company is not None:
        q |= Q(user__company_profile__company=company) | Q(user__team_member_profile__company=company)
    return q


def purchase_amounts(invoice):
    """List price, customer discount and amount collected for the purchase,
    excluding VAT - the commission base is the amount collected. Shared with
    the finance reports (payments.discount_services.invoice_amounts), so a
    commission and the invoice it was earned on always show the same
    figures.

    MeritLense OÜ is not VAT-registered today (invoice_services.
    SUPPLIER_VAT_REGISTERED), so no invoice carries VAT. Once VAT is
    charged, subtract it in invoice_amounts - the one place it is defined."""
    from api.payments.discount_services import invoice_amounts

    return invoice_amounts(invoice)


def amount_excluding_vat(invoice):
    return purchase_amounts(invoice)["collected_amount"]


def commission_amount(base, rate):
    return _money(Decimal(base) * Decimal(rate) / 100)


def _type_label(customer_type):
    return "company (B2B)" if customer_type == CUSTOMER_B2B else "individual (B2C)"


class ReferralService:
    @staticmethod
    def find_active_influencer(code):
        code = (code or "").strip().upper()
        if not code:
            return None
        # An influencer still in onboarding has a reserved code, but their
        # link does nothing until the agreement is signed by both parties.
        return Influencer.objects.filter(
            code=code, is_active=True, onboarding_status__in=Influencer.ACTIVATED_STATUSES,
        ).first()

    @classmethod
    def attach_from_registration(cls, user, code, request=None):
        """Called inside the registration transaction. A missing, unknown or
        paused code is ignored - a referral must never block a sign-up."""
        influencer = cls.find_active_influencer(code)
        if influencer is None:
            return None
        if influencer.email == (user.email or "").lower():
            logger.info("Ignoring self-referral of %s with code %s", user.email, influencer.code)
            return None
        try:
            with transaction.atomic():
                referral = Referral.objects.create(
                    influencer=influencer,
                    user=user,
                    source=Referral.SOURCE_LINK,
                    account_type=user.role or "",
                    customer_name=_customer_name(user),
                )
        except Exception:
            logger.exception("Could not record referral %s for %s", influencer.code, user.email)
            return None

        account = "Company" if user.role == Roles.B2B else "Individual"
        rate = influencer.rate_for(referral.customer_type)
        terms = (
            f"{format_rate(rate)}% of the first purchase ({referral.customer_type} rate)\n\n"
            f"No commission is due until this customer's first purchase is paid."
            if rate is not None else
            f"its agreement does not cover {_type_label(referral.customer_type)} customers\n\n"
            f"The referral is recorded, but this customer's purchases earn no commission."
        )
        _notify_admins_on_commit(
            f"New referred registration: {referral.customer_name} via {influencer.name}",
            f"A new {account} account registered through {influencer.name}'s referral link ({influencer.code}).\n\n"
            f"Customer: {referral.customer_name} ({user.email})\n"
            f"Influencer: {influencer.name} - {terms}",
        )
        return referral

    @classmethod
    def attach_manually(cls, *, influencer, user, actor, note=""):
        """Admin correction for a genuine case (e.g. the customer forgot to
        use the link). An account that already has a referral must be
        corrected with reassign() instead."""
        if not influencer.is_activated:
            raise ValueError("This influencer's referral link is not active yet (onboarding is not complete).")
        if Referral.objects.filter(user=user).exists():
            raise ValueError("This account is already linked to an influencer.")
        if influencer.email == (user.email or "").lower():
            raise ValueError("An influencer cannot be credited for their own account.")
        if user.role not in (Roles.B2B, Roles.B2C) and get_user_company(user) is None:
            raise ValueError("Only company and individual customer accounts can be referred.")
        customer_type = Referral(account_type=user.role or "").customer_type
        if influencer.rate_for(customer_type) is None:
            raise ValueError(
                f"This influencer's agreement does not cover {_type_label(customer_type)} customers."
            )

        with transaction.atomic():
            referral = Referral.objects.create(
                influencer=influencer,
                user=user,
                source=Referral.SOURCE_MANUAL,
                account_type=user.role or "",
                customer_name=_customer_name(user),
                note=note,
                created_by=actor,
            )
            AuditLogService.log(
                user=actor,
                action=AuditLogAction.REFERRAL_ATTACHED,
                category=AuditLogCategory.BILLING,
                description=f"Referral added by admin: {referral.customer_name} -> {influencer.code}",
                resource=referral,
                data={"influencer": influencer.code, "customer_email": user.email, "note": note},
            )
            # The customer may already have paid before the link was fixed:
            # the commission is still for their FIRST purchase.
            CommissionService.evaluate_account(user)
        return referral

    @classmethod
    def reassign(cls, *, referral, influencer, actor, note=""):
        commission = getattr(referral, "commission", None)
        if commission is not None and commission.status in (Commission.PAID, Commission.TO_RECOVER, Commission.RECOVERED):
            raise ValueError("Commission for this customer has already been paid out; it can no longer be moved.")
        if not influencer.is_activated:
            raise ValueError("This influencer's referral link is not active yet (onboarding is not complete).")
        if influencer.email == (referral.user.email or "").lower():
            raise ValueError("An influencer cannot be credited for their own account.")
        rate = influencer.rate_for(referral.customer_type)
        if rate is None:
            raise ValueError(
                f"This influencer's agreement does not cover {_type_label(referral.customer_type)} customers."
            )
        previous = referral.influencer
        with transaction.atomic():
            referral.influencer = influencer
            referral.note = note or referral.note
            referral.save(update_fields=["influencer", "note", "updated_at"])
            if commission is not None and commission.status == Commission.PENDING:
                commission.influencer = influencer
                commission.commission_rate = rate
                commission.amount = commission_amount(commission.purchase_amount, rate)
                commission.save(update_fields=["influencer", "commission_rate", "amount", "updated_at"])
            AuditLogService.log(
                user=actor,
                action=AuditLogAction.REFERRAL_ATTACHED,
                category=AuditLogCategory.BILLING,
                description=f"Referral moved: {referral.customer_name} {previous.code} -> {influencer.code}",
                resource=referral,
                data={"from": previous.code, "to": influencer.code, "note": note},
            )
        return referral


class CommissionService:
    @classmethod
    def first_paid_invoice(cls, user):
        from api.payments.models import Invoice

        return (
            Invoice.objects.filter(_account_users_q(user), status=InvoiceStatus.PAID, amount_paid__gt=0)
            .order_by("paid_at", "created_at", "id")
            .first()
        )

    @classmethod
    def referral_for_user(cls, user):
        """The referral that owns `user`'s purchases - their own, or their
        company admin's when a team member pays."""
        referral = Referral.objects.select_related("influencer").filter(user=user).first()
        if referral is not None:
            return referral
        company = get_user_company(user)
        if company is not None and company.admin_user_id:
            return Referral.objects.select_related("influencer").filter(user_id=company.admin_user_id).first()
        return None

    @classmethod
    def evaluate_account(cls, user):
        """Idempotent: creates the account's one commission from its first
        paid invoice if it is referred and has none yet. Safe to call on
        every invoice save."""
        referral = cls.referral_for_user(user)
        if referral is None or Commission.objects.filter(referral=referral).exists():
            return None
        invoice = cls.first_paid_invoice(referral.user)
        if invoice is None:
            return None

        influencer = referral.influencer
        customer_type = referral.customer_type
        # The rate in force for this customer type when the purchase is
        # recorded; later rate changes never touch it.
        rate = influencer.rate_for(customer_type)
        if rate is None:
            # The agreement doesn't cover this customer type: no commission.
            return None
        amounts = purchase_amounts(invoice)
        base = amounts["collected_amount"]
        purchased_at = invoice.paid_at or invoice.created_at or timezone.now()
        with transaction.atomic():
            commission, created = Commission.objects.get_or_create(
                referral=referral,
                defaults={
                    "influencer": influencer,
                    "invoice": invoice,
                    "payment": cls._payment_for_invoice(invoice),
                    "invoice_number": invoice.number or "",
                    "purchased_at": purchased_at,
                    "customer_type": customer_type,
                    "list_amount": amounts["list_amount"],
                    "discount_amount": amounts["discount_amount"],
                    "discount_label": amounts["discount_label"][:120],
                    "purchase_amount": base,
                    "currency": (invoice.currency or "eur").lower(),
                    "commission_rate": rate,
                    "amount": commission_amount(base, rate),
                    "payable_at": purchased_at + timedelta(days=hold_days()),
                },
            )
        if not created:
            return commission

        cur = commission.currency.upper()
        discount_lines = (
            f"Package price (excluding VAT): {commission.list_amount} {cur}\n"
            f"Customer discount{f' ({commission.discount_label})' if commission.discount_label else ''}: "
            f"-{commission.discount_amount} {cur}\n"
            if commission.discount_amount else ""
        )
        _notify_admins_on_commit(
            f"First purchase: {referral.customer_name} paid {commission.purchase_amount} {cur}",
            f"{referral.customer_name}, referred by {influencer.name} ({influencer.code}), completed their first purchase.\n\n"
            f"Invoice: {commission.invoice_number}\n"
            f"{discount_lines}"
            f"Amount collected (excluding VAT): {commission.purchase_amount} {cur}\n"
            f"Commission ({customer_type} rate): {format_rate(commission.commission_rate)}% = {commission.amount} {cur}\n"
            f"Payable from: {commission.payable_at:%d %b %Y} (after the {hold_days()}-day hold)\n\n"
            f"Pay it manually and mark it as paid in Admin Panel > Influencers.",
        )
        return commission

    @staticmethod
    def _payment_for_invoice(invoice):
        if invoice.stripe_payment_intent_id:
            return invoice.stripe_payment_intent
        if invoice.subscription_id and invoice.paid_at:
            from api.payments.models import Payment

            window = timedelta(days=3)
            return (
                Payment.objects.filter(
                    subscription_id=invoice.subscription_id,
                    created_at__gte=invoice.paid_at - window,
                    created_at__lte=invoice.paid_at + window,
                )
                .order_by("created_at")
                .first()
            )
        return None

    @classmethod
    def handle_payment_refunded(cls, payment):
        """A refunded first purchase earns nothing: unpaid commission is
        cancelled; commission already paid out is flagged to recover."""
        q = Q(payment=payment) | Q(payment__isnull=True, invoice__stripe_payment_intent=payment)
        if payment.subscription_id:
            ref_time = payment.paid_at or payment.created_at
            window = timedelta(days=3)
            q |= Q(
                payment__isnull=True,
                invoice__subscription_id=payment.subscription_id,
                invoice__paid_at__gte=ref_time - window,
                invoice__paid_at__lte=ref_time + window,
            )
        for commission in Commission.objects.select_related("influencer", "referral").filter(q).filter(
            status__in=[Commission.PENDING, Commission.PAID]
        ):
            cls._reverse(commission, reason=f"First purchase refunded (payment {payment.stripe_payment_intent_id}).")

    @classmethod
    def _reverse(cls, commission, *, reason, actor=None):
        was_paid = commission.status == Commission.PAID
        commission.status = Commission.TO_RECOVER if was_paid else Commission.CANCELLED
        commission.cancelled_at = timezone.now()
        commission.status_reason = reason
        commission.save(update_fields=["status", "cancelled_at", "status_reason", "updated_at"])
        AuditLogService.log(
            user=actor,
            action=AuditLogAction.REFERRAL_COMMISSION_CANCELLED,
            category=AuditLogCategory.BILLING,
            description=f"Commission {'to recover' if was_paid else 'cancelled'}: {commission.referral.customer_name} ({commission.influencer.code})",
            resource=commission,
            data={"reason": reason, "amount": str(commission.amount)},
        )
        cur = commission.currency.upper()
        if was_paid:
            subject = f"Commission to recover: {commission.influencer.name}"
            body = (
                f"The first purchase of {commission.referral.customer_name} was refunded after the commission "
                f"of {commission.amount} {cur} had been paid to {commission.influencer.name}.\n\n"
                f"Reason: {reason}\n\nSettle it with the influencer, then mark it as recovered in the Admin Panel."
            )
        else:
            subject = f"Commission cancelled: {commission.referral.customer_name}"
            body = (
                f"The commission of {commission.amount} {cur} for {commission.influencer.name} was cancelled.\n\n"
                f"Reason: {reason}"
            )
        _notify_admins_on_commit(subject, body)
        return commission

    @classmethod
    def cancel(cls, commission, *, actor, reason):
        if commission.status not in (Commission.PENDING,):
            raise ValueError("Only unpaid commission can be cancelled.")
        return cls._reverse(commission, reason=reason or "Cancelled by admin.", actor=actor)

    @classmethod
    def mark_recovered(cls, commission, *, actor, note=""):
        if commission.status != Commission.TO_RECOVER:
            raise ValueError("Only commission flagged 'to recover' can be marked recovered.")
        commission.status = Commission.RECOVERED
        commission.status_reason = (commission.status_reason + ("\n" if commission.status_reason else "") + (note or "Recovered.")).strip()
        commission.save(update_fields=["status", "status_reason", "updated_at"])
        AuditLogService.log(
            user=actor,
            action=AuditLogAction.REFERRAL_COMMISSION_CANCELLED,
            category=AuditLogCategory.BILLING,
            description=f"Commission recovered: {commission.referral.customer_name} ({commission.influencer.code})",
            resource=commission,
            data={"note": note, "amount": str(commission.amount)},
        )
        return commission


class PayoutService:
    @classmethod
    def record(cls, *, influencer, commissions, paid_on, method, reference, note, actor):
        now = timezone.now()
        commissions = list(commissions)
        if not commissions:
            raise ValueError("Select at least one commission.")
        currencies = set()
        for c in commissions:
            if c.influencer_id != influencer.id:
                raise ValueError("Every selected commission must belong to this influencer.")
            if c.status != Commission.PENDING or c.payout_id:
                raise ValueError(f"Commission for {c.referral.customer_name} is not payable (status: {c.get_status_display()}).")
            if c.payable_at > now:
                raise ValueError(
                    f"Commission for {c.referral.customer_name} is still in its hold period until {c.payable_at:%d %b %Y}."
                )
            currencies.add(c.currency)
        if len(currencies) > 1:
            raise ValueError("Pay commissions in different currencies separately.")

        with transaction.atomic():
            locked = list(
                Commission.objects.select_for_update().filter(pk__in=[c.pk for c in commissions], status=Commission.PENDING, payout__isnull=True)
            )
            if len(locked) != len(commissions):
                raise ValueError("Some commissions changed meanwhile - reload and try again.")
            payout = Payout.objects.create(
                influencer=influencer,
                amount=_money(sum((c.amount for c in locked), Decimal("0"))),
                currency=currencies.pop(),
                paid_on=paid_on,
                method=method,
                reference=reference,
                note=note,
                created_by=actor,
            )
            Commission.objects.filter(pk__in=[c.pk for c in locked]).update(
                status=Commission.PAID, payout=payout, updated_at=now,
            )
            AuditLogService.log(
                user=actor,
                action=AuditLogAction.REFERRAL_PAYOUT_RECORDED,
                category=AuditLogCategory.BILLING,
                description=f"Commission payout recorded: {payout.amount} {payout.currency.upper()} to {influencer.code}",
                resource=payout,
                data={
                    "commissions": [str(c.public_id) for c in locked],
                    "paid_on": str(paid_on),
                    "method": method,
                    "reference": reference,
                },
            )
        return payout
