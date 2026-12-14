from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    CommissionRateAmendmentViewSet,
    CommissionViewSet, InfluencerAgreementViewSet, InfluencerViewSet, PayoutViewSet, ReferralViewSet,
    RegistrationContextView, RegistrationSubmitView, SigningContextView, SigningPdfView, SigningSubmitView,
    StatementView,
)

router = DefaultRouter(trailing_slash=False)
router.register(r'admin/influencers', InfluencerViewSet, basename='admin-influencer')
router.register(r'admin/influencer-agreements', InfluencerAgreementViewSet, basename='admin-influencer-agreement')
router.register(r'admin/influencer-rate-amendments', CommissionRateAmendmentViewSet, basename='admin-influencer-rate-amendment')
router.register(r'admin/referrals', ReferralViewSet, basename='admin-referral')
router.register(r'admin/commissions', CommissionViewSet, basename='admin-commission')
router.register(r'admin/payouts', PayoutViewSet, basename='admin-payout')

urlpatterns = [
    path('admin/statement', StatementView.as_view(), name='admin-referral-statement'),
    # Public: the influencer's personal registration and signing links.
    path('onboarding/register/context', RegistrationContextView.as_view(), name='influencer-register-context'),
    path('onboarding/register/submit', RegistrationSubmitView.as_view(), name='influencer-register-submit'),
    path('onboarding/sign/context', SigningContextView.as_view(), name='influencer-sign-context'),
    path('onboarding/sign/pdf', SigningPdfView.as_view(), name='influencer-sign-pdf'),
    path('onboarding/sign/submit', SigningSubmitView.as_view(), name='influencer-sign-submit'),
    path('', include(router.urls)),
]
