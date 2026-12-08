from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path, include
from rest_framework.exceptions import APIException
from rest_framework_simplejwt.views import TokenRefreshView
from api.accounts.models import User
from api.audit.services import AuditLogService
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from api.accounts.serializers import CustomTokenObtainPairSerializer
from rest_framework_simplejwt.views import TokenObtainPairView
from api.core.views import health_check
from api.payments.views import payment_short_link_redirect
from api.notifications.views import notification_list

class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer

    def post(self, request, *args, **kwargs):
        # Every sign-in attempt goes in the audit trail with its IP, so an
        # account's access history can be traced (admin IP tracer).
        try:
            response = super().post(request, *args, **kwargs)
        except APIException as exc:
            data = request.data if isinstance(request.data, dict) else {}
            AuditLogService.log_login_failed(data.get("email"), request, str(getattr(exc, "detail", exc))[:200])
            raise
        user = User.objects.filter(public_id=response.data.get("user_id")).first()
        if user is not None:
            AuditLogService.log_login(user, request, "password")
        return response

api_v1_patterns = [
    path('health', health_check, name='api-v1-health'),
    path('auth/login', CustomTokenObtainPairView.as_view(), name='api-v1-token-obtain-pair'),
    path('auth/refresh', TokenRefreshView.as_view(), name='api-v1-token-refresh'),
    path('auth/', include('api.accounts.urls')),
    path('interviews/', include('api.interviews.urls')),
    path('candidates/', include('api.candidates.urls')),
    path('evaluations/', include('api.evaluations.urls')),
    path('scores/', include('api.scores.urls')),
    path('payments/', include('api.payments.urls')),
    path('dashboard/', include('api.dashboard.urls')),
    path('audit/', include('api.audit.urls')),
    path('monitoring/', include('api.monitoring.urls')),
    path('agreements/', include('api.contracts.urls')),
    path('referrals/', include('api.referrals.urls')),
    path('live-calls/', include('api.live_calls.urls')),
    path('multi-role/', include('api.multi_role.urls')),
    path('knowledge/', include('api.knowledge.urls')),
    path('notifications', notification_list, name='notification-list'),
    path('notifications/', include('api.notifications.urls')),
    path('schema', SpectacularAPIView.as_view(), name='api-v1-schema'),
    path('docs', SpectacularSwaggerView.as_view(url_name='api-v1-schema'), name='api-v1-swagger-ui'),
]

urlpatterns = [
    path('admin/', admin.site.urls),
    path('p/<str:code>', payment_short_link_redirect, name='payment-short-link'),
    path('s/<str:code>', payment_short_link_redirect, name='interview-short-link'),
    # Links in every other email (api/core/email_links.py).
    path('l/<str:code>', payment_short_link_redirect, name='email-short-link'),
    path('api/v1/', include(api_v1_patterns)),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
