from decimal import Decimal, ROUND_HALF_UP

from django.db import models
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.utils import timezone
import stripe
from api.core.models import TimeStampedModel
from api.core.constants import (
    CompanySize, PaymentStatus, PaymentMethodConstants,
    SubscriptionStatus, BillingInterval, InvoiceStatus, InterviewEvaluationTier,
    PackageRequestStatus, PackageRequestBilling, PackageRequestPaymentMethod
)
from api.accounts.models import User, Company

class Price(TimeStampedModel):
    name = models.CharField(max_length=100)
    stripe_price_id = models.CharField(max_length=100, unique=True)
    stripe_product_id = models.CharField(max_length=100)
    
    target_user_type = models.CharField(
        max_length=10,
        choices=[
            ('B2C', 'Individual'),
            ('B2B', 'Company'),
            ('BOTH', 'Both')
        ],
        default='BOTH',
        help_text="Which user type this plan is available to"
    )
    
    min_company_size = models.CharField(
        max_length=10,
        choices=CompanySize.CHOICES,
        null=True,
        blank=True,
        help_text="Minimum company size required (for B2B plans)"
    )
    
    max_company_size = models.CharField(
        max_length=10,
        choices=CompanySize.CHOICES,
        null=True,
        blank=True,
        help_text="Maximum company size allowed (for B2B plans)"
    )
    
    unit_amount = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)]
    )
    currency = models.CharField(max_length=3, default='usd')
    
    interval = models.CharField(
        max_length=10,
        choices=BillingInterval.CHOICES,
        default=BillingInterval.MONTHLY
    )
    interval_count = models.PositiveIntegerField(default=1)

    billing_type = models.CharField(
        max_length=10,
        choices=[
            ('RECURRING', 'Recurring'),
            ('ONE_TIME', 'One-Time'),
        ],
        default='RECURRING',
        help_text="Whether this package is a recurring subscription or a one-time purchase"
    )

    evaluation_tier = models.CharField(
        max_length=20,
        choices=InterviewEvaluationTier.CHOICES,
        null=True,
        blank=True,
        help_text="Evaluation tier this package grants (Screening/Full/Both)"
    )

    task_observation_enabled = models.BooleanField(
        default=False,
        help_text="Whether this package includes task observation sessions"
    )

    features = models.JSONField(default=dict, blank=True)
    
    feature_limits = models.JSONField(
        default=dict,
        blank=True,
        help_text="Feature limits like candidate_limit, evaluation_limit, team_member_limit"
    )

    slot_grant = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Candidate Assessment Slots granted per period (one-time for B2C, reset on each renewal for B2B). Null = no automated enforcement (e.g. Starter/Enterprise, per-agreement)."
    )

    points_grant = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Points balance granted per period, spent only on optional add-ons, never on the core assessment. Null = no automated enforcement (e.g. Starter/Enterprise, per-agreement)."
    )

    is_active = models.BooleanField(default=True)
    metadata = models.JSONField(default=dict, blank=True)
    
    class Meta:
        verbose_name = "Price"
        verbose_name_plural = "Prices"
        ordering = ['target_user_type', 'unit_amount']
    
    def __str__(self):
        user_type_display = dict(self._meta.get_field('target_user_type').choices).get(self.target_user_type, '')
        return f"{self.name} ({user_type_display}) - {self.currency} {self.unit_amount}/{self.interval}"
    
    def get_formatted_price(self):
        return f"€{self.unit_amount}"
    
    def is_available_for_user(self, user):
        if self.target_user_type == 'BOTH':
            return True
        
        if self.target_user_type == 'B2C' and user.role == 'B2C':
            return True
        
        if self.target_user_type == 'B2B' and user.role in ['B2B', 'B2B_TEAM']:
            if hasattr(user, 'company_profile') and self.min_company_size:
                company = user.company_profile.company
                return self._check_company_size(company)
            return True
        
        return False
    
    def _check_company_size(self, company):
        if not self.min_company_size and not self.max_company_size:
            return True
        
        size_order = ['1-10', '11-50', '51-200', '201-1000', '1000+']
        
        try:
            company_size_index = size_order.index(company.company_size)
            
            if self.min_company_size:
                min_index = size_order.index(self.min_company_size)
                if company_size_index < min_index:
                    return False
            
            if self.max_company_size:
                max_index = size_order.index(self.max_company_size)
                if company_size_index > max_index:
                    return False
            
            return True
        except (ValueError, AttributeError):
            return False

    def get_active_discount(self, at=None):
        """The discount running on this package right now (or at `at`),
        or None. At most one can run at a time (PackageDiscount.clean)."""
        at = at or timezone.now()
        return (
            self.discounts.filter(is_active=True, starts_at__lte=at, ends_at__gt=at)
            .order_by('-starts_at')
            .first()
        )


class Promotion(TimeStampedModel):
    """One promotion managed by the SuperAdmin: the same discount on one or
    more packages (chosen packages, a whole B2C/B2B section, or all).

    The terms here are copied to one PackageDiscount per package, and those
    rows are still the only thing pricing reads (Price.get_active_discount).
    Pausing, ending and cancelling switch the rows off; resuming switches
    them back on. The package prices themselves never change. Every change
    is recorded in PromotionChange.
    """
    ACTIVE = 'ACTIVE'
    PAUSED = 'PAUSED'
    ENDED = 'ENDED'
    CANCELLED = 'CANCELLED'
    STATE_CHOICES = [(ACTIVE, 'Active'), (PAUSED, 'Paused'), (ENDED, 'Ended early'), (CANCELLED, 'Cancelled')]

    SELECTED = 'SELECTED'
    SCOPE_CHOICES = [(SELECTED, 'Chosen packages'), ('B2C', 'All individual packages'),
                     ('B2B', 'All company packages'), ('ALL', 'All packages')]

    label = models.CharField(max_length=100, blank=True)
    discount_type = models.CharField(max_length=10, choices=[('PERCENT', 'Percent off'), ('AMOUNT', 'Fixed amount off')])
    percent_off = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    amount_off = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES, default=SELECTED)
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=ACTIVE, db_index=True)
    # When the promotion was ended early or cancelled (ends_at keeps the
    # planned end, so the record shows both).
    closed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['-starts_at']

    def __str__(self):
        return self.label or f"Promotion {self.public_id}"

    def describe(self):
        if self.discount_type == 'PERCENT':
            return f"{self.percent_off.normalize():f}% off"
        return f"{self.amount_off} off"

    def display_status(self, at=None):
        """RUNNING, SCHEDULED, PAUSED, ENDED or CANCELLED."""
        at = at or timezone.now()
        if self.state == self.CANCELLED:
            return 'CANCELLED'
        if self.state == self.ENDED or at >= self.ends_at:
            return 'ENDED'
        if self.state == self.PAUSED:
            return 'PAUSED'
        if at < self.starts_at:
            return 'SCHEDULED'
        return 'RUNNING'

    def has_started(self, at=None):
        return self.starts_at <= (at or timezone.now())


class PromotionChange(TimeStampedModel):
    """History of a promotion: who did what, when, and what changed."""
    CREATED = 'CREATED'
    EDITED = 'EDITED'
    PAUSED = 'PAUSED'
    RESUMED = 'RESUMED'
    STARTED_NOW = 'STARTED_NOW'
    ENDED = 'ENDED'
    CANCELLED = 'CANCELLED'
    PACKAGE_REMOVED = 'PACKAGE_REMOVED'
    ACTION_CHOICES = [(a, a.replace('_', ' ').title()) for a in (
        CREATED, EDITED, PAUSED, RESUMED, STARTED_NOW, ENDED, CANCELLED, PACKAGE_REMOVED)]

    promotion = models.ForeignKey(Promotion, on_delete=models.CASCADE, related_name='changes')
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    # {field: {"from": old, "to": new}} plus packages_added / packages_removed.
    changes = models.JSONField(default=dict, blank=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['-created_at', '-id']


class PackageDiscount(TimeStampedModel):
    """A time-limited price reduction on one package, set by the SuperAdmin.

    Applies to purchases started between starts_at and ends_at. For a
    recurring package it reduces the FIRST payment only (management
    decision 11 Dec 2026); renewals are charged at the normal price.
    Custom deals (PackageRequest / DealRecord) are priced by hand and are
    never discounted here.
    """
    PERCENT = 'PERCENT'
    AMOUNT = 'AMOUNT'
    TYPE_CHOICES = [(PERCENT, 'Percent off'), (AMOUNT, 'Fixed amount off')]

    # Stripe refuses card charges below EUR 0.50.
    MIN_CHARGE = Decimal('0.50')

    price = models.ForeignKey(Price, on_delete=models.CASCADE, related_name='discounts')
    label = models.CharField(max_length=100, blank=True, help_text="Shown to customers, e.g. 'Launch offer'")
    discount_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    percent_off = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    amount_off = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    is_active = models.BooleanField(default=True, help_text="Switch off to end the discount early")
    stripe_coupon_id = models.CharField(
        max_length=100, blank=True,
        help_text="Single-use-per-subscription Stripe coupon (duration=once), created on first recurring purchase",
    )
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    # A promotion: discounts created together for several packages (chosen
    # packages, a whole B2C/B2B section, or all) share this id, so they can
    # be listed and ended together. Each row still belongs to one package
    # and can be managed on its own; the package's price is never changed.
    campaign = models.UUIDField(null=True, blank=True, db_index=True)
    # The promotion this row carries out (campaign = its public_id).
    promotion = models.ForeignKey(
        Promotion, on_delete=models.SET_NULL, null=True, blank=True, related_name='discounts',
    )
    # Set when the package was taken out of its promotion; the row is kept
    # (switched off) so payments made under it stay explainable.
    removed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-starts_at']
        indexes = [models.Index(fields=['price', 'is_active', 'starts_at', 'ends_at'])]

    def __str__(self):
        return f"{self.price.name}: {self.describe()} ({self.starts_at:%Y-%m-%d} - {self.ends_at:%Y-%m-%d})"

    def describe(self):
        if self.discount_type == self.PERCENT:
            return f"{self.percent_off.normalize():f}% off"
        return f"{self.amount_off} {self.price.currency.upper()} off"

    def is_running(self, at=None):
        at = at or timezone.now()
        return self.is_active and self.starts_at <= at < self.ends_at

    def apply(self, amount):
        """The discounted amount, rounded to cents, never below zero."""
        amount = Decimal(str(amount))
        if self.discount_type == self.PERCENT:
            reduced = amount * (Decimal('100') - self.percent_off) / Decimal('100')
        else:
            reduced = amount - self.amount_off
        return max(reduced, Decimal('0')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def clean(self):
        errors = {}
        if self.discount_type == self.PERCENT:
            if self.percent_off is None or not (Decimal('0') < self.percent_off < Decimal('100')):
                errors['percent_off'] = "Enter a percentage above 0 and below 100."
            self.amount_off = None
        elif self.discount_type == self.AMOUNT:
            if self.amount_off is None or self.amount_off <= 0:
                errors['amount_off'] = "Enter an amount above 0."
            self.percent_off = None
        else:
            errors['discount_type'] = "Choose percent or fixed amount."

        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            errors['ends_at'] = "The end must be after the start."

        if not errors and self.price_id:
            if self.apply(self.price.unit_amount) < self.MIN_CHARGE:
                errors['__all__'] = (
                    f"The discounted price must stay at least {self.MIN_CHARGE} "
                    f"{self.price.currency.upper()} (the card payment minimum)."
                )
            elif self.is_active:
                overlapping = PackageDiscount.objects.filter(
                    price_id=self.price_id, is_active=True,
                    starts_at__lt=self.ends_at, ends_at__gt=self.starts_at,
                ).exclude(pk=self.pk)
                if overlapping.exists():
                    errors['__all__'] = "Another active discount on this package overlaps these dates."
        if errors:
            raise ValidationError(errors)


class Customer(TimeStampedModel):
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='stripe_customer'
    )
    stripe_customer_id = models.CharField(max_length=100, unique=True)
    
    email = models.EmailField()
    name = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=20, blank=True)
    
    default_payment_method_id = models.CharField(
        max_length=100, 
        blank=True,
        help_text="Stripe payment method ID"
    )
    
    metadata = models.JSONField(default=dict, blank=True)
    
    class Meta:
        verbose_name = "Customer"
        verbose_name_plural = "Customers"
        indexes = [
            models.Index(fields=['stripe_customer_id']),
            models.Index(fields=['user']),
        ]
    
    def __str__(self):
        return f"{self.email} - {self.stripe_customer_id}"


class PaymentMethod(TimeStampedModel):
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='payment_methods'
    )
    stripe_payment_method_id = models.CharField(max_length=100, unique=True)
    
    method_type = models.CharField(
        max_length=20,
        choices=PaymentMethodConstants.CHOICES,
        default=PaymentMethodConstants.CARD
    )
    
    card_brand = models.CharField(max_length=50, blank=True)
    card_last4 = models.CharField(max_length=4, blank=True)
    card_exp_month = models.PositiveIntegerField(null=True, blank=True)
    card_exp_year = models.PositiveIntegerField(null=True, blank=True)
    
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    
    billing_details = models.JSONField(default=dict, blank=True)
    
    class Meta:
        verbose_name = "Payment Method"
        verbose_name_plural = "Payment Methods"
        ordering = ['-is_default', '-created_at']
    
    def __str__(self):
        if self.card_brand and self.card_last4:
            return f"{self.card_brand} •••• {self.card_last4}"
        return f"Payment Method {self.stripe_payment_method_id}"


class Subscription(TimeStampedModel):
    """
    Subscription model linked to Stripe
    """
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='subscriptions'
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='subscriptions'
    )
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='subscriptions'
    )
    
    stripe_subscription_id = models.CharField(max_length=100, unique=True)
    stripe_price = models.ForeignKey(
        Price,
        on_delete=models.SET_NULL,
        null=True,
        related_name='subscriptions'
    )
    
    status = models.CharField(
        max_length=20,
        choices=SubscriptionStatus.CHOICES,
        default=SubscriptionStatus.INCOMPLETE
    )
    
    current_period_start = models.DateTimeField()
    current_period_end = models.DateTimeField()
    trial_start = models.DateTimeField(null=True, blank=True)
    trial_end = models.DateTimeField(null=True, blank=True)
    canceled_at = models.DateTimeField(null=True, blank=True)
    
    quantity = models.PositiveIntegerField(default=1)
    
    cancel_at_period_end = models.BooleanField(
        default=False,
        help_text="If true, subscription will cancel at period end"
    )
    
    billing_cycle_anchor = models.DateTimeField(
        null=True, 
        blank=True,
        help_text="The date when the subscription was created"
    )
    
    latest_invoice = models.ForeignKey(
        'Invoice',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+'
    )
    
    default_payment_method = models.ForeignKey(
        'PaymentMethod',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='subscriptions'
    )
    
    current_usage = models.JSONField(
        default=dict,
        blank=True,
        help_text="Current usage counts for candidates, evaluations, team members"
    )
    
    metadata = models.JSONField(default=dict, blank=True)
    
    class Meta:
        verbose_name = "Subscription"
        verbose_name_plural = "Subscriptions"
        indexes = [
            models.Index(fields=['stripe_subscription_id']),
            models.Index(fields=['user', 'status']),
            models.Index(fields=['company', 'status']),
            models.Index(fields=['current_period_end']),
        ]
        ordering = ['-created_at']
    
    def __str__(self):
        user_identifier = self.company.name if self.company else self.user.email
        return f"{user_identifier} - {self.status}"
    
    def save(self, *args, **kwargs):
        if not self.current_period_start:
            self.current_period_start = timezone.now()
        if not self.current_period_end:
            self.current_period_end = timezone.now() + timezone.timedelta(days=30)
        super().save(*args, **kwargs)
    
    def is_active(self):
        status_upper = self.status.upper() if self.status else ''
        return status_upper in [
            SubscriptionStatus.ACTIVE,
            SubscriptionStatus.TRIALING
        ] or self.status in ['active', 'trialing']
    
    def cancel(self, at_period_end=True):
        try:
            import stripe
            from django.conf import settings
            stripe.api_key = settings.STRIPE_SECRET_KEY
            
            stripe_sub = stripe.Subscription.modify(
                self.stripe_subscription_id,
                cancel_at_period_end=at_period_end
            )
            
            self.cancel_at_period_end = at_period_end
            if not at_period_end:
                self.status = SubscriptionStatus.CANCELED
                self.canceled_at = timezone.now()
            
            self.save()
            return True
        except Exception as e:
            print(f"Error canceling subscription: {e}")
            return False
    
    def get_feature_limits(self):
        if self.stripe_price:
            return self.stripe_price.feature_limits
        return {}
    

    def get_usage_percentage(self):
        limits = self.get_feature_limits()
        usage = self.current_usage or {}
        percentages = {}
        
        for key, limit in limits.items():
            if limit and limit > 0:
                used = usage.get(key, 0)
                percentages[key] = {
                    'used': used,
                    'limit': limit,
                    'percentage': (used / limit) * 100 if limit > 0 else 0
                }
        
        return percentages

    def check_usage_limit(self, feature, increment=1):
        limits = self.get_feature_limits()
        if not limits or feature not in limits:
            return True
        
        limit = limits.get(feature, 0)
        if limit <= 0:
            return True
        
        current = self.current_usage.get(feature, 0)
        return (current + increment) <= limit

    def increment_usage(self, feature, increment=1):
        if self.check_usage_limit(feature, increment):
            current = self.current_usage.get(feature, 0)
            self.current_usage[feature] = current + increment
            self.save(update_fields=['current_usage'])
            return True
        return False
    
    def decrement_usage(self, feature, decrement=1):
        current = self.current_usage.get(feature, 0)
        self.current_usage[feature] = max(0, current - decrement)
        self.save(update_fields=['current_usage'])
        
class Payment(TimeStampedModel):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='payments'
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='payments'
    )
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='payments'
    )
    subscription = models.ForeignKey(
        Subscription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='payments'
    )
    
    stripe_payment_intent_id = models.CharField(
        max_length=100, 
        unique=True,
        db_index=True
    )
    stripe_payment_method = models.ForeignKey(
        PaymentMethod,
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    
    amount = models.DecimalField(
        max_digits=10, 
        decimal_places=2,
        validators=[MinValueValidator(0)]
    )
    currency = models.CharField(max_length=3, default='eur')
    status = models.CharField(
        max_length=20,
        choices=PaymentStatus.CHOICES,
        default=PaymentStatus.PENDING
    )
    
    payment_method_type = models.CharField(
        max_length=20,
        choices=PaymentMethodConstants.CHOICES,
        default=PaymentMethodConstants.CARD
    )
    
    receipt_url = models.URLField(blank=True)
    receipt_number = models.CharField(max_length=100, blank=True)
    
    paid_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)
    
    metadata = models.JSONField(default=dict, blank=True)
    
    class Meta:
        verbose_name = "Payment"
        verbose_name_plural = "Payments"
        indexes = [
            models.Index(fields=['stripe_payment_intent_id']),
            models.Index(fields=['user', 'status']),
            models.Index(fields=['created_at']),
        ]
        ordering = ['-created_at']
    
    def __str__(self):
        return f"Payment {self.stripe_payment_intent_id} - {self.amount} {self.currency}"


class PackageBalance(TimeStampedModel):
    """
    Tracks a Candidate Assessment Slots or Points balance for a package owner
    (a B2C user or a B2B company). Slots and points are two fully independent
    balances - never converted between each other.

    B2B: one row per (owner_company, balance_type), reset in place to the
    plan's fixed amount on every renewal - no rollover.
    B2C: one row per one-time purchase (source_payment set); multiple
    purchases accumulate as separate rows, consumed oldest-first. Valid for
    12 months from purchase (expires_at) per the approved B2C policy - rows
    purchased before that policy shipped have expires_at=None (never
    expires, grandfathered).
    """
    SLOTS = 'SLOTS'
    POINTS = 'POINTS'
    BALANCE_TYPE_CHOICES = [
        (SLOTS, 'Assessment Slots'),
        (POINTS, 'Points'),
    ]

    owner_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='package_balances'
    )
    owner_company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='package_balances'
    )
    balance_type = models.CharField(max_length=10, choices=BALANCE_TYPE_CHOICES)

    source_subscription = models.ForeignKey(
        Subscription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='package_balances'
    )
    source_payment = models.ForeignKey(
        Payment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='package_balances'
    )

    fixed_amount = models.PositiveIntegerField(
        help_text="The grant/reset amount from Price at the time this row was created or last reset."
    )
    current_balance = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="B2C one-time purchases only (12-month validity policy). Null = never expires "
                   "- always true for B2B rows (reset every period), and for B2C rows purchased "
                   "before this policy shipped (not backfilled, so existing purchases aren't "
                   "retroactively revoked)."
    )

    class Meta:
        verbose_name = "Package Balance"
        verbose_name_plural = "Package Balances"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(owner_user__isnull=False) | models.Q(owner_company__isnull=False),
                name='package_balance_has_owner'
            ),
            models.UniqueConstraint(
                fields=['owner_company', 'balance_type'],
                condition=models.Q(owner_company__isnull=False),
                name='uniq_b2b_balance_per_company_type'
            ),
        ]
        indexes = [
            models.Index(fields=['owner_user', 'balance_type']),
            models.Index(fields=['owner_company', 'balance_type']),
        ]

    def __str__(self):
        owner = self.owner_company.name if self.owner_company else self.owner_user.email
        return f"{owner} - {self.balance_type} - {self.current_balance}/{self.fixed_amount}"


class BalanceTransaction(TimeStampedModel):
    """Audit ledger for every PackageBalance change (grant/consume/reset/admin adjustment)."""
    GRANT = 'GRANT'
    CONSUME = 'CONSUME'
    RESET = 'RESET'
    ADMIN_ADJUST = 'ADMIN_ADJUST'
    RESERVE = 'RESERVE'
    RELEASE = 'RELEASE'
    REFUND = 'REFUND'
    CERT_REUSE = 'CERT_REUSE'
    TRANSACTION_TYPE_CHOICES = [
        (GRANT, 'Grant'),
        (CONSUME, 'Consume'),
        (RESET, 'Reset'),
        (ADMIN_ADJUST, 'Admin Adjustment'),
        (RESERVE, 'Reserve'),
        (RELEASE, 'Release'),
        (REFUND, 'Refund'),
        (CERT_REUSE, 'Certificate Reuse'),
    ]

    balance = models.ForeignKey(
        PackageBalance,
        on_delete=models.CASCADE,
        related_name='transactions'
    )
    transaction_type = models.CharField(max_length=15, choices=TRANSACTION_TYPE_CHOICES)
    amount = models.IntegerField(help_text="Signed: positive for GRANT/RESET, negative for CONSUME")
    balance_after = models.PositiveIntegerField()
    reference = models.CharField(
        max_length=255,
        blank=True,
        help_text='e.g. "session:<public_id>", "addon:<addon_code>", "subscription:<stripe_subscription_id>"'
    )
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+'
    )
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Balance Transaction"
        verbose_name_plural = "Balance Transactions"
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['balance', '-created_at']),
        ]

    def __str__(self):
        return f"{self.transaction_type} {self.amount} -> {self.balance_after}"


class AddonRequest(TimeStampedModel):
    """A Points reservation for one add-on request (Package Architecture
    Sign-Off, Section 5): Reserve on request, Consume only on successful
    delivery, Release on cancel/reject/fail/timeout.

    A reservation deducts PackageBalance.current_balance immediately (via
    the same _consume_b2b/_consume_b2c path as any other spend, tagged with
    a RESERVE BalanceTransaction), so current_balance already reflects
    Total - Consumed - Reserved at all times. Confirming just marks this
    request CONSUMED (no further balance change - the deduction already
    happened). Releasing credits that deduction back and marks it RELEASED.
    """
    RESERVED = 'RESERVED'
    CONSUMED = 'CONSUMED'
    RELEASED = 'RELEASED'
    STATUS_CHOICES = [
        (RESERVED, 'Reserved'),
        (CONSUMED, 'Consumed'),
        (RELEASED, 'Released'),
    ]

    owner_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='addon_requests'
    )
    owner_company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='addon_requests'
    )
    addon_code = models.CharField(max_length=64)
    points_cost = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=RESERVED)
    resolved_at = models.DateTimeField(null=True, blank=True)
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+'
    )

    class Meta:
        verbose_name = "Add-on Request"
        verbose_name_plural = "Add-on Requests"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(owner_user__isnull=False) | models.Q(owner_company__isnull=False),
                name='addon_request_has_owner'
            ),
        ]
        indexes = [
            models.Index(fields=['owner_user', 'status']),
            models.Index(fields=['owner_company', 'status']),
        ]

    def __str__(self):
        owner = self.owner_company.name if self.owner_company else self.owner_user.email
        return f"{owner} - {self.addon_code} - {self.status}"


class SlotReservation(TimeStampedModel):
    """A Candidate Assessment Slot reservation for one scheduled interview
    session (Gap #2 Resolution - Slot Reservation Lifecycle spec):
    Reserve at scheduling, Consume at session start, Release on
    cancellation or invite expiry. No confirmed/scheduled session may
    exist without a successful reservation - this closes the scheduling
    gap by construction, mirroring the already-approved AddonRequest
    (Points) Reserve/Consume/Release pattern.

    Reserving deducts PackageBalance.current_balance immediately (via the
    same _consume_b2b/_consume_b2c path as any other spend, tagged with a
    RESERVE BalanceTransaction), so current_balance already reflects
    Total - Consumed - Reserved at all times. Consuming just marks this
    reservation CONSUMED (no further balance change - the deduction
    already happened, and it is permanent). Releasing credits that
    deduction back and marks it RELEASED.
    """
    RESERVED = 'RESERVED'
    CONSUMED = 'CONSUMED'
    RELEASED = 'RELEASED'
    STATUS_CHOICES = [
        (RESERVED, 'Reserved'),
        (CONSUMED, 'Consumed'),
        (RELEASED, 'Released'),
    ]

    owner_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='slot_reservations'
    )
    owner_company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='slot_reservations'
    )
    session = models.OneToOneField(
        "interview_sessions.InterviewSession",
        on_delete=models.CASCADE,
        related_name='slot_reservation'
    )
    candidate = models.ForeignKey(
        "candidates.Candidate",
        on_delete=models.CASCADE,
        related_name='slot_reservations'
    )
    balance = models.ForeignKey(
        PackageBalance,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='slot_reservations',
        help_text="The specific PackageBalance row this Slot was drawn from."
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=RESERVED)
    resolved_at = models.DateTimeField(null=True, blank=True)
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+'
    )

    class Meta:
        verbose_name = "Slot Reservation"
        verbose_name_plural = "Slot Reservations"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(owner_user__isnull=False) | models.Q(owner_company__isnull=False),
                name='slot_reservation_has_owner'
            ),
        ]
        indexes = [
            models.Index(fields=['owner_user', 'status']),
            models.Index(fields=['owner_company', 'status']),
            models.Index(fields=['status']),
        ]

    def __str__(self):
        owner = self.owner_company.name if self.owner_company else self.owner_user.email
        return f"{owner} - session {self.session_id} - {self.status}"


class DealRecord(TimeStampedModel):
    """The source of truth for a negotiated Custom Enterprise / Starter /
    Trial deal ("How Custom / Per Agreement Works" memo). Ops/Sales creates
    this with the agreed Slots/Points/price BEFORE any Stripe setup exists -
    Stripe is never the source of entitlement volume for a custom deal.

    One-to-one with Price rather than linked from Subscription: Ops always
    mints a dedicated Product+Price per customer for a custom deal, so this
    is the real-world cardinality, and it means entitlement resolution only
    needs to follow the existing subscription.stripe_price relationship
    (see EntitlementService._resolve_grant) - no schema change needed on
    Subscription or Company.
    """
    ENTERPRISE = 'ENTERPRISE'
    STARTER = 'STARTER'
    FREE_TRIAL = 'FREE_TRIAL'
    CUSTOM_PAID_TRIAL = 'CUSTOM_PAID_TRIAL'
    DEAL_TYPE_CHOICES = [
        (ENTERPRISE, 'Enterprise'),
        (STARTER, 'Starter (Per Agreement)'),
        (FREE_TRIAL, 'Free Trial'),
        (CUSTOM_PAID_TRIAL, 'Custom Paid Trial'),
    ]

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name='deal_records'
    )
    price = models.OneToOneField(
        Price,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='deal_record',
        help_text="Set once Ops has created the companion Stripe Product/Price for this deal."
    )
    deal_type = models.CharField(max_length=20, choices=DEAL_TYPE_CHOICES)

    slot_grant = models.PositiveIntegerField(null=True, blank=True, help_text="None = still undefined, no default assumed")
    points_grant = models.PositiveIntegerField(null=True, blank=True)
    unit_amount = models.DecimalField(max_digits=10, decimal_places=2, help_text="Agreed price - 0 for a Free Trial")
    currency = models.CharField(max_length=3, default='eur')
    rollover_allowed = models.BooleanField(
        default=False,
        help_text="Whether unused Slots/Points carry forward on renewal - default no rollover unless the Addendum states rollover"
    )

    addendum_reference = models.CharField(max_length=255, blank=True, help_text="Signed Addendum / contract reference")
    confirmation_note = models.TextField(blank=True, help_text="Lightweight internal confirmation record (e.g. for a Free Trial, no formal Addendum required)")
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+'
    )

    class Meta:
        verbose_name = "Deal Record"
        verbose_name_plural = "Deal Records"
        indexes = [
            models.Index(fields=['company', 'deal_type']),
        ]

    def __str__(self):
        return f"{self.company.name} - {self.deal_type} - {self.slot_grant} slots"


class PackageRequest(TimeStampedModel):
    """A B2B company's self-submitted ask for a Starter or Enterprise deal.
    This is a starting request, not a binding offer - the requested
    slot/points figures are what the company is asking for, never what
    gets granted automatically. The reviewing SuperAdmin sets the actual
    negotiated terms (which may differ from the ask) at approval time,
    same as any other custom deal ("How Custom / Per Agreement Works"
    memo).

    Approving a request does NOT grant anything by itself - it generates a
    Stripe Payment Link for the SuperAdmin's agreed amount and emails it to
    the requester. The real DealRecord (and the Price/Subscription pair
    that makes it consumable - see EntitlementService._resolve_grant) is
    only created once Stripe confirms payment, via
    PackageRequestService.activate_after_payment, called from the
    payment_intent.succeeded / customer.subscription.created webhook
    handlers.
    """
    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name='package_requests'
    )
    requested_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='+'
    )
    deal_type = models.CharField(
        max_length=20,
        choices=[
            (DealRecord.STARTER, 'Starter (Per Agreement)'),
            (DealRecord.ENTERPRISE, 'Enterprise'),
        ],
    )
    requested_slot_grant = models.PositiveIntegerField(null=True, blank=True)
    requested_points_grant = models.PositiveIntegerField(null=True, blank=True)
    message = models.TextField(blank=True, help_text="Requester's context/justification for this ask")

    status = models.CharField(max_length=10, choices=PackageRequestStatus.CHOICES, default=PackageRequestStatus.PENDING)
    decision_reason = models.TextField(blank=True, help_text="Required when denying; optional note when approving")
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+'
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    deal_record = models.OneToOneField(
        DealRecord,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='source_request',
        help_text="The DealRecord created once payment is confirmed - null while PENDING or APPROVED-awaiting-payment"
    )

    # Set at approval time (the SuperAdmin's agreed terms - not necessarily
    # equal to requested_slot_grant/requested_points_grant above), carried
    # forward to the DealRecord created in activate_after_payment once paid.
    billing_type = models.CharField(max_length=10, choices=PackageRequestBilling.CHOICES, blank=True)
    approved_slot_grant = models.PositiveIntegerField(null=True, blank=True)
    approved_points_grant = models.PositiveIntegerField(null=True, blank=True)
    unit_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, default='eur', blank=True)
    rollover_allowed = models.BooleanField(default=False)
    addendum_reference = models.CharField(max_length=255, blank=True)

    stripe_product_id = models.CharField(max_length=255, blank=True, help_text="Ad-hoc Stripe Product created for this deal's Payment Link")
    stripe_price_id = models.CharField(max_length=255, blank=True, help_text="Ad-hoc Stripe Price created for this deal's Payment Link")
    stripe_payment_link_id = models.CharField(max_length=255, blank=True)
    stripe_payment_link_url = models.URLField(blank=True, max_length=500)
    paid_at = models.DateTimeField(null=True, blank=True)

    # How this request was actually paid - set automatically to STRIPE once
    # the Payment Link's payment is confirmed by webhook, or to
    # BANK_TRANSFER only by a SuperAdmin/Ops manual confirmation (see
    # PackageRequestService.confirm_bank_transfer). confirmed_by/
    # confirmed_at are only ever set for the manual path - Stripe
    # confirmation has no human actor, same reasoning as reviewed_by above
    # being null until a human actually reviews the request.
    payment_method = models.CharField(max_length=20, choices=PackageRequestPaymentMethod.CHOICES, blank=True)
    confirmed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        help_text="Who manually confirmed a bank-transfer payment - null for Stripe-confirmed payments."
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)

    invoice = models.OneToOneField(
        'Invoice',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='source_package_request',
        help_text="Created OPEN/unpaid at approval (with the Pay Online link as its hosted_invoice_url), updated to PAID once activate_after_payment runs"
    )

    class Meta:
        verbose_name = "Package Request"
        verbose_name_plural = "Package Requests"
        indexes = [
            models.Index(fields=['company', 'status']),
            models.Index(fields=['status']),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.company.name} - {self.deal_type} - {self.status}"


def invoice_pdf_upload_to(instance, filename):
    return f"invoices/{instance.user_id}/{instance.stripe_invoice_id}.pdf"


class Invoice(TimeStampedModel):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='invoices'
    )
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='invoices'
    )
    subscription = models.ForeignKey(
        Subscription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoices'
    )
    
    stripe_invoice_id = models.CharField(max_length=100, unique=True)
    stripe_payment_intent = models.ForeignKey(
        Payment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='invoices'
    )
    
    number = models.CharField(max_length=100)
    status = models.CharField(
        max_length=20,
        choices=InvoiceStatus.CHOICES,
        default=InvoiceStatus.DRAFT
    )
    
    amount_due = models.DecimalField(max_digits=10, decimal_places=2)
    amount_paid = models.DecimalField(max_digits=10, decimal_places=2)
    amount_remaining = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default='eur')
    
    due_date = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    
    invoice_pdf = models.URLField(blank=True)
    
    metadata = models.JSONField(default=dict, blank=True)
    hosted_invoice_url = models.URLField(blank=True)

    local_pdf_file = models.FileField(upload_to=invoice_pdf_upload_to, null=True, blank=True)
    pdf_render_snapshot = models.JSONField(
        default=dict,
        blank=True,
        help_text="Exact context local_pdf_file was rendered from - a later "
                   "regeneration (e.g. a template fix) reproduces this PDF from "
                   "this stored snapshot rather than live (possibly since-changed) "
                   "profile data. See api/payments/invoice_services.py.",
    )
    pdf_hash = models.CharField(max_length=64, blank=True)

    class Meta:
        verbose_name = "Invoice"
        verbose_name_plural = "Invoices"
        indexes = [
            models.Index(fields=['stripe_invoice_id']),
            models.Index(fields=['user', 'status']),
        ]
        ordering = ['-created_at']
    
    def __str__(self):
        return f"Invoice {self.number} - {self.status}"


class ProcessedStripeEvent(TimeStampedModel):
    """Dedup record for inbound Stripe webhooks. Stripe explicitly documents
    that a webhook may be delivered more than once for the same event
    (retries, manual replays from the dashboard) - handlers like
    EntitlementService.reset_b2b_balances() reset a balance to the plan's
    full grant amount unconditionally, so reprocessing the same
    invoice.payment_succeeded event would wipe out whatever the company
    had already consumed since the first delivery. StripeWebhookView
    checks this table before calling into StripeService.handle_webhook_event,
    and removes the row again if that call raises, so a genuine failure
    (as opposed to a harmless redelivery of an already-handled event)
    still allows Stripe's automatic retry to actually reprocess."""

    stripe_event_id = models.CharField(max_length=255, unique=True)
    event_type = models.CharField(max_length=100)

    class Meta:
        verbose_name = "Processed Stripe Event"
        verbose_name_plural = "Processed Stripe Events"
        indexes = [
            models.Index(fields=['stripe_event_id']),
        ]

    def __str__(self):
        return f"{self.event_type} ({self.stripe_event_id})"

class PaymentShortLink(TimeStampedModel):
    """A short, stable link (https://api.meritlense.com/p/<code>) that
    redirects to a long payment or invoice URL - emails show a "Pay now"
    button and this short link instead of the full Stripe URL. Only server
    code creates these, and only for allow-listed hosts (see
    api/payments/short_links.py), so the redirect is never open to
    arbitrary targets."""

    code = models.CharField(max_length=16, unique=True)
    target_url = models.URLField(max_length=2000)
    purpose = models.CharField(max_length=40, blank=True)
    click_count = models.PositiveIntegerField(default=0)
    last_clicked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Payment Short Link"
        verbose_name_plural = "Payment Short Links"
        indexes = [
            models.Index(fields=['target_url']),
        ]

    def __str__(self):
        return f"{self.code} -> {self.target_url}"


class OwnerNotificationMarker(TimeStampedModel):
    """Records that a one-time account notification has been sent, so it
    isn't repeated on every attempt. For example, the "no Assessment Slots
    available" email goes out once per account; the marker is cleared when
    that account next schedules an interview successfully (i.e. after it
    has paid for Slots), so a later shortage notifies again once."""

    NO_SLOTS_AVAILABLE = "NO_SLOTS_AVAILABLE"
    KIND_CHOICES = [(NO_SLOTS_AVAILABLE, "No Assessment Slots available")]

    kind = models.CharField(max_length=40, choices=KIND_CHOICES)
    owner_key = models.CharField(max_length=64, help_text='"COMPANY:<id>" or "USER:<id>"')

    class Meta:
        verbose_name = "Owner Notification Marker"
        verbose_name_plural = "Owner Notification Markers"
        constraints = [
            models.UniqueConstraint(fields=["kind", "owner_key"], name="unique_owner_notification_marker"),
        ]

    def __str__(self):
        return f"{self.kind} - {self.owner_key}"
