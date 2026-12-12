from django.core.exceptions import ObjectDoesNotExist, ValidationError as DjangoValidationError
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from api.core.serializers import PublicIdModelSerializer
from api.core.public_ids import get_by_identifier
from api.core.constants import PackageRequestBilling
from .models import (
    Price, PackageDiscount, Promotion, PromotionChange, Customer, PaymentMethod,
    Subscription, Payment, Invoice, DealRecord, PackageBalance, PackageRequest
)
from .refund_services import OVERRIDE_REASON_CODES


class ActiveDiscountMixin(serializers.Serializer):
    """`discount` (the package's running discount, or null) and
    `discounted_amount` (what the customer pays now; the first payment
    only for a recurring package)."""
    discount = serializers.SerializerMethodField()
    discounted_amount = serializers.SerializerMethodField()

    def _active_discount(self, obj):
        cache = self.context.setdefault('_active_discounts', {})
        if obj.pk not in cache:
            cache[obj.pk] = obj.get_active_discount()
        return cache[obj.pk]

    def get_discount(self, obj):
        discount = self._active_discount(obj)
        if discount is None:
            return None
        return {
            'id': str(discount.public_id),
            'label': discount.label,
            'discount_type': discount.discount_type,
            'percent_off': discount.percent_off,
            'amount_off': discount.amount_off,
            'description': discount.describe(),
            'ends_at': discount.ends_at,
            'first_payment_only': obj.billing_type == 'RECURRING',
        }

    def get_discounted_amount(self, obj):
        discount = self._active_discount(obj)
        return str(discount.apply(obj.unit_amount)) if discount else None


class PriceSerializer(ActiveDiscountMixin, PublicIdModelSerializer):
    formatted_price = serializers.SerializerMethodField()
    target_user_type_display = serializers.SerializerMethodField()

    class Meta:
        model = Price
        fields = [
            'id', 'name', 'stripe_price_id', 'stripe_product_id',
            'target_user_type', 'target_user_type_display',
            'min_company_size', 'max_company_size',
            'unit_amount', 'currency', 'formatted_price',
            'discount', 'discounted_amount',
            'interval', 'interval_count', 'billing_type',
            'evaluation_tier', 'task_observation_enabled',
            'features', 'feature_limits', 'slot_grant', 'points_grant',
            'is_active', 'metadata', 'created_at'
        ]

    def get_formatted_price(self, obj):
        return obj.get_formatted_price()

    def get_target_user_type_display(self, obj):
        return dict(obj._meta.get_field('target_user_type').choices).get(obj.target_user_type, '')


class PublicPriceSerializer(ActiveDiscountMixin, serializers.ModelSerializer):
    """Unauthenticated-safe subset of Price, for the public marketing
    pricing page - deliberately excludes stripe_price_id/stripe_product_id,
    points_grant (an internal add-on currency, never customer-facing per
    the Commercial Package Alignment spec), and the raw metadata dict
    (may carry internal notes), surfacing only metadata.package_code so the
    frontend can match a live price to its feature-bullet copy."""
    formatted_price = serializers.SerializerMethodField()
    package_code = serializers.SerializerMethodField()

    class Meta:
        model = Price
        fields = [
            'id', 'name', 'target_user_type',
            'unit_amount', 'currency', 'formatted_price',
            'discount', 'discounted_amount',
            'interval', 'interval_count', 'billing_type',
            'evaluation_tier', 'slot_grant', 'package_code',
        ]

    def get_formatted_price(self, obj):
        return obj.get_formatted_price()

    def get_package_code(self, obj):
        return (obj.metadata or {}).get('package_code', '')


class PackageDiscountSerializer(PublicIdModelSerializer):
    """SuperAdmin create/edit of a package discount. Validation lives in
    PackageDiscount.clean so the admin site and the API share one rule set."""
    price = serializers.SlugRelatedField(slug_field='public_id', queryset=Price.objects.all())
    price_name = serializers.CharField(source='price.name', read_only=True)
    unit_amount = serializers.DecimalField(source='price.unit_amount', max_digits=10, decimal_places=2, read_only=True)
    currency = serializers.CharField(source='price.currency', read_only=True)
    billing_type = serializers.CharField(source='price.billing_type', read_only=True)
    discounted_amount = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = PackageDiscount
        fields = [
            'id', 'price', 'price_name', 'unit_amount', 'currency', 'billing_type',
            'label', 'discount_type', 'percent_off', 'amount_off',
            'starts_at', 'ends_at', 'is_active',
            'discounted_amount', 'description', 'status', 'campaign',
            'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'campaign', 'created_at', 'updated_at']

    def get_discounted_amount(self, obj):
        return str(obj.apply(obj.price.unit_amount))

    def get_description(self, obj):
        return obj.describe()

    def get_status(self, obj):
        now = timezone.now()
        if not obj.is_active:
            # Switched off as part of its promotion: say why.
            if obj.removed_at is None and obj.promotion_id:
                state = obj.promotion.state
                if state == Promotion.PAUSED and now < obj.ends_at:
                    return 'PAUSED'
                if state == Promotion.CANCELLED:
                    return 'CANCELLED'
            return 'DISABLED'
        if now < obj.starts_at:
            return 'SCHEDULED'
        if now >= obj.ends_at:
            return 'ENDED'
        return 'RUNNING'

    def get_created_by_name(self, obj):
        return obj.created_by.get_full_name() if obj.created_by else None

    def validate(self, data):
        if self.instance is not None and 'price' in data and data['price'] != self.instance.price:
            raise serializers.ValidationError({'price': "A discount can't be moved to another package."})
        values = {}
        if self.instance is not None:
            for field in ('price', 'label', 'discount_type', 'percent_off', 'amount_off',
                          'starts_at', 'ends_at', 'is_active'):
                values[field] = getattr(self.instance, field)
        values.update(data)
        candidate = PackageDiscount(**values)
        if self.instance is not None:
            candidate.pk = self.instance.pk
        try:
            candidate.clean()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(serializers.as_serializer_error(exc))
        # clean() clears the field the chosen type doesn't use.
        data['percent_off'] = candidate.percent_off
        data['amount_off'] = candidate.amount_off
        return data


class PackageDiscountBulkSerializer(serializers.Serializer):
    """One promotion over several packages: either `prices` (chosen package
    ids) or `scope` (B2C = every active individual package, B2B = every
    active company package, ALL = every active package). One PackageDiscount
    is created per package with the same terms, all or none: if any package
    breaks a rule (overlap, below the card minimum) nothing is created and
    the error names that package."""
    SCOPES = {'B2C', 'B2B', 'ALL'}

    prices = serializers.ListField(child=serializers.CharField(), required=False, allow_empty=False)
    scope = serializers.ChoiceField(choices=sorted(SCOPES), required=False)
    label = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    discount_type = serializers.ChoiceField(choices=[PackageDiscount.PERCENT, PackageDiscount.AMOUNT])
    percent_off = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    amount_off = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()

    @staticmethod
    def scope_queryset(scope):
        queryset = Price.objects.filter(is_active=True)
        if scope != 'ALL':
            queryset = queryset.filter(target_user_type=scope)
        return queryset.order_by('target_user_type', 'unit_amount')

    def validate(self, data):
        prices, scope = data.get('prices'), data.get('scope')
        if bool(prices) == bool(scope):
            raise serializers.ValidationError("Choose the packages or a whole section, not both.")
        if scope:
            packages = list(self.scope_queryset(scope))
        else:
            packages, missing = [], []
            for identifier in dict.fromkeys(prices):
                try:
                    packages.append(get_by_identifier(Price.objects.all(), identifier))
                except (Price.DoesNotExist, ValueError, DjangoValidationError):
                    missing.append(identifier)
            if missing:
                raise serializers.ValidationError({'prices': f"Unknown package: {', '.join(missing)}"})
        if not packages:
            raise serializers.ValidationError("There is no active package in this section.")
        inactive = [p.name for p in packages if not p.is_active]
        if inactive:
            raise serializers.ValidationError({'prices': f"Inactive package: {', '.join(inactive)}"})

        candidates, problems = [], {}
        for price in packages:
            candidate = PackageDiscount(
                price=price, label=data.get('label', ''), discount_type=data['discount_type'],
                percent_off=data.get('percent_off'), amount_off=data.get('amount_off'),
                starts_at=data['starts_at'], ends_at=data['ends_at'],
            )
            try:
                candidate.clean()
            except DjangoValidationError as exc:
                messages = [m for msgs in exc.message_dict.values() for m in msgs]
                problems[price.name] = messages[0]
                continue
            candidates.append(candidate)
        if problems:
            # Field errors (percent, dates) are the same for every package:
            # report them once, not per package.
            distinct = set(problems.values())
            if len(distinct) == 1 and len(problems) == len(packages):
                raise serializers.ValidationError(distinct.pop())
            first = next(iter(problems))
            raise serializers.ValidationError({
                'detail': f"{first}: {problems[first]}",
                'packages': problems,
            })
        data['candidates'] = candidates
        return data


class PromotionChangeSerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = PromotionChange
        fields = ['action', 'changes', 'user_name', 'created_at']

    def get_user_name(self, obj):
        return (obj.user.get_full_name() or obj.user.email) if obj.user else None


class PromotionSerializer(PublicIdModelSerializer):
    """A promotion as the admin panel shows it: terms, state, the packages
    it covers with their prices, the actions allowed now, and its history."""
    status = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    packages = serializers.SerializerMethodField()
    saving = serializers.SerializerMethodField()
    actions = serializers.SerializerMethodField()
    history = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = Promotion
        fields = [
            'id', 'label', 'discount_type', 'percent_off', 'amount_off',
            'starts_at', 'ends_at', 'scope', 'state', 'status', 'closed_at',
            'description', 'packages', 'saving', 'actions', 'history',
            'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = fields

    def _rows(self, obj):
        cache = self.context.setdefault('_promotion_rows', {})
        if obj.pk not in cache:
            rows = [r for r in obj.discounts.all() if r.removed_at is None]
            cache[obj.pk] = sorted(rows, key=lambda r: (r.price.target_user_type, r.price.unit_amount))
        return cache[obj.pk]

    def get_status(self, obj):
        return obj.display_status()

    def get_description(self, obj):
        return obj.describe()

    def get_packages(self, obj):
        return [{
            'discount_id': str(row.public_id),
            'id': str(row.price.public_id),
            'name': row.price.name,
            'target_user_type': row.price.target_user_type,
            'billing_type': row.price.billing_type,
            'unit_amount': str(row.price.unit_amount),
            'currency': row.price.currency,
            'discounted_amount': str(row.apply(row.price.unit_amount)),
        } for row in self._rows(obj)]

    def get_saving(self, obj):
        """What one purchase saves, lowest and highest across the packages."""
        rows = self._rows(obj)
        if not rows:
            return None
        savings = [row.price.unit_amount - row.apply(row.price.unit_amount) for row in rows]
        return {'min': str(min(savings)), 'max': str(max(savings)), 'currency': rows[0].price.currency}

    def get_actions(self, obj):
        status = obj.display_status()
        started = obj.has_started()
        return {
            'edit': status in ('RUNNING', 'SCHEDULED', 'PAUSED'),
            'pause': status in ('RUNNING', 'SCHEDULED'),
            'resume': status == 'PAUSED',
            'start_now': status == 'SCHEDULED',
            'end': status in ('RUNNING', 'PAUSED') and started,
            'cancel': status in ('SCHEDULED', 'PAUSED') and not started,
        }

    def get_history(self, obj):
        return PromotionChangeSerializer(obj.changes.all(), many=True).data

    def get_created_by_name(self, obj):
        return obj.created_by.get_full_name() if obj.created_by else None


class PromotionWriteSerializer(serializers.Serializer):
    """Create (all terms required) or edit (any subset) a promotion. Packages
    are `prices` (chosen package ids) or `scope` (B2C / B2B / ALL); on edit,
    leave both out to keep the packages as they are."""
    prices = serializers.ListField(child=serializers.CharField(), required=False, allow_empty=False)
    scope = serializers.ChoiceField(choices=['B2C', 'B2B', 'ALL'], required=False)
    label = serializers.CharField(max_length=100, required=False, allow_blank=True)
    discount_type = serializers.ChoiceField(choices=[PackageDiscount.PERCENT, PackageDiscount.AMOUNT], required=False)
    percent_off = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    amount_off = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    starts_at = serializers.DateTimeField(required=False)
    ends_at = serializers.DateTimeField(required=False)

    def validate(self, data):
        creating = self.instance is None
        if creating:
            missing = [f for f in ('discount_type', 'starts_at', 'ends_at') if f not in data]
            if missing:
                raise serializers.ValidationError({f: ["This field is required."] for f in missing})
            if not data.get('prices') and not data.get('scope'):
                raise serializers.ValidationError("Choose the packages or a whole section.")
        if data.get('prices') and data.get('scope'):
            raise serializers.ValidationError("Choose the packages or a whole section, not both.")
        return data


class PriceAdminSerializer(ActiveDiscountMixin, PublicIdModelSerializer):
    """Admin-facing serializer for creating/editing packages (Price rows).

    stripe_price_id/stripe_product_id are intentionally read-only: they are
    always system-generated via StripeService, never typed in by an admin,
    so a package can't be wired to a mismatched/bogus Stripe object.
    """
    formatted_price = serializers.SerializerMethodField()

    class Meta:
        model = Price
        fields = [
            'id', 'name', 'stripe_price_id', 'stripe_product_id',
            'target_user_type', 'min_company_size', 'max_company_size',
            'unit_amount', 'currency', 'formatted_price',
            'discount', 'discounted_amount',
            'billing_type', 'interval', 'interval_count',
            'evaluation_tier', 'task_observation_enabled',
            'features', 'feature_limits', 'slot_grant', 'points_grant',
            'is_active', 'metadata', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'stripe_price_id', 'stripe_product_id', 'created_at', 'updated_at']

    def get_formatted_price(self, obj):
        return obj.get_formatted_price()

    def validate(self, data):
        billing_type = data.get('billing_type', getattr(self.instance, 'billing_type', 'RECURRING'))
        if billing_type == 'ONE_TIME' and data.get('interval'):
            # interval is meaningless for a one-time price; ignore rather than error,
            # so the same form can be reused for both billing types without extra client logic.
            data.pop('interval', None)
            data.pop('interval_count', None)
        return data


class DealRecordSerializer(PublicIdModelSerializer):
    """Ops/Sales-facing serializer for a negotiated Custom Enterprise /
    Starter / Trial deal. Enforces the two hard, documented Free Trial
    rules - everything else about a deal's terms is Sales' judgment, not
    something the system validates."""
    company_name = serializers.CharField(source='company.name', read_only=True)

    class Meta:
        model = DealRecord
        fields = [
            'id', 'company', 'company_name', 'price', 'deal_type',
            'slot_grant', 'points_grant', 'unit_amount', 'currency',
            'rollover_allowed', 'addendum_reference', 'confirmation_note',
            'is_active', 'created_by', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']

    def validate(self, data):
        deal_type = data.get('deal_type', getattr(self.instance, 'deal_type', None))
        if deal_type == DealRecord.FREE_TRIAL:
            slot_grant = data.get('slot_grant', getattr(self.instance, 'slot_grant', None))
            unit_amount = data.get('unit_amount', getattr(self.instance, 'unit_amount', None))
            if slot_grant != 2:
                raise serializers.ValidationError("A Free Trial must grant exactly 2 Assessment Slots.")
            if unit_amount != 0:
                raise serializers.ValidationError("A Free Trial must be priced at 0.")

            company = data.get('company', getattr(self.instance, 'company', None))
            existing = DealRecord.objects.filter(deal_type=DealRecord.FREE_TRIAL)
            if self.instance:
                existing = existing.exclude(pk=self.instance.pk)
            if company and existing.filter(
                Q(company=company) | Q(company__admin_user__email=company.admin_user.email)
            ).exists():
                raise serializers.ValidationError("This company (or its admin email) has already used a Free Trial.")
        return data


class PackageRequestSerializer(PublicIdModelSerializer):
    """Read serializer for both the requesting company (their own requests
    only) and SuperAdmin (all requests)."""
    company_name = serializers.CharField(source='company.name', read_only=True)
    deal_type_display = serializers.CharField(source='get_deal_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    requested_by_name = serializers.CharField(source='requested_by.get_full_name', read_only=True)
    requested_by_email = serializers.EmailField(source='requested_by.email', read_only=True)
    reviewed_by_name = serializers.SerializerMethodField()
    deal_record_id = serializers.PrimaryKeyRelatedField(source='deal_record', read_only=True)
    payment_method_display = serializers.CharField(source='get_payment_method_display', read_only=True)
    confirmed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = PackageRequest
        fields = [
            'id', 'company', 'company_name', 'requested_by', 'requested_by_name', 'requested_by_email',
            'deal_type', 'deal_type_display', 'requested_slot_grant', 'requested_points_grant', 'message',
            'status', 'status_display', 'decision_reason', 'reviewed_by', 'reviewed_by_name', 'reviewed_at',
            'billing_type', 'approved_slot_grant', 'approved_points_grant', 'unit_amount', 'currency',
            'stripe_payment_link_url', 'paid_at',
            'payment_method', 'payment_method_display', 'confirmed_by_name', 'confirmed_at',
            'deal_record_id', 'created_at', 'updated_at',
        ]
        read_only_fields = fields

    def get_reviewed_by_name(self, obj):
        return obj.reviewed_by.get_full_name() if obj.reviewed_by else None

    def get_confirmed_by_name(self, obj):
        return obj.confirmed_by.get_full_name() if obj.confirmed_by else None


class PackageRequestCreateSerializer(serializers.ModelSerializer):
    """What a B2B company admin actually submits - just their ask. The
    company/requester are set by the view from the authenticated user,
    never taken from the request body."""

    class Meta:
        model = PackageRequest
        fields = ['deal_type', 'requested_slot_grant', 'requested_points_grant', 'message']


class PackageRequestApproveSerializer(serializers.Serializer):
    """The SuperAdmin's own negotiated terms at approval time - never a
    passthrough of the requester's ask, since the request is a starting
    point, not a binding offer (see PackageRequest's docstring)."""
    slot_grant = serializers.IntegerField(required=False, allow_null=True, min_value=0)
    points_grant = serializers.IntegerField(required=False, allow_null=True, min_value=0)
    unit_amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0)
    billing_type = serializers.ChoiceField(choices=PackageRequestBilling.CHOICES)
    currency = serializers.CharField(max_length=3, required=False, default='eur')
    rollover_allowed = serializers.BooleanField(required=False, default=False)
    addendum_reference = serializers.CharField(required=False, allow_blank=True, default='')
    decision_reason = serializers.CharField(required=False, allow_blank=True, default='')


class PackageRequestDenySerializer(serializers.Serializer):
    decision_reason = serializers.CharField(allow_blank=False)


class PackageRequestConfirmBankTransferSerializer(serializers.Serializer):
    """SuperAdmin/Ops manually confirming a bank-transfer payment for an
    approved-but-unpaid request. payment_date lets Ops record the actual
    date funds were received (e.g. confirming a few days after the wire
    landed) rather than always defaulting to "now"."""
    payment_date = serializers.DateField(required=False, allow_null=True)
    note = serializers.CharField(required=False, allow_blank=True, default='')


class PackageBalanceSerializer(PublicIdModelSerializer):
    owner_user_email = serializers.EmailField(source='owner_user.email', read_only=True, allow_null=True)
    owner_company_name = serializers.CharField(source='owner_company.name', read_only=True, allow_null=True)

    class Meta:
        model = PackageBalance
        fields = [
            'id', 'owner_user', 'owner_user_email', 'owner_company', 'owner_company_name',
            'balance_type', 'current_balance', 'fixed_amount', 'expires_at',
            'source_subscription', 'source_payment', 'created_at', 'updated_at'
        ]
        read_only_fields = fields


class AdjustBalanceSerializer(serializers.Serializer):
    delta = serializers.IntegerField(help_text="Signed: positive credits, negative debits")
    reason = serializers.CharField(required=True, allow_blank=False)


class CustomerSerializer(PublicIdModelSerializer):
    user_email = serializers.EmailField(source='user.email', read_only=True)
    user_name = serializers.SerializerMethodField()
    
    class Meta:
        model = Customer
        fields = [
            'id', 'user', 'user_email', 'user_name',
            'stripe_customer_id', 'email', 'name', 'phone',
            'default_payment_method_id', 'metadata',
            'created_at', 'updated_at'
        ]
    
    def get_user_name(self, obj):
        return obj.user.get_full_name()


class PaymentMethodSerializer(PublicIdModelSerializer):
    display_name = serializers.SerializerMethodField()
    
    class Meta:
        model = PaymentMethod
        fields = [
            'id', 'customer', 'stripe_payment_method_id',
            'method_type', 'display_name',
            'card_brand', 'card_last4', 'card_exp_month', 'card_exp_year',
            'is_default', 'is_active', 'billing_details',
            'created_at', 'updated_at'
        ]
    
    def get_display_name(self, obj):
        return str(obj)


class SubscriptionSerializer(PublicIdModelSerializer):
    user_email = serializers.EmailField(source='user.email', read_only=True)
    user_name = serializers.SerializerMethodField()
    company_name = serializers.SerializerMethodField()
    price_details = PriceSerializer(source='stripe_price', read_only=True)
    is_active_subscription = serializers.SerializerMethodField()

    class Meta:
        model = Subscription
        fields = [
            'id', 'user', 'user_email', 'user_name',
            'company', 'company_name', 'customer', 'stripe_subscription_id',
            'stripe_price', 'price_details', 'status',
            'current_period_start', 'current_period_end',
            'trial_start', 'trial_end', 'canceled_at',
            'quantity', 'is_active_subscription',
            'metadata', 'created_at', 'updated_at'
        ]

    def get_user_name(self, obj):
        return obj.user.get_full_name()

    def get_company_name(self, obj):
        return obj.company.name if obj.company else None
    
    def get_is_active_subscription(self, obj):
        active_statuses = ['active', 'trialing', 'ACTIVE', 'TRIALING']
        return obj.status and obj.status.lower() in ['active', 'trialing']

class PaymentSerializer(PublicIdModelSerializer):
    user_email = serializers.EmailField(source='user.email', read_only=True)
    payment_method_display = serializers.SerializerMethodField()
    
    class Meta:
        model = Payment
        fields = [
            'id', 'user', 'user_email', 'company', 'customer',
            'subscription', 'stripe_payment_intent_id',
            'stripe_payment_method', 'payment_method_display',
            'amount', 'currency', 'status',
            'payment_method_type', 'receipt_url', 'receipt_number',
            'paid_at', 'refunded_at', 'metadata',
            'created_at', 'updated_at'
        ]
    
    def get_payment_method_display(self, obj):
        if obj.stripe_payment_method:
            return str(obj.stripe_payment_method)
        return obj.payment_method_type


class RefundPaymentSerializer(serializers.Serializer):
    override_reason_code = serializers.ChoiceField(choices=list(OVERRIDE_REASON_CODES), required=False, allow_null=True)


class InvoiceSerializer(PublicIdModelSerializer):
    user_email = serializers.EmailField(source='user.email', read_only=True)
    user_full_name = serializers.SerializerMethodField()

    class Meta:
        model = Invoice
        fields = [
            'id', 'user', 'user_email', 'user_full_name', 'customer', 'subscription',
            'stripe_invoice_id', 'stripe_payment_intent',
            'number', 'status', 'amount_due', 'amount_paid',
            'amount_remaining', 'currency', 'due_date', 'paid_at',
            'voided_at', 'invoice_pdf', 'hosted_invoice_url', 'local_pdf_file',
            'metadata', 'created_at', 'updated_at'
        ]

    def get_user_full_name(self, obj):
        return obj.user.get_full_name()


def invoice_referral_commission(invoice):
    """The influencer commission earned on this invoice, if any - the same
    figures the influencer's statement shows."""
    try:
        commission = invoice.referral_commission
    except ObjectDoesNotExist:
        return None
    return {
        'influencer_code': commission.influencer.code,
        'influencer_name': commission.influencer.name,
        'customer_type': commission.customer_type,
        'base_amount': str(commission.purchase_amount),
        'rate': str(commission.commission_rate.normalize()),
        'amount': str(commission.amount),
        'status': commission.effective_status,
    }


class AdminInvoiceSerializer(InvoiceSerializer):
    """Finance view of an invoice: package price, customer discount and the
    amount actually collected (excl. VAT), plus any referral commission."""
    list_amount = serializers.SerializerMethodField()
    discount_amount = serializers.SerializerMethodField()
    collected_amount = serializers.SerializerMethodField()
    discount_label = serializers.SerializerMethodField()
    referral_commission = serializers.SerializerMethodField()

    class Meta(InvoiceSerializer.Meta):
        fields = InvoiceSerializer.Meta.fields + [
            'list_amount', 'discount_amount', 'collected_amount', 'discount_label', 'referral_commission',
        ]

    def _amounts(self, obj):
        cache = self.context.setdefault('_invoice_amounts', {})
        if obj.pk not in cache:
            from .discount_services import invoice_amounts
            cache[obj.pk] = invoice_amounts(obj)
        return cache[obj.pk]

    def get_list_amount(self, obj):
        return str(self._amounts(obj)['list_amount'])

    def get_discount_amount(self, obj):
        return str(self._amounts(obj)['discount_amount'])

    def get_collected_amount(self, obj):
        return str(self._amounts(obj)['collected_amount'])

    def get_discount_label(self, obj):
        return self._amounts(obj)['discount_label']

    def get_referral_commission(self, obj):
        return invoice_referral_commission(obj)


class CreatePaymentIntentSerializer(serializers.Serializer):
    price_id = serializers.CharField(required=False)
    amount = serializers.DecimalField(
        max_digits=10, 
        decimal_places=2,
        required=False
    )
    currency = serializers.CharField(default='eur', max_length=3)
    payment_method_id = serializers.CharField(required=False)
    
    def validate(self, data):
        if not data.get('price_id') and not data.get('amount'):
            raise serializers.ValidationError(
                "Either price_id or amount must be provided"
            )
        return data


class CreateSetupIntentSerializer(serializers.Serializer):
    pass


class AttachPaymentMethodSerializer(serializers.Serializer):
    payment_method_id = serializers.CharField()
    set_default = serializers.BooleanField(default=False)



class CreateSubscriptionSerializer(serializers.Serializer):
    price_id = serializers.CharField()
    payment_method_id = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    trial_period_days = serializers.IntegerField(default=0, min_value=0)
    quantity = serializers.IntegerField(default=1, min_value=1)
    
    def validate_price_id(self, value):
        try:
            price = get_by_identifier(Price.objects.filter(is_active=True), value)
            self.context['price'] = price
            return value
        except Price.DoesNotExist:
            raise serializers.ValidationError("Price not found or inactive")
    
    def validate(self, data):
        request = self.context.get('request')
        user = request.user
        
        price = self.context.get('price')

        if price and not price.is_available_for_user(user):
            raise serializers.ValidationError(
                "This plan is not available for your account type"
            )

        # payment_method_id is otherwise optional (a genuine $0 plan has
        # nothing to charge, so StripeService.create_subscription skips
        # default_payment_method entirely when it's absent - see there).
        # Without this check, any paid plan could be subscribed to for
        # free by simply omitting payment_method_id from the request.
        if price and price.unit_amount > 0 and not data.get('payment_method_id'):
            raise serializers.ValidationError(
                {"payment_method_id": "A payment method is required for this plan."}
            )

        if hasattr(user, 'company_profile') and user.company_profile:
            existing = Subscription.objects.filter(
                company=user.company_profile.company,
                status__in=['ACTIVE', 'TRIALING']
            ).exists()
        else:
            existing = Subscription.objects.filter(
                user=user,
                status__in=['ACTIVE', 'TRIALING']
            ).exists()
        
        if existing:
            raise serializers.ValidationError(
                "You already have an active subscription. Please cancel it first."
            )
        
        return data

class UpdateSubscriptionSerializer(serializers.Serializer):
    price_id = serializers.CharField(required=False)
    quantity = serializers.IntegerField(min_value=1, required=False)
    cancel_at_period_end = serializers.BooleanField(required=False)


class WebhookSerializer(serializers.Serializer):
    id = serializers.CharField()
    type = serializers.CharField()
    data = serializers.JSONField()
