"""Influencer Referral & Commission (admin-only).

An admin registers an Influencer with their own commission %, shares the
influencer's link or QR code, and the platform:

- links a NEW account to the influencer when it registers through that link
  (Referral - one per account, never re-attributed);
- creates ONE Commission when that account's first purchase is paid (the
  earliest PAID invoice with a positive amount - renewals, upgrades and
  later purchases never earn anything);
- holds it for COMMISSION_HOLD_DAYS (refund window), after which it is
  payable, until an admin records a manual Payout against it.

Money never moves through the platform: a Payout only records what
MeritLense paid outside it (date, method, reference).
"""
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from api.core.models import TimeStampedModel


class Influencer(TimeStampedModel):
    name = models.CharField(max_length=150)
    email = models.EmailField(unique=True)
    phone = models.CharField(max_length=40, blank=True)
    code = models.CharField(
        max_length=32,
        unique=True,
        help_text="The ?ref= value in the influencer's link. Stored upper-case; matched case-insensitively.",
    )
    commission_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01")), MaxValueValidator(Decimal("100.00"))],
        help_text="Percent of the first purchase (excluding VAT). A change applies to later purchases only.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="A paused influencer gets no new referrals; what is already recorded stays.",
    )
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f"{self.name} ({self.code})"

    def save(self, *args, **kwargs):
        self.code = (self.code or "").strip().upper()
        self.email = (self.email or "").strip().lower()
        super().save(*args, **kwargs)

    @property
    def referral_url(self):
        base = (settings.FRONTEND_URL or "https://meritlense.com").rstrip("/")
        return f"{base}/?ref={self.code}"


class Referral(TimeStampedModel):
    SOURCE_LINK = "LINK"
    SOURCE_MANUAL = "MANUAL"
    SOURCE_CHOICES = [(SOURCE_LINK, "Referral link"), (SOURCE_MANUAL, "Added by admin")]

    influencer = models.ForeignKey(Influencer, on_delete=models.PROTECT, related_name='referrals')
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='referral')
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default=SOURCE_LINK)
    account_type = models.CharField(max_length=20, blank=True, help_text="The account's role when it was referred (B2B / B2C).")
    customer_name = models.CharField(
        max_length=255, blank=True,
        help_text="Company or person name at the time of referral - kept for statements even if the account changes.",
    )
    note = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.customer_name or self.user_id} via {self.influencer.code}"


class Payout(TimeStampedModel):
    METHOD_BANK_TRANSFER = "BANK_TRANSFER"
    METHOD_OTHER = "OTHER"
    METHOD_CHOICES = [(METHOD_BANK_TRANSFER, "Bank transfer"), (METHOD_OTHER, "Other")]

    influencer = models.ForeignKey(Influencer, on_delete=models.PROTECT, related_name='payouts')
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default='eur')
    paid_on = models.DateField()
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default=METHOD_BANK_TRANSFER)
    reference = models.CharField(max_length=120, blank=True, help_text="e.g. the bank transaction ID.")
    note = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        ordering = ['-paid_on', '-created_at']

    def __str__(self):
        return f"Payout {self.amount} {self.currency.upper()} to {self.influencer.code} on {self.paid_on}"


class Commission(TimeStampedModel):
    # Stored states. "Payable" is not stored: a PENDING commission whose hold
    # has ended is payable (see effective_status) - so nothing has to run on
    # a schedule for commissions to become payable.
    PENDING = "PENDING"
    PAID = "PAID"
    CANCELLED = "CANCELLED"
    TO_RECOVER = "TO_RECOVER"
    RECOVERED = "RECOVERED"
    STATUS_CHOICES = [
        (PENDING, "Pending"),
        (PAID, "Paid"),
        (CANCELLED, "Cancelled"),
        (TO_RECOVER, "Paid - to recover"),
        (RECOVERED, "Recovered"),
    ]
    PAYABLE = "PAYABLE"  # derived only

    referral = models.OneToOneField(Referral, on_delete=models.CASCADE, related_name='commission')
    influencer = models.ForeignKey(Influencer, on_delete=models.PROTECT, related_name='commissions')
    invoice = models.OneToOneField(
        'payments.Invoice', on_delete=models.SET_NULL, null=True, blank=True, related_name='referral_commission',
    )
    payment = models.ForeignKey(
        'payments.Payment', on_delete=models.SET_NULL, null=True, blank=True, related_name='referral_commissions',
    )
    invoice_number = models.CharField(max_length=100, blank=True)
    purchased_at = models.DateTimeField()
    purchase_amount = models.DecimalField(max_digits=10, decimal_places=2, help_text="Excluding VAT.")
    currency = models.CharField(max_length=3, default='eur')
    commission_rate = models.DecimalField(max_digits=5, decimal_places=2, help_text="Snapshot of the influencer's % at purchase.")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    payable_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING)
    payout = models.ForeignKey(Payout, on_delete=models.SET_NULL, null=True, blank=True, related_name='commissions')
    cancelled_at = models.DateTimeField(null=True, blank=True)
    status_reason = models.TextField(blank=True)

    class Meta:
        ordering = ['-purchased_at']
        indexes = [models.Index(fields=['influencer', 'status'])]

    def __str__(self):
        return f"Commission {self.amount} {self.currency.upper()} for {self.influencer.code}"

    @property
    def effective_status(self):
        if self.status == self.PENDING and self.payable_at <= timezone.now():
            return self.PAYABLE
        return self.status
