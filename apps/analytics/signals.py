"""Signal handlers: enqueue analytics backfill when a SocialAccount is
created or reconnected (oauth_access_token changes), and when an admin
switches a platform on in :class:`AnalyticsPlatformConfig`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount

from . import backfills

# Set by :func:`enqueue_backfill_on_platform_enable` on the saved
# ``AnalyticsPlatformConfig`` instance so the admin can report what the save
# set in motion (see ``AnalyticsPlatformConfigAdmin.save_model``). The queueing
# lives here rather than in the admin so it also covers ``save()`` from a shell,
# ``update_or_create``, and any other code path that writes the row.
BACKFILL_QUEUED_ATTR = "analytics_backfill_queued"
_backfills_suppressed: ContextVar[bool] = ContextVar("analytics_backfills_suppressed", default=False)


@contextmanager
def suppress_analytics_backfills() -> Iterator[None]:
    """Suppress routine-maintenance signals, including freshly loaded instances.

    Scoped to the current execution context, so a concurrent genuine reconnect
    on the other worker thread still queues its historical analytics fetch.
    """
    token = _backfills_suppressed.set(True)
    try:
        yield
    finally:
        _backfills_suppressed.reset(token)


@receiver(post_save, sender=SocialAccount, dispatch_uid="analytics.account_backfill")
def enqueue_analytics_backfill(
    sender, instance: SocialAccount, created: bool, using, raw=False, update_fields=None, **kwargs
):
    """Schedule a backfill when:
    - a new account is created (initial connection), or
    - an existing account is updated and ``oauth_access_token`` is in the
      update_fields (a reconnect with fresh credentials).
    """
    # Only act on real OAuth-token changes or first connect — anything else
    # (avatar refresh, follower count update) would re-trigger the backfill
    # noisily.
    if raw or _backfills_suppressed.get() or getattr(instance, "_skip_analytics_backfill", False):
        return
    if not created:
        if update_fields is None and not getattr(instance, "_analytics_credentials_changed", False):
            return
        if update_fields is not None and not {
            "oauth_access_token",
            "oauth_facebook_user_access_token",
            "facebook_user_token_expires_at",
        }.intersection(update_fields):
            return
    if instance.connection_status != SocialAccount.ConnectionStatus.CONNECTED:
        return
    backfills.schedule_after_commit((str(instance.pk),), using=using)


@receiver(pre_save, sender=AnalyticsPlatformConfig, dispatch_uid="analytics.remember_enabled")
def stash_previous_enabled(sender, instance: AnalyticsPlatformConfig, using, raw=False, update_fields=None, **kwargs):
    """Only a persisted change from disabled to enabled should start a backfill."""
    instance.__dict__.pop(BACKFILL_QUEUED_ATTR, None)
    instance._previously_enabled = None
    if raw or instance.pk is None or (update_fields is not None and "is_enabled" not in update_fields):
        return
    instance._previously_enabled = (
        sender.objects.using(using).filter(pk=instance.pk).values_list("is_enabled", flat=True).first()
    )


@receiver(post_save, sender=AnalyticsPlatformConfig, dispatch_uid="analytics.platform_backfill")
def enqueue_backfill_on_platform_enable(
    sender, instance: AnalyticsPlatformConfig, created: bool, using, raw=False, **kwargs
):
    # A missing config already means enabled. Creating the first row is not a transition.
    if raw or created or not instance.is_enabled or instance._previously_enabled is not False:
        return
    count = backfills.schedule_for_platform(instance.platform, using=using)
    if count is not None:
        setattr(instance, BACKFILL_QUEUED_ATTR, count)
