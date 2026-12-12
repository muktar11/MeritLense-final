from django.contrib import admin

from .models import Commission, Influencer, Payout, Referral


@admin.register(Influencer)
class InfluencerAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "email", "b2b_commission_rate", "b2c_commission_rate", "is_active", "created_at")
    search_fields = ("name", "code", "email")
    list_filter = ("is_active",)


@admin.register(Referral)
class ReferralAdmin(admin.ModelAdmin):
    list_display = ("customer_name", "influencer", "source", "account_type", "created_at")
    search_fields = ("customer_name", "user__email", "influencer__code")
    raw_id_fields = ("user", "created_by")


@admin.register(Commission)
class CommissionAdmin(admin.ModelAdmin):
    list_display = ("referral", "influencer", "purchase_amount", "amount", "status", "payable_at")
    list_filter = ("status",)
    raw_id_fields = ("referral", "invoice", "payment", "payout")


@admin.register(Payout)
class PayoutAdmin(admin.ModelAdmin):
    list_display = ("influencer", "amount", "currency", "paid_on", "method", "reference")
    raw_id_fields = ("created_by",)
