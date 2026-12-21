from .base import *


DEBUG = False

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "test_db.sqlite3",
    }
}

EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
# safe_send_mail (api/accounts/utils.py) skips sending when EMAIL_HOST is unset. Without
# this, email assertions passed only on machines whose .env set EMAIL_HOST. The locmem
# backend never connects to it.
EMAIL_HOST = "smtp.test"
DEFAULT_FROM_EMAIL = "no-reply@meritlense.test"
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.MD5PasswordHasher",
]

CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer",
    }
}
