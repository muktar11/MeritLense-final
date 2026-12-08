from rest_framework.routers import DefaultRouter

from .views import MultiRoleAssessmentViewSet

router = DefaultRouter()
router.register("assessments", MultiRoleAssessmentViewSet, basename="multi-role-assessment")

urlpatterns = router.urls
