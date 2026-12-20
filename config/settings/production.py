from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured

from . import base as _base
from .base import *  # noqa: F401, F403

DEBUG = False
RATELIMIT_ENABLE = True

# Refuse development defaults on a publicly reachable deployment.
if not _base.ALLOWED_HOSTS or "*" in _base.ALLOWED_HOSTS:
    raise ImproperlyConfigured("Set explicit production ALLOWED_HOSTS.")
if _base.SECRET_KEY == "change-me-to-a-random-string":
    raise ImproperlyConfigured("Replace the example SECRET_KEY before deployment.")
if _base.ENCRYPTION_KEY_SALT in (None, b"change-me-to-a-random-string", _base.SECRET_KEY.encode()):
    raise ImproperlyConfigured("Set an independent production ENCRYPTION_KEY_SALT.")
if not _base.env("DATABASE_URL", default=""):
    raise ImproperlyConfigured("Set the production PostgreSQL DATABASE_URL.")
if _base.USE_S3 and not _base.AWS_STORAGE_BUCKET_NAME:
    raise ImproperlyConfigured("Set S3_BUCKET_NAME when deploying with USE_S3=true.")
if not all(
    origin.startswith("https://") and urlparse(origin).hostname
    for origin in (_base.APP_URL, _base.MCP_PUBLIC_BASE_URL, _base.MCP_OAUTH_ISSUER_URL)
):
    raise ImproperlyConfigured("Production APP_URL and OAuth origins must use HTTPS.")

# Security
SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_CONTENT_TYPE_NOSNIFF = True
# The reverse proxy must strip incoming X-Forwarded-Proto and set it itself.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_REDIRECT_EXEMPT = [r"^health/$"]

# Logging
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "WARNING",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
        "apps": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "gunicorn.error": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}
