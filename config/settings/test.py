import os

# Keep tests off the deployment cache. Opt in with a dedicated test cache.
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "")

os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production")
os.environ.setdefault("ENCRYPTION_KEY_SALT", "test-salt-not-for-production")

from . import base as _base
from .base import *  # noqa: F401, F403

DEBUG = False
ALLOWED_HOSTS = ["*"]

# Use faster password hasher in tests
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.MD5PasswordHasher",
]

# The Django test runner also redirects both mailers to the in-memory backend.
MAILERS = {**MAILERS, "delivery": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}  # noqa: F405
EMAIL_DAILY_SEND_LIMIT = -1
EMAIL_RECIPIENT_HOURLY_LIMIT = -1
EMAIL_RECIPIENT_DAILY_LIMIT = -1

RATELIMIT_ENABLE = True

# Use local storage in tests. STORAGES must be reset too, not just the flag:
# base.py already picked the backend from the *environment*, so on a machine
# whose .env sets USE_S3=true the suite was quietly running against the
# real S3 backend while this said "local" — making storage-dependent tests pass
# or fail according to the developer's .env rather than the code. MEDIA_URL and
# SERVE_MEDIA are pinned for the same reason: that s3 branch leaves the first
# unset and the second False, so without them a local run and a CI run would
# disagree about whether /media/ is routed at all.
USE_S3 = False
STORAGES["default"] = {  # noqa: F405
    "BACKEND": "django.core.files.storage.FileSystemStorage",
}
MEDIA_ROOT = BASE_DIR / "test_media"  # noqa: F405
MEDIA_URL = "/media/"
SERVE_MEDIA = True

# Pinned for the same reason as USE_S3: base.py reads them from .env,
# so a developer trying either feature locally would flip every signup test.
# Tests that want them set use the `settings` fixture.
CUSTOM_SIGNUP_URL = ""
SIGNUP_MODE = "open"

# Use simple static files storage in tests (no manifest/collectstatic needed)
STORAGES["staticfiles"] = {  # noqa: F405
    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
}

# Only reuse credentials from DATABASE_URL for a loopback connection.
# The test runner creates its own database, never the application database.
_local = _base.DATABASES["default"]
if _local.get("HOST") not in ("localhost", "127.0.0.1", "::1") or os.environ.get("DB_HOST"):
    _local = {}
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "brightbean_test",
        "USER": env("DB_USER", default=_local.get("USER") or "postgres"),  # noqa: F405
        "PASSWORD": env("DB_PASSWORD", default=_local.get("PASSWORD", "")),  # noqa: F405
        "HOST": env("DB_HOST", default=_local.get("HOST") or "localhost"),  # noqa: F405
        "PORT": env.int("DB_PORT", default=int(_local.get("PORT") or 5432)),  # noqa: F405
    },
}
