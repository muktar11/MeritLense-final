"""Influencer Referral & Commission (admin-only).

An admin registers an Influencer with their own commission rates - one for
company (B2B) customers and one for individual (B2C) customers; an
agreement may cover one type or both - shares the influencer's link or QR
code, and the platform:

- links a NEW account to the influencer when it registers through that link
  (Referral - one per account, never re-attributed);
- creates ONE Commission when that account's first purchase is paid (the
  earliest PAID invoice with a positive amount - renewals, upgrades and
  later purchases never earn anything), at the rate for the account's type
  (B2B / B2C) and on the amount actually collected after any discount,
  excluding VAT; a type the agreement doesn't cover earns nothing;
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


CUSTOMER_B2B = "B2B"
CUSTOMER_B2C = "B2C"
CUSTOMER_TYPE_CHOICES = [(CUSTOMER_B2B, "Company (B2B)"), (CUSTOMER_B2C, "Individual (B2C)")]


def format_rate(rate):
    """10.00 -> "10", 7.50 -> "7.5"."""
    return format(Decimal(rate).normalize(), "f")


def rates_display(b2b, b2c):
    """e.g. "B2B 10% · B2C 5%", or "B2B 10% (B2C not covered)"."""
    parts = []
    if b2b is not None:
        parts.append(f"B2B {format_rate(b2b)}%")
    if b2c is not None:
        parts.append(f"B2C {format_rate(b2c)}%")
    if not parts:
        return "No customer type covered"
    if len(parts) == 1:
        missing = "B2C" if b2b is not None else "B2B"
        return f"{parts[0]} ({missing} not covered)"
    return " · ".join(parts)


class Influencer(TimeStampedModel):
    # Onboarding (see onboarding.py). The link and QR code work only once
    # the record is ACTIVE: identity and bank details approved, agreement
    # signed by the influencer and by MeritLense. DIRECT = added before
    # onboarding existed (5 Dec 2026 release); those keep working as before.
    INVITED = "INVITED"
    PENDING_REVIEW = "PENDING_REVIEW"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    REJECTED = "REJECTED"
    AWAITING_INFLUENCER_SIGNATURE = "AWAITING_INFLUENCER_SIGNATURE"
    AWAITING_COMPANY_SIGNATURE = "AWAITING_COMPANY_SIGNATURE"
    ACTIVE = "ACTIVE"
    DIRECT = "DIRECT"
    ONBOARDING_CHOICES = [
        (INVITED, "Invited"),
        (PENDING_REVIEW, "Pending review"),
        (CHANGES_REQUESTED, "Changes requested"),
        (REJECTED, "Rejected"),
        (AWAITING_INFLUENCER_SIGNATURE, "Awaiting influencer signature"),
        (AWAITING_COMPANY_SIGNATURE, "Awaiting MeritLense signature"),
        (ACTIVE, "Active"),
        (DIRECT, "Added directly (before onboarding)"),
    ]
    ACTIVATED_STATUSES = (ACTIVE, DIRECT)

    name = models.CharField(max_length=150)
    email = models.EmailField(unique=True)
    phone = models.CharField(max_length=40, blank=True)
    code = models.CharField(
        max_length=32,
        unique=True,
        help_text="The ?ref= value in the influencer's link. Stored upper-case; matched case-insensitively.",
    )
    # Rates per customer type. Blank = the agreement does not cover that
    # type: such a referral is still recorded but earns no commission. A
    # change applies to later purchases only (each Commission keeps the rate
    # it was earned at).
    b2b_commission_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01")), MaxValueValidator(Decimal("100.00"))],
        help_text="Percent of a company (B2B) customer's first purchase, after any discount, excluding VAT.",
    )
    b2c_commission_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01")), MaxValueValidator(Decimal("100.00"))],
        help_text="Percent of an individual (B2C) customer's first purchase, after any discount, excluding VAT.",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="A paused influencer gets no new referrals; what is already recorded stays.",
    )
    onboarding_status = models.CharField(max_length=40, choices=ONBOARDING_CHOICES, default=INVITED, db_index=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f"{self.name} ({self.code})"

    @property
    def is_activated(self):
        return self.onboarding_status in self.ACTIVATED_STATUSES

    @property
    def link_is_live(self):
        return self.is_activated and self.is_active

    def save(self, *args, **kwargs):
        self.code = (self.code or "").strip().upper()
        self.email = (self.email or "").strip().lower()
        super().save(*args, **kwargs)

    def rate_for(self, customer_type):
        """The rate for a B2B / B2C customer, or None if not covered."""
        return self.b2b_commission_rate if customer_type == CUSTOMER_B2B else self.b2c_commission_rate

    @property
    def coverage(self):
        """BOTH, B2B or B2C - which customer types the agreement covers."""
        b2b, b2c = self.b2b_commission_rate is not None, self.b2c_commission_rate is not None
        return "BOTH" if b2b and b2c else CUSTOMER_B2B if b2b else CUSTOMER_B2C if b2c else ""

    @property
    def rates_display(self):
        return rates_display(self.b2b_commission_rate, self.b2c_commission_rate)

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

    @property
    def customer_type(self):
        """B2B for a company account (admin or team member), else B2C."""
        return CUSTOMER_B2B if self.account_type in ("B2B", "B2B_TEAM_MEMBER") else CUSTOMER_B2C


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
    customer_type = models.CharField(
        max_length=3, choices=CUSTOMER_TYPE_CHOICES, blank=True,
        help_text="B2B or B2C: which of the influencer's rates applied.",
    )
    list_amount = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        help_text="Package price before any discount, excluding VAT.",
    )
    discount_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0.00"),
        help_text="Customer discount on this purchase (e.g. a promotion).",
    )
    discount_label = models.CharField(max_length=120, blank=True)
    purchase_amount = models.DecimalField(
        max_digits=10, decimal_places=2,
        help_text="Amount actually collected, after any discount, excluding VAT - the commission base.",
    )
    currency = models.CharField(max_length=3, default='eur')
    commission_rate = models.DecimalField(
        max_digits=5, decimal_places=2,
        help_text="Snapshot of the influencer's rate for this customer type at purchase.",
    )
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


# --- Onboarding --------------------------------------------------------------

def _id_document_path(instance, filename):
    return f"influencers/{instance.influencer.public_id}/identity/{timezone.now():%Y%m%d%H%M%S}.bin"


def _agreement_path(instance, filename):
    return f"influencers/{instance.influencer.public_id}/agreements/{filename}"


def _private_storage():
    from .secure_files import private_storage

    return private_storage()


class InfluencerProfile(TimeStampedModel):
    """What the influencer submitted through their registration link. The
    identity document and IBAN / extra payment details are encrypted (see
    secure_files). The commission rate is never here: only an admin sets it,
    on the Influencer."""

    SECTION_PENDING = "PENDING"
    SECTION_APPROVED = "APPROVED"
    SECTION_CHANGES = "CHANGES_REQUESTED"
    SECTION_REJECTED = "REJECTED"
    SECTION_CHOICES = [
        (SECTION_PENDING, "Pending review"),
        (SECTION_APPROVED, "Approved"),
        (SECTION_CHANGES, "Changes requested"),
        (SECTION_REJECTED, "Rejected"),
    ]

    DOC_PASSPORT = "PASSPORT"
    DOC_NATIONAL_ID = "NATIONAL_ID"
    DOC_RESIDENCE_PERMIT = "RESIDENCE_PERMIT"
    DOC_CHOICES = [
        (DOC_PASSPORT, "Passport"),
        (DOC_NATIONAL_ID, "National identity card"),
        (DOC_RESIDENCE_PERMIT, "Residence permit"),
    ]

    influencer = models.OneToOneField(Influencer, on_delete=models.CASCADE, related_name="profile")

    # Identity
    full_legal_name = models.CharField(max_length=200)
    nationality = models.CharField(max_length=100)
    country_of_residence = models.CharField(max_length=100)
    email = models.EmailField()
    phone = models.CharField(max_length=40)
    id_document_type = models.CharField(max_length=30, choices=DOC_CHOICES)
    id_document = models.FileField(storage=_private_storage, upload_to=_id_document_path, max_length=255)
    id_document_name = models.CharField(max_length=255, blank=True)
    id_document_content_type = models.CharField(max_length=100, blank=True)
    id_document_size = models.PositiveIntegerField(default=0)
    id_document_sha256 = models.CharField(max_length=64, blank=True)

    # Bank
    bank_account_holder = models.CharField(max_length=200)
    bank_name = models.CharField(max_length=200)
    bank_country = models.CharField(max_length=100)
    iban_encrypted = models.TextField()
    swift_bic = models.CharField(max_length=11, blank=True)
    payment_details_encrypted = models.TextField(
        blank=True, help_text="Encrypted free text: anything else needed to pay (e.g. bank address, account number).",
    )

    # Review
    identity_status = models.CharField(max_length=20, choices=SECTION_CHOICES, default=SECTION_PENDING)
    identity_note = models.TextField(blank=True)
    bank_status = models.CharField(max_length=20, choices=SECTION_CHOICES, default=SECTION_PENDING)
    bank_note = models.TextField(blank=True)
    identity_reviewed_at = models.DateTimeField(null=True, blank=True)
    identity_reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    bank_reviewed_at = models.DateTimeField(null=True, blank=True)
    bank_reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )

    submitted_at = models.DateTimeField(null=True, blank=True)
    submission_count = models.PositiveSmallIntegerField(default=0)
    submitted_ip = models.GenericIPAddressField(null=True, blank=True)

    def __str__(self):
        return f"Onboarding details of {self.influencer}"

    @property
    def iban(self):
        from .secure_files import decrypt_text

        return decrypt_text(self.iban_encrypted)

    @property
    def payment_details(self):
        from .secure_files import decrypt_text

        return decrypt_text(self.payment_details_encrypted)


class InfluencerLink(TimeStampedModel):
    """A single-purpose, time-limited link emailed to the influencer. Only
    the SHA-256 of the token is stored. Issuing a new link of the same
    purpose revokes the older ones."""

    REGISTER = "REGISTER"
    SIGN = "SIGN"
    PURPOSE_CHOICES = [(REGISTER, "Registration form"), (SIGN, "Agreement signing")]

    influencer = models.ForeignKey(Influencer, on_delete=models.CASCADE, related_name="links")
    purpose = models.CharField(max_length=10, choices=PURPOSE_CHOICES)
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    agreement = models.ForeignKey(
        "InfluencerAgreement", on_delete=models.CASCADE, null=True, blank=True, related_name="links",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )

    class Meta:
        ordering = ["-created_at"]

    @property
    def is_usable(self):
        return self.used_at is None and self.revoked_at is None and self.expires_at > timezone.now()


class InfluencerAgreement(TimeStampedModel):
    """The Influencer Referral & Commission Agreement, populated from the
    approved details and the admin-set commission rate. `terms` is the
    exact snapshot printed in the document, so the record never changes
    when the influencer is edited later."""

    AWAITING_INFLUENCER = "AWAITING_INFLUENCER"
    AWAITING_COMPANY = "AWAITING_COMPANY"
    COMPLETED = "COMPLETED"
    SUPERSEDED = "SUPERSEDED"
    STATUS_CHOICES = [
        (AWAITING_INFLUENCER, "Awaiting influencer signature"),
        (AWAITING_COMPANY, "Awaiting MeritLense signature"),
        (COMPLETED, "Signed by both parties"),
        (SUPERSEDED, "Superseded"),
    ]

    influencer = models.ForeignKey(Influencer, on_delete=models.PROTECT, related_name="agreements")
    reference = models.CharField(max_length=40, unique=True)
    version = models.CharField(max_length=20)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=AWAITING_INFLUENCER)
    terms = models.JSONField(default=dict)
    # Snapshot of the rates the agreement states (blank = type not covered).
    # commission_rate is the single rate of agreements before v1.1.
    b2b_commission_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    b2c_commission_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    commission_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)

    draft_pdf = models.FileField(storage=_private_storage, upload_to=_agreement_path, max_length=255, blank=True)
    draft_pdf_sha256 = models.CharField(max_length=64, blank=True)

    influencer_signature_name = models.CharField(max_length=200, blank=True)
    influencer_signed_at = models.DateTimeField(null=True, blank=True)
    influencer_ip = models.GenericIPAddressField(null=True, blank=True)
    influencer_user_agent = models.TextField(blank=True)

    company_representative_name = models.CharField(max_length=200, blank=True)
    company_representative_position = models.CharField(max_length=200, blank=True)
    company_signed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    company_signed_at = models.DateTimeField(null=True, blank=True)
    company_ip = models.GenericIPAddressField(null=True, blank=True)

    signed_pdf = models.FileField(storage=_private_storage, upload_to=_agreement_path, max_length=255, blank=True)
    signed_pdf_sha256 = models.CharField(max_length=64, blank=True)
    superseded_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.reference} ({self.get_status_display()})"


class CommissionRateAmendment(TimeStampedModel):
    """A written record of a commission rate change for an influencer whose
    referral link is already live (agreement §3.6 and §13: a rate change is
    communicated to the influencer, recorded in the Company's system, and
    applies only to purchases from the effective time; commission already
    earned keeps its rate). Linked to the signed agreement it amends, so the
    agreement history shows every rate that applied and when. `terms` is the
    exact snapshot printed in the PDF; the record never changes afterwards."""

    influencer = models.ForeignKey(Influencer, on_delete=models.PROTECT, related_name="rate_amendments")
    # The signed agreement this amends; null for an influencer activated
    # directly by an admin, who has no signed agreement on file.
    agreement = models.ForeignKey(
        InfluencerAgreement, on_delete=models.PROTECT, null=True, blank=True, related_name="amendments",
    )
    reference = models.CharField(max_length=60, unique=True)
    sequence = models.PositiveSmallIntegerField()
    old_b2b_commission_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    old_b2c_commission_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    new_b2b_commission_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    new_b2c_commission_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    effective_at = models.DateTimeField()
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    terms = models.JSONField(default=dict)
    pdf = models.FileField(storage=_private_storage, upload_to=_agreement_path, max_length=255, blank=True)
    pdf_sha256 = models.CharField(max_length=64, blank=True)

    class Meta:
        ordering = ["-effective_at"]

    def __str__(self):
        return self.reference
