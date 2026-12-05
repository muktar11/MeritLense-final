from django.apps import AppConfig


class ReferralsConfig(AppConfig):
    name = 'api.referrals'

    def ready(self):
        from . import signals  # noqa: F401
