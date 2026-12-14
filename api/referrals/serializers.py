import re

from rest_framework import serializers

from .models import (
    Commission, CommissionRateAmendment, Influencer, InfluencerAgreement, InfluencerProfile, Payout, Referral,
)
from .models import rates_display as describe_rates

CODE_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")


class InfluencerSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="public_id", read_only=True)
    referral_url = serializers.CharField(read_only=True)
    referred_count = serializers.IntegerField(read_only=True, default=0)
    purchasing_count = serializers.IntegerField(read_only=True, default=0)
    code = serializers.CharField(required=False, allow_blank=True, max_length=32)
    onboarding_status = serializers.CharField(read_only=True)
    onboarding_status_label = serializers.CharField(source="get_onboarding_status_display", read_only=True)
    is_activated = serializers.BooleanField(read_only=True)
    link_is_live = serializers.BooleanField(read_only=True)
    coverage = serializers.CharField(read_only=True)
    rates_display = serializers.CharField(read_only=True)

    class Meta:
        model = Influencer
        fields = [
            "id", "name", "email", "phone", "code", "b2b_commission_rate", "b2c_commission_rate", "coverage",
            "rates_display", "is_active", "notes",
            "referral_url", "referred_count", "purchasing_count", "onboarding_status", "onboarding_status_label",
            "is_activated", "link_is_live", "activated_at", "created_at", "updated_at",
        ]
        read_only_fields = ["activated_at", "created_at", "updated_at"]

    # The code and link are printed in the agreement, and the submitted and
    # signed details are tied to the invited email address.
    LOCKED_CODE = (Influencer.AWAITING_INFLUENCER_SIGNATURE, Influencer.AWAITING_COMPANY_SIGNATURE, Influencer.ACTIVE)
    EMAIL_EDITABLE = (Influencer.INVITED, Influencer.DIRECT)

    def validate_code(self, value):
        value = (value or "").strip().upper()
        if not value:
            return value
        if not CODE_RE.match(value):
            raise serializers.ValidationError("Use 3-32 letters, digits, - or _.")
        qs = Influencer.objects.filter(code=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
            if value != self.instance.code and self.instance.onboarding_status in self.LOCKED_CODE:
                raise serializers.ValidationError(
                    "The code is part of the agreement issued to this influencer, so it can no longer be changed."
                )
        if qs.exists():
            raise serializers.ValidationError("This code is already used by another influencer.")
        return value

    def validate_email(self, value):
        value = (value or "").strip().lower()
        qs = Influencer.objects.filter(email=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
            if value != self.instance.email and self.instance.onboarding_status not in self.EMAIL_EDITABLE:
                raise serializers.ValidationError(
                    "The email can only be changed before the influencer submits their details."
                )
        if qs.exists():
            raise serializers.ValidationError("An influencer with this email already exists.")
        return value

    def validate(self, attrs):
        """The agreement must cover at least one customer type: a blank rate
        means that type is not covered."""
        b2b = attrs.get("b2b_commission_rate", getattr(self.instance, "b2b_commission_rate", None))
        b2c = attrs.get("b2c_commission_rate", getattr(self.instance, "b2c_commission_rate", None))
        if b2b is None and b2c is None:
            raise serializers.ValidationError({
                "b2b_commission_rate": "Set a commission rate for company (B2B) customers, individual (B2C) customers, or both.",
            })
        return attrs

    def validate_is_active(self, value):
        if self.instance is None:
            return False  # a new influencer is an invitation: the link starts inactive
        if value and not self.instance.is_activated:
            raise serializers.ValidationError(
                "The referral link is activated automatically once the details are approved and the agreement is "
                "signed by both parties."
            )
        return value


class RegistrationSubmitSerializer(serializers.Serializer):
    """What the influencer submits. Only the sections being (re)submitted
    are required - the view passes `sections`."""

    full_legal_name = serializers.CharField(max_length=200, required=False, allow_blank=True)
    nationality = serializers.CharField(max_length=100, required=False, allow_blank=True)
    country_of_residence = serializers.CharField(max_length=100, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=40, required=False, allow_blank=True)
    id_document_type = serializers.ChoiceField(choices=InfluencerProfile.DOC_CHOICES, required=False)
    bank_account_holder = serializers.CharField(max_length=200, required=False, allow_blank=True)
    bank_name = serializers.CharField(max_length=200, required=False, allow_blank=True)
    bank_country = serializers.CharField(max_length=100, required=False, allow_blank=True)
    iban = serializers.CharField(max_length=60, required=False, allow_blank=True)
    swift_bic = serializers.CharField(max_length=20, required=False, allow_blank=True)
    payment_details = serializers.CharField(max_length=1000, required=False, allow_blank=True)
    confirm_accuracy = serializers.BooleanField(required=False, default=False)

    IDENTITY_FIELDS = ("full_legal_name", "nationality", "country_of_residence", "phone", "id_document_type")
    BANK_FIELDS = ("bank_account_holder", "bank_name", "bank_country", "iban")

    def __init__(self, *args, sections=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.sections = sections or {}

    def validate(self, attrs):
        errors = {}
        required = []
        if self.sections.get("identity"):
            required += self.IDENTITY_FIELDS
        if self.sections.get("bank"):
            required += self.BANK_FIELDS
        for field in required:
            value = attrs.get(field)
            if isinstance(value, str):
                value = re.sub(r"\s+", " ", value).strip()
                attrs[field] = value
            if not value:
                errors[field] = "This field is required."
        if "phone" in required and attrs.get("phone") and not PHONE_RE.match(attrs["phone"]):
            errors["phone"] = "Enter the phone number with its country code, e.g. +372 5123 4567."
        if self.sections.get("bank"):
            iban = re.sub(r"[\s-]", "", attrs.get("iban") or "").upper()
            attrs["iban"] = iban
            if iban and not iban_is_valid(iban):
                errors["iban"] = "This IBAN is not valid. Check it against your bank statement."
            swift = re.sub(r"\s", "", attrs.get("swift_bic") or "").upper()
            attrs["swift_bic"] = swift
            if swift and not SWIFT_RE.match(swift):
                errors["swift_bic"] = "Enter an 8 or 11 character SWIFT/BIC code."
            attrs["payment_details"] = (attrs.get("payment_details") or "").strip()
        if not attrs.get("confirm_accuracy"):
            errors["confirm_accuracy"] = "Please confirm that the information is accurate."
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


PHONE_RE = re.compile(r"^\+?[0-9][0-9 ()-]{5,30}$")
SWIFT_RE = re.compile(r"^[A-Z]{4}[A-Z]{2}[A-Z0-9]{2}([A-Z0-9]{3})?$")


def iban_is_valid(iban):
    """ISO 13616: country code, check digits, mod-97 == 1. Accounts in
    countries without IBAN (e.g. a US account number) are entered here too:
    anything not shaped like an IBAN is accepted as an account number."""
    if not re.match(r"^[A-Z]{2}[0-9]{2}", iban):
        return bool(re.match(r"^[A-Z0-9]{4,34}$", iban))
    if not re.match(r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$", iban):
        return False
    digits = "".join(str(int(ch, 36)) for ch in iban[4:] + iban[:4])
    return int(digits) % 97 == 1


class ReviewSerializer(serializers.Serializer):
    section = serializers.ChoiceField(choices=["identity", "bank"])
    decision = serializers.ChoiceField(choices=["approve", "changes", "reject"])
    note = serializers.CharField(required=False, allow_blank=True, default="", max_length=2000)


class CountersignSerializer(serializers.Serializer):
    representative_name = serializers.CharField(max_length=200)
    position = serializers.CharField(max_length=200)
    confirm = serializers.BooleanField()

    def validate_confirm(self, value):
        if not value:
            raise serializers.ValidationError("Confirm that you are authorised to sign for MeritLense OÜ.")
        return value


class SignSerializer(serializers.Serializer):
    signature_name = serializers.CharField(max_length=200)
    accept = serializers.BooleanField()

    def validate_accept(self, value):
        if not value:
            raise serializers.ValidationError("You must accept the agreement to sign it.")
        return value


class CommissionRateAmendmentSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="public_id", read_only=True)
    agreement_reference = serializers.CharField(source="agreement.reference", read_only=True, default=None)
    changed_by_email = serializers.EmailField(source="changed_by.email", read_only=True, default=None)
    old_rates = serializers.SerializerMethodField()
    new_rates = serializers.SerializerMethodField()

    class Meta:
        model = CommissionRateAmendment
        fields = [
            "id", "reference", "sequence", "agreement_reference",
            "old_b2b_commission_rate", "old_b2c_commission_rate", "new_b2b_commission_rate", "new_b2c_commission_rate",
            "old_rates", "new_rates", "effective_at", "changed_by_email", "pdf_sha256", "created_at",
        ]

    def get_old_rates(self, obj):
        return describe_rates(obj.old_b2b_commission_rate, obj.old_b2c_commission_rate)

    def get_new_rates(self, obj):
        return describe_rates(obj.new_b2b_commission_rate, obj.new_b2c_commission_rate)


class InfluencerAgreementSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="public_id", read_only=True)
    amendments = CommissionRateAmendmentSerializer(many=True, read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    company_signed_by_email = serializers.EmailField(source="company_signed_by.email", read_only=True, default=None)

    class Meta:
        model = InfluencerAgreement
        fields = [
            "id", "reference", "version", "status", "status_label", "b2b_commission_rate", "b2c_commission_rate",
            "commission_rate", "terms",
            "draft_pdf_sha256", "influencer_signature_name", "influencer_signed_at", "influencer_ip",
            "company_representative_name", "company_representative_position", "company_signed_by_email",
            "company_signed_at", "company_ip", "signed_pdf_sha256", "superseded_reason", "created_at", "amendments",
        ]


class InfluencerProfileAdminSerializer(serializers.ModelSerializer):
    """SuperAdmin view of the submitted details, decrypted. Every read is
    audit-logged by the view."""

    id_document_type_label = serializers.CharField(source="get_id_document_type_display", read_only=True)
    iban = serializers.CharField(read_only=True)
    payment_details = serializers.CharField(read_only=True)
    identity_reviewed_by = serializers.SerializerMethodField()
    bank_reviewed_by = serializers.SerializerMethodField()
    has_id_document = serializers.SerializerMethodField()

    class Meta:
        model = InfluencerProfile
        fields = [
            "full_legal_name", "nationality", "country_of_residence", "email", "phone",
            "id_document_type", "id_document_type_label", "has_id_document", "id_document_name",
            "id_document_content_type", "id_document_size", "id_document_sha256",
            "bank_account_holder", "bank_name", "bank_country", "iban", "swift_bic", "payment_details",
            "identity_status", "identity_note", "identity_reviewed_at", "identity_reviewed_by",
            "bank_status", "bank_note", "bank_reviewed_at", "bank_reviewed_by",
            "submitted_at", "submission_count", "submitted_ip",
        ]

    def get_identity_reviewed_by(self, obj):
        return obj.identity_reviewed_by.email if obj.identity_reviewed_by_id else None

    def get_bank_reviewed_by(self, obj):
        return obj.bank_reviewed_by.email if obj.bank_reviewed_by_id else None

    def get_has_id_document(self, obj):
        return bool(obj.id_document)


class ReferralSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="public_id", read_only=True)
    influencer_id = serializers.UUIDField(source="influencer.public_id", read_only=True)
    influencer_name = serializers.CharField(source="influencer.name", read_only=True)
    influencer_code = serializers.CharField(source="influencer.code", read_only=True)
    customer_email = serializers.EmailField(source="user.email", read_only=True)
    commission_status = serializers.SerializerMethodField()
    customer_type = serializers.CharField(read_only=True)
    covered = serializers.SerializerMethodField()

    class Meta:
        model = Referral
        fields = [
            "id", "influencer_id", "influencer_name", "influencer_code", "customer_name", "customer_email",
            "account_type", "customer_type", "covered", "source", "note", "commission_status", "created_at",
        ]

    def get_covered(self, obj):
        """False when the influencer's agreement doesn't cover this customer's
        type (no commission will be earned)."""
        return obj.influencer.rate_for(obj.customer_type) is not None

    def get_commission_status(self, obj):
        commission = getattr(obj, "commission", None)
        return commission.effective_status if commission else None


class ManualReferralSerializer(serializers.Serializer):
    influencer = serializers.CharField()
    customer_email = serializers.EmailField()
    note = serializers.CharField(required=False, allow_blank=True, default="")


class ReassignReferralSerializer(serializers.Serializer):
    influencer = serializers.CharField()
    note = serializers.CharField(required=False, allow_blank=True, default="")


class CommissionSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="public_id", read_only=True)
    influencer_id = serializers.UUIDField(source="influencer.public_id", read_only=True)
    influencer_name = serializers.CharField(source="influencer.name", read_only=True)
    customer_name = serializers.CharField(source="referral.customer_name", read_only=True)
    customer_email = serializers.EmailField(source="referral.user.email", read_only=True)
    status = serializers.CharField(source="effective_status", read_only=True)
    payout_id = serializers.SerializerMethodField()
    payout_paid_on = serializers.DateField(source="payout.paid_on", read_only=True, default=None)
    payout_reference = serializers.CharField(source="payout.reference", read_only=True, default=None)

    class Meta:
        model = Commission
        fields = [
            "id", "influencer_id", "influencer_name", "customer_name", "customer_email", "invoice_number",
            "purchased_at", "customer_type", "list_amount", "discount_amount", "discount_label",
            "purchase_amount", "currency", "commission_rate", "amount", "payable_at",
            "status", "status_reason", "payout_id", "payout_paid_on", "payout_reference", "created_at",
        ]

    def get_payout_id(self, obj):
        return str(obj.payout.public_id) if obj.payout_id else None


class CommissionNoteSerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class PayoutSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="public_id", read_only=True)
    influencer_id = serializers.UUIDField(source="influencer.public_id", read_only=True)
    influencer_name = serializers.CharField(source="influencer.name", read_only=True)
    recorded_by = serializers.SerializerMethodField()
    commission_count = serializers.SerializerMethodField()

    class Meta:
        model = Payout
        fields = [
            "id", "influencer_id", "influencer_name", "amount", "currency", "paid_on", "method", "reference",
            "note", "recorded_by", "commission_count", "created_at",
        ]

    def get_recorded_by(self, obj):
        return obj.created_by.get_full_name() if obj.created_by_id else None

    def get_commission_count(self, obj):
        return obj.commissions.count()


class PayoutCreateSerializer(serializers.Serializer):
    influencer = serializers.CharField()
    commission_ids = serializers.ListField(child=serializers.CharField(), allow_empty=False)
    paid_on = serializers.DateField()
    method = serializers.ChoiceField(choices=Payout.METHOD_CHOICES, default=Payout.METHOD_BANK_TRANSFER)
    reference = serializers.CharField(required=False, allow_blank=True, default="", max_length=120)
    note = serializers.CharField(required=False, allow_blank=True, default="")
