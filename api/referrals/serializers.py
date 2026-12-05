import re

from rest_framework import serializers

from .models import Commission, Influencer, Payout, Referral

CODE_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")


class InfluencerSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="public_id", read_only=True)
    referral_url = serializers.CharField(read_only=True)
    referred_count = serializers.IntegerField(read_only=True, default=0)
    purchasing_count = serializers.IntegerField(read_only=True, default=0)
    code = serializers.CharField(required=False, allow_blank=True, max_length=32)

    class Meta:
        model = Influencer
        fields = [
            "id", "name", "email", "phone", "code", "commission_rate", "is_active", "notes",
            "referral_url", "referred_count", "purchasing_count", "created_at", "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]

    def validate_code(self, value):
        value = (value or "").strip().upper()
        if not value:
            return value
        if not CODE_RE.match(value):
            raise serializers.ValidationError("Use 3-32 letters, digits, - or _.")
        qs = Influencer.objects.filter(code=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("This code is already used by another influencer.")
        return value

    def validate_email(self, value):
        value = (value or "").strip().lower()
        qs = Influencer.objects.filter(email=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("An influencer with this email already exists.")
        return value


class ReferralSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="public_id", read_only=True)
    influencer_id = serializers.UUIDField(source="influencer.public_id", read_only=True)
    influencer_name = serializers.CharField(source="influencer.name", read_only=True)
    influencer_code = serializers.CharField(source="influencer.code", read_only=True)
    customer_email = serializers.EmailField(source="user.email", read_only=True)
    commission_status = serializers.SerializerMethodField()

    class Meta:
        model = Referral
        fields = [
            "id", "influencer_id", "influencer_name", "influencer_code", "customer_name", "customer_email",
            "account_type", "source", "note", "commission_status", "created_at",
        ]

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
            "purchased_at", "purchase_amount", "currency", "commission_rate", "amount", "payable_at",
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
