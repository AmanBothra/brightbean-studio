"""Schedule historical analytics work for connections and platform toggles."""

import logging

from django.db import transaction

from apps.social_accounts.models import SocialAccount

from .models import AnalyticsBackfillRequest

logger = logging.getLogger(__name__)


def _enqueue_requests(account_ids, *, using):
    from .tasks import backfill_account_analytics

    for account_id in account_ids:
        try:
            # The task and request tables share PostgreSQL. Either both
            # the insert and acknowledgement commit, or we can try again.
            with transaction.atomic(using=using):
                request = (
                    AnalyticsBackfillRequest.objects.using(using).select_for_update().filter(pk=account_id).first()
                )
                if request is None:
                    continue
                backfill_account_analytics(str(account_id), remove_existing_tasks=True)
                request.delete(using=using)
        except Exception:
            logger.exception("Could not queue analytics for %s. The hourly sync will retry.", account_id)


def schedule_after_commit(account_ids: tuple[str, ...], *, using: str) -> None:
    """Record the request with the change, then try to dispatch it immediately."""
    if not account_ids:
        return

    AnalyticsBackfillRequest.objects.using(using).bulk_create(
        [AnalyticsBackfillRequest(account_id=pk) for pk in sorted(account_ids)],
        update_conflicts=True,
        update_fields=["requested_at"],
        unique_fields=["account"],
    )
    transaction.on_commit(lambda: _enqueue_requests(account_ids, using=using), using=using, robust=True)


def retry_pending_backfills():
    """Recover missed callbacks or failed task inserts in bounded batches."""
    requests = AnalyticsBackfillRequest.objects.order_by("requested_at")
    _enqueue_requests(list(requests.values_list("pk", flat=True)[:100]), using=requests.db)


def schedule_for_platform(platform: str, *, using: str) -> int | None:
    """Return the count for admin feedback, or None for unsupported platforms."""
    from .services import analytics_availability

    if analytics_availability(platform) is not None:
        return None
    connected = SocialAccount.objects.using(using).filter(
        platform=platform, connection_status=SocialAccount.ConnectionStatus.CONNECTED
    )
    ids = tuple(str(pk) for pk in connected.values_list("pk", flat=True))
    schedule_after_commit(ids, using=using)
    return len(ids)
