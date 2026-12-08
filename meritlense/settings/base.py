from datetime import timedelta
from pathlib import Path
import os
import json

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent.parent.parent

_env_file = BASE_DIR / ".env.dev" if (BASE_DIR / ".env.dev").exists() else BASE_DIR / ".env"
load_dotenv(_env_file)


def env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name, default=None):
    value = os.getenv(name)
    if not value:
        return default or []
    return [item.strip() for item in value.split(",") if item.strip()]


def env_json(name, default=None):
    value = os.getenv(name)
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "django-insecure-dev-only-change-me")
DEBUG = env_bool("DEBUG", False)
ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", ["localhost", "127.0.0.1"])

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"
STATIC_URL = "static/"

# The frontend and backend are served from separate origins (e.g.
# meritlense.com vs api.meritlense.com) - local FileSystemStorage's
# default_storage.url() only returns a site-relative path ("/media/..."),
# which resolves against whichever origin the *browser* is currently on,
# not the API's. Any URL built by MediaStorageService.resolve_url() that
# gets consumed directly by the frontend (e.g. <audio src>) needs to be
# absolute. Empty by default (falls back to the old relative behavior) so
# local dev - where frontend and backend commonly share an origin/proxy -
# is unaffected without this being set.
BACKEND_PUBLIC_URL = os.getenv("BACKEND_PUBLIC_URL", "").rstrip("/")
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "channels",
    "drf_spectacular",
    "django_filters",
    "corsheaders",
    "api.accounts",
    "api.dashboard",
    "api.candidates",
    "api.evaluations",
    "api.scores",
    "api.subscriptions",
    "api.payments",
    "api.contracts",
    "api.referrals",
    "api.reports",
    "api.audit",
    "api.core",
    "api.organizations",
    "api.interviews",
    "api.sessions",
    "api.questions",
    "api.notifications",
    "api.translation",
    "api.knowledge",
    "api.monitoring",
    "api.storage",
    "api.live_calls",
    "api.multi_role",
]

MIDDLEWARE = [
    "api.audit.request_context.AuditRequestContextMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    # Arabic API messages for requests from the Arabic site
    # (api/core/error_i18n.py). Deliberately not Django's LocaleMiddleware:
    # that would also switch number/date formatting for PDFs rendered
    # during the request.
    "api.core.error_i18n.ArabicApiMessagesMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "api.core.middleware.tenant_middleware.TenantMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# Proxies in front of Django that append to X-Forwarded-For (nginx on the
# VM). The client IP is read this many entries from the right; see
# api/audit/request_context.py.
AUDIT_TRUSTED_PROXY_COUNT = int(os.getenv("AUDIT_TRUSTED_PROXY_COUNT", "1"))

CORS_ALLOWED_ORIGINS = env_list("CORS_ALLOWED_ORIGINS")
CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS")

ROOT_URLCONF = "meritlense.urls"
WSGI_APPLICATION = "meritlense.wsgi.application"
ASGI_APPLICATION = "meritlense.asgi.application"
AUTH_USER_MODEL = "accounts.User"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("DB_NAME", "meritlense_db"),
            "USER": os.getenv("DB_USER", "merit_user"),
            "PASSWORD": os.getenv("DB_PASSWORD", "meritlense_password"),
            "HOST": os.getenv("DB_HOST", "localhost"),
            "PORT": os.getenv("DB_PORT", "5432"),
        }
    }

REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
USE_REDIS_CHANNEL_LAYER = env_bool("USE_REDIS_CHANNEL_LAYER", False)

if USE_REDIS_CHANNEL_LAYER:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {
                # A dict host (vs. a bare URL string) forwards extra kwargs to
                # redis-py's ConnectionPool.from_url(). channels_redis polls
                # for messages via BRPOP with a 5s timeout (its own
                # brpop_timeout, expected to return an empty reply after 5s
                # with nothing to deliver) - but redis-py's own client-side
                # socket_timeout ALSO defaults to exactly 5s. Those two timers
                # race on every poll cycle: any small scheduling jitter (this
                # VM is a modest 2-vCPU box shared with nginx/coturn/another
                # unrelated app) can make the client's read give up a moment
                # before Redis's own BRPOP would have replied cleanly,
                # surfacing as a raw redis.exceptions.TimeoutError that kills
                # the WebSocket. socket_timeout must stay comfortably above
                # brpop_timeout so the client never loses that race.
                "hosts": [{
                    "address": REDIS_URL,
                    "socket_timeout": 20,
                    "socket_connect_timeout": 10,
                    "socket_keepalive": True,
                    "health_check_interval": 30,
                    "retry_on_timeout": True,
                }],
            },
        }
    }
else:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels.layers.InMemoryChannelLayer",
        }
    }

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "api.accounts.authentication.PasswordChangeAwareJWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SPECTACULAR_SETTINGS = {
    "COMPONENT_SPLIT_REQUEST": True,
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=60),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=1),
    "ROTATE_REFRESH_TOKENS": False,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": False,
    "ALGORITHM": "HS256",
    "SIGNING_KEY": SECRET_KEY,
    "AUTH_HEADER_TYPES": ("Bearer",),
    "AUTH_HEADER_NAME": "HTTP_AUTHORIZATION",
    "USER_ID_FIELD": "id",
    "USER_ID_CLAIM": "user_id",
    "USER_AUTHENTICATION_RULE": "rest_framework_simplejwt.authentication.default_user_authentication_rule",
    "AUTH_TOKEN_CLASSES": ("rest_framework_simplejwt.tokens.AccessToken",),
    "TOKEN_TYPE_CLAIM": "token_type",
    "JTI_CLAIM": "jti",
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

_email_backend_map = {
    "console": "django.core.mail.backends.console.EmailBackend",
    "smtp": "django.core.mail.backends.smtp.EmailBackend",
}
# Every email goes through ShortLinkEmailBackend, which replaces long
# MeritLense/Stripe URLs with short links and then sends with the real
# backend below (api/core/email_links.py).
EMAIL_INNER_BACKEND = _email_backend_map.get(
    os.getenv("EMAIL_BACKEND", "smtp"),
    "django.core.mail.backends.smtp.EmailBackend",
)
EMAIL_BACKEND = "api.core.email_links.ShortLinkEmailBackend"
EMAIL_HOST = os.getenv("EMAIL_HOST")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.getenv("EMAIL_PORT") != "465"
EMAIL_USE_SSL = os.getenv("EMAIL_PORT") == "465"
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD")
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL")

FRONTEND_URL = os.getenv("FRONTEND_URL", "")

# Service incidents (rulebook EXC-04/EXC-06). Engineering parameters, not
# assessment thresholds: hours until an incident's response deadline, an
# optional default owner, and extra addresses notified besides the
# ADMIN/SUPERADMIN accounts.
SERVICE_INCIDENT_RESPONSE_HOURS = int(os.getenv("SERVICE_INCIDENT_RESPONSE_HOURS", "24"))
SERVICE_INCIDENT_DEFAULT_OWNER_EMAIL = os.getenv("SERVICE_INCIDENT_DEFAULT_OWNER_EMAIL", "")
SERVICE_INCIDENT_NOTIFY_EMAILS = [
    email.strip() for email in os.getenv("SERVICE_INCIDENT_NOTIFY_EMAILS", "").split(",") if email.strip()
]
# Base for the short payment/invoice links in emails (<base>/p/<code>).
# Must be a host that routes to this Django app.
SHORT_LINK_BASE_URL = os.getenv("SHORT_LINK_BASE_URL", "https://api.meritlense.com")
INTERVIEW_FRONTEND_PATH_TEMPLATE = os.getenv(
    "INTERVIEW_FRONTEND_PATH_TEMPLATE",
    "/{locale}/interview",
)

# Live interpreted calls. TURN credentials should be injected from Azure Key
# Vault in production; never expose the coturn static auth secret here.
WEBRTC_STUN_URLS = env_list("WEBRTC_STUN_URLS", ["stun:stun.l.google.com:19302"])
WEBRTC_TURN_URLS = env_list("WEBRTC_TURN_URLS")
WEBRTC_TURN_USERNAME = os.getenv("WEBRTC_TURN_USERNAME", "")
WEBRTC_TURN_CREDENTIAL = os.getenv("WEBRTC_TURN_CREDENTIAL", "")
WEBRTC_TURN_SECRET = os.getenv("WEBRTC_TURN_SECRET", "")
WEBRTC_TURN_CREDENTIAL_TTL_SECONDS = int(os.getenv("WEBRTC_TURN_CREDENTIAL_TTL_SECONDS", "3600"))
LIVE_CALL_EARLY_JOIN_MINUTES = int(os.getenv("LIVE_CALL_EARLY_JOIN_MINUTES", "15"))
LIVE_CALL_TICKET_TTL_SECONDS = int(os.getenv("LIVE_CALL_TICKET_TTL_SECONDS", "21600"))
LIVE_CALL_MAX_AUDIO_FRAME_BYTES = int(os.getenv("LIVE_CALL_MAX_AUDIO_FRAME_BYTES", "65536"))
AZURE_SPEECH_KEY = os.getenv("AZURE_SPEECH_KEY", "")
AZURE_SPEECH_REGION = os.getenv("AZURE_SPEECH_REGION", "")

AZURE_QUEUE_CONNECTION_STRING = os.getenv("AZURE_QUEUE_CONNECTION_STRING", "")
AZURE_DEFAULT_QUEUE_NAME = os.getenv("AZURE_DEFAULT_QUEUE_NAME", "meritlense-jobs")
AZURE_QUEUE_POISON_NAME = os.getenv("AZURE_QUEUE_POISON_NAME", f"{AZURE_DEFAULT_QUEUE_NAME}-poison")
AZURE_QUEUE_VISIBILITY_TIMEOUT_SECONDS = int(os.getenv("AZURE_QUEUE_VISIBILITY_TIMEOUT_SECONDS", "300"))
AZURE_QUEUE_POLL_INTERVAL_SECONDS = int(os.getenv("AZURE_QUEUE_POLL_INTERVAL_SECONDS", "5"))
AZURE_QUEUE_MAX_DEQUEUE_COUNT = int(os.getenv("AZURE_QUEUE_MAX_DEQUEUE_COUNT", "5"))
AZURE_STORAGE_CONNECTION_STRING = os.getenv("AZURE_STORAGE_CONNECTION_STRING", "")
AZURE_STORAGE_CONTAINER_NAME = os.getenv("AZURE_STORAGE_CONTAINER_NAME", "meritlense-media")
AZURE_DEFAULT_QUEUE_NAME = os.getenv("AZURE_DEFAULT_QUEUE_NAME", "meritlense-jobs")
AZURE_QUEUE_POISON_NAME = os.getenv("AZURE_QUEUE_POISON_NAME", f"{AZURE_DEFAULT_QUEUE_NAME}-poison")
AZURE_QUEUE_VISIBILITY_TIMEOUT_SECONDS = int(os.getenv("AZURE_QUEUE_VISIBILITY_TIMEOUT_SECONDS", "300"))
AZURE_QUEUE_POLL_INTERVAL_SECONDS = float(os.getenv("AZURE_QUEUE_POLL_INTERVAL_SECONDS", "5"))
AZURE_QUEUE_MAX_DEQUEUE_COUNT = int(os.getenv("AZURE_QUEUE_MAX_DEQUEUE_COUNT", "5"))

INTERVIEW_AUDIO_ALLOWED_MIME_TYPES = env_list(
    "INTERVIEW_AUDIO_ALLOWED_MIME_TYPES",
    ["audio/webm", "audio/mp4", "audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav", "audio/ogg"],
)
INTERVIEW_AUDIO_MAX_FILE_SIZE_BYTES = int(os.getenv("INTERVIEW_AUDIO_MAX_FILE_SIZE_BYTES", str(10 * 1024 * 1024)))
INTERVIEW_AUDIO_MAX_DURATION_SECONDS = int(os.getenv("INTERVIEW_AUDIO_MAX_DURATION_SECONDS", "600"))

STT_PROVIDER = os.getenv("STT_PROVIDER", "OPENAI").upper()
STT_API_URL = os.getenv("STT_API_URL", "https://api.openai.com/v1/audio/transcriptions")
STT_API_KEY = os.getenv("STT_API_KEY", "")
STT_MODEL = os.getenv("STT_MODEL", "whisper-1")
STT_TIMEOUT_SECONDS = int(os.getenv("STT_TIMEOUT_SECONDS", "60"))
# Languages Whisper (the provider above) can't reliably transcribe - routed
# to Azure Speech instead. See voice_services.py's SpeechToTextService.
STT_AZURE_LANGUAGES = env_list("STT_AZURE_LANGUAGES", ["am", "pa", "km", "my", "fil"])

TTS_PROVIDER = os.getenv("TTS_PROVIDER", "GOOGLE").upper()
TTS_API_URL = os.getenv("TTS_API_URL", "https://texttospeech.googleapis.com/v1/text:synthesize")
GOOGLE_TTS_API_KEY = os.getenv("GOOGLE_TTS_API_KEY", "")
TTS_TIMEOUT_SECONDS = int(os.getenv("TTS_TIMEOUT_SECONDS", "30"))
TTS_AUDIO_ENCODING = os.getenv("TTS_AUDIO_ENCODING", "MP3").upper()
TTS_VOICE_MAP = env_json(
    "TTS_VOICE_MAP",
    {
        "en-US": "en-US-Standard-C",
        "es-ES": "es-ES-Standard-A",
        "fr-FR": "fr-FR-Standard-A",
        "ar-SA": "ar-XA-Standard-A",
        "de-DE": "de-DE-Standard-A",
        "zh-CN": "cmn-CN-Standard-A",
    },
)

TRANSLATION_PROVIDER = os.getenv("TRANSLATION_PROVIDER", "GOOGLE").upper()
TRANSLATION_API_URL = os.getenv("TRANSLATION_API_URL", "https://translation.googleapis.com/language/translate/v2")
GOOGLE_TRANSLATE_API_KEY = os.getenv("GOOGLE_TRANSLATE_API_KEY", "")
GOOGLE_TRANSLATE_PROJECT_ID = os.getenv("GOOGLE_TRANSLATE_PROJECT_ID", "")
TRANSLATION_TIMEOUT_SECONDS = int(os.getenv("TRANSLATION_TIMEOUT_SECONDS", "30"))
DEFAULT_EVALUATION_LANGUAGE = os.getenv("DEFAULT_EVALUATION_LANGUAGE", "EN")

AI_INTERPRETATION_PROVIDER = os.getenv("AI_INTERPRETATION_PROVIDER", "OPENAI").upper()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", os.getenv("STT_API_KEY", ""))
OPENAI_INTERPRETATION_API_URL = os.getenv(
    "OPENAI_INTERPRETATION_API_URL",
    "https://api.openai.com/v1/chat/completions",
)
OPENAI_INTERPRETATION_MODEL = os.getenv("OPENAI_INTERPRETATION_MODEL", "gpt-4o-mini")
# On-screen question/statement translations during the interview (never
# used for scoring) - see api/interviews/question_language.py.
OPENAI_DISPLAY_TRANSLATION_MODEL = os.getenv("OPENAI_DISPLAY_TRANSLATION_MODEL", "gpt-4o")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_INTERPRETATION_API_URL = os.getenv(
    "GEMINI_INTERPRETATION_API_URL",
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
)
GEMINI_INTERPRETATION_MODEL = os.getenv("GEMINI_INTERPRETATION_MODEL", "gemini-1.5-flash")
AI_INTERPRETATION_TIMEOUT_SECONDS = int(os.getenv("AI_INTERPRETATION_TIMEOUT_SECONDS", "45"))
AI_INTERPRETATION_PROMPT_VERSION = os.getenv("AI_INTERPRETATION_PROMPT_VERSION", "week5-v3-concise-answers")
AI_INTERPRETATION_MIN_CONFIDENCE = float(os.getenv("AI_INTERPRETATION_MIN_CONFIDENCE", "0.75"))

ENABLE_TRANSLATION_PIPELINE = env_bool("ENABLE_TRANSLATION_PIPELINE", True)
ENABLE_RESPONSE_INTERPRETATION = env_bool("ENABLE_RESPONSE_INTERPRETATION", True)
ENABLE_RULE_INPUT_PREPARATION = env_bool("ENABLE_RULE_INPUT_PREPARATION", True)
# Priority 9 indicator-ID evidence extraction (handoff deliverable C). Off by
# default: with it off, interpretation behaves exactly as before. Staging only
# until release is explicitly approved.
INDICATOR_ID_EXTRACTION_ENABLED = env_bool("INDICATOR_ID_EXTRACTION_ENABLED", False)
# Initial-launch control: when on, EVERY scored result is held for human
# review before release to the employer (not only uncertain/unsafe ones).
# Switch off by environment variable once launch confidence is established.
REVIEW_ALL_RESULTS = env_bool("REVIEW_ALL_RESULTS", False)
# Policy D-01: draft (not SME-approved) Arabic indicator text may be loaded and
# used only where this is explicitly enabled - Staging, never Production.
ALLOW_DRAFT_INDICATOR_TRANSLATIONS = env_bool("ALLOW_DRAFT_INDICATOR_TRANSLATIONS", False)
AI_PROCESSING_RETRY_LIMIT = int(os.getenv("AI_PROCESSING_RETRY_LIMIT", "2"))
ENABLE_ASYNC_AI_PROCESSING = env_bool("ENABLE_ASYNC_AI_PROCESSING", False)

IDENTITY_VERIFICATION_PROVIDER = os.getenv("IDENTITY_VERIFICATION_PROVIDER", "DIRECT").upper()
IDENTITY_VERIFICATION_API_URL = os.getenv("IDENTITY_VERIFICATION_API_URL", "")
IDENTITY_VERIFICATION_FRAME_API_URL = os.getenv(
    "IDENTITY_VERIFICATION_FRAME_API_URL",
    os.getenv("IDENTITY_VERIFICATION_API_URL", ""),
)
IDENTITY_VERIFICATION_API_KEY = os.getenv("IDENTITY_VERIFICATION_API_KEY", "")
IDENTITY_VERIFICATION_TIMEOUT_SECONDS = int(os.getenv("IDENTITY_VERIFICATION_TIMEOUT_SECONDS", "20"))
IDENTITY_VERIFICATION_MATCH_THRESHOLD = float(os.getenv("IDENTITY_VERIFICATION_MATCH_THRESHOLD", "20.0"))

STRIPE_PUBLISHABLE_KEY = os.getenv("STRIPE_PUBLISHABLE_KEY", "")
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
# A single endpoint can be registered twice in the Stripe dashboard - once
# under Live mode, once under Test mode - each with its own distinct signing
# secret, both pointed at the same URL. Optional: only needed if Test Mode
# events are expected to hit this same production endpoint alongside Live
# Mode ones (see StripeWebhookView, which tries both).
STRIPE_WEBHOOK_SECRET_TEST = os.getenv("STRIPE_WEBHOOK_SECRET_TEST", "")
CURRENCY = "eur"
TAX_RATE = 0.0

AGREEMENT_OTP_LENGTH = int(os.getenv("AGREEMENT_OTP_LENGTH", "6"))
AGREEMENT_OTP_VALIDITY_MINUTES = int(os.getenv("AGREEMENT_OTP_VALIDITY_MINUTES", "10"))
AGREEMENT_OTP_MAX_ATTEMPTS = int(os.getenv("AGREEMENT_OTP_MAX_ATTEMPTS", "5"))
AGREEMENT_OTP_MAX_RESENDS = int(os.getenv("AGREEMENT_OTP_MAX_RESENDS", "5"))
AGREEMENT_OTP_RESEND_COOLDOWN_SECONDS = int(os.getenv("AGREEMENT_OTP_RESEND_COOLDOWN_SECONDS", "60"))

# "Sign in with Google" on the login page (existing accounts only - see
# api/accounts/oauth_views.py). No client secret needed: the frontend uses
# Google Identity Services to get an ID token, and this ID (used as the
# verification audience) is the only value the backend needs.
GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "")

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
