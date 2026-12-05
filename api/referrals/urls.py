from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import CommissionViewSet, InfluencerViewSet, PayoutViewSet, ReferralViewSet, StatementView

router = DefaultRouter(trailing_slash=False)
router.register(r'admin/influencers', InfluencerViewSet, basename='admin-influencer')
router.register(r'admin/referrals', ReferralViewSet, basename='admin-referral')
router.register(r'admin/commissions', CommissionViewSet, basename='admin-commission')
router.register(r'admin/payouts', PayoutViewSet, basename='admin-payout')

urlpatterns = [
    path('admin/statement', StatementView.as_view(), name='admin-referral-statement'),
    path('', include(router.urls)),
]
