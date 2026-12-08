from django.apps import AppConfig


class MultiRoleConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "api.multi_role"
    label = "multi_role"
    verbose_name = "Multi-Role Suitability"
