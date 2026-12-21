"""Outbound delivery uses the PostgreSQL task queue and a single timed claim."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import pytest
from background_task.models import Task
from django.db import transaction
from django.utils import timezone

from apps.common.db import in_worker_thread
from apps.common.worker import StudioWorker
from apps.notifications.engine import MAX_RETRY_ATTEMPTS, notify, retry_failed_deliveries
from apps.notifications.models import Channel, DeliveryStatus, EventType, Notification, NotificationPreference
from apps.notifications.tasks import deliver_notification

pytestmark = pytest.mark.django_db


@pytest.mark.django_db(transaction=True)
def test_real_worker_can_only_claim_after_commit(user, mailoutbox):
    Task.objects.all().delete()
    worker = StudioWorker()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            notification = notify(user, EventType.POST_SUBMITTED, "Ready for review")
            email = notification.deliveries.get(channel=Channel.EMAIL)
            assert email.status == DeliveryStatus.PENDING
            assert notification.deliveries.get(channel=Channel.IN_APP).status == DeliveryStatus.DELIVERED
            assert pool.submit(in_worker_thread, worker._claim, "general").result(timeout=5) is None
            assert mailoutbox == []
        task = pool.submit(in_worker_thread, worker._claim, "general").result(timeout=5)
        assert task.task_name == deliver_notification.name
        assert task.params() == ([str(email.pk)], {})
        pool.submit(in_worker_thread, worker._execute, "general", task).result(timeout=5)

    email.refresh_from_db()
    assert email.status == DeliveryStatus.DELIVERED
    assert email.attempts == 1
    deliver_notification.now(str(email.pk))
    assert len(mailoutbox) == 1


def test_rollback_discards_outbound_jobs_and_notifications(user, mailoutbox):
    NotificationPreference.objects.create(
        user=user, event_type=EventType.POST_SUBMITTED, channel=Channel.WEBHOOK, is_enabled=True
    )
    with patch("apps.notifications.engine._dispatch_webhook") as webhook:
        with transaction.atomic():
            notify(user, EventType.POST_SUBMITTED, "Rolled back")
            assert Task.objects.filter(task_name=deliver_notification.name).count() == 2
            transaction.set_rollback(True)
        webhook.assert_not_called()
    assert not Notification.objects.filter(user=user).exists()
    assert not Task.objects.filter(task_name=deliver_notification.name).exists()
    assert mailoutbox == []


def test_duplicate_webhook_task_and_transient_retry(user, run_notification_jobs):
    NotificationPreference.objects.create(
        user=user, event_type=EventType.POST_APPROVED, channel=Channel.WEBHOOK, is_enabled=True
    )
    with patch("apps.notifications.engine._dispatch_webhook", side_effect=[TimeoutError("busy"), None]) as webhook:
        notification = notify(user, EventType.POST_APPROVED, "Approved", data={"webhook_url": "https://example.org"})
        webhook.assert_not_called()
        assert run_notification_jobs() == 1
        delivery = notification.deliveries.get(channel=Channel.WEBHOOK)
        assert delivery.attempts == 1
        assert delivery.next_retry_at > timezone.now()
        deliver_notification.now(str(delivery.pk))
        assert retry_failed_deliveries() == 0
        assert webhook.call_count == 1
        notification.deliveries.filter(pk=delivery.pk).update(next_retry_at=timezone.now())
        assert retry_failed_deliveries() == 1
        assert retry_failed_deliveries() == 0
        assert webhook.call_count == 2
        delivery.refresh_from_db()
        assert delivery.status == DeliveryStatus.DELIVERED
        assert delivery.next_retry_at is None
        assert delivery.attempts == 2


@pytest.mark.parametrize("change", ["unsubscribe", "deactivate", "deleted"])
def test_pending_email_rechecks_recipient(user, run_notification_jobs, mailoutbox, change):
    notification = notify(user, EventType.POST_SUBMITTED, "Approval requested")
    if change == "unsubscribe":
        NotificationPreference.objects.create(
            user=user, event_type=EventType.POST_SUBMITTED, channel=Channel.EMAIL, is_enabled=False
        )
    elif change == "deactivate":
        user.is_active = False
        user.save(update_fields=["is_active"])
    else:
        notification.delete()
    assert run_notification_jobs() == 1
    assert mailoutbox == []
    if change != "deleted":
        assert notification.deliveries.get(channel=Channel.EMAIL).status == DeliveryStatus.FAILED


def test_digest_rows_and_exhausted_retries_cannot_be_sent_by_a_new_job(user, mailoutbox):
    digest = notify(user, EventType.POST_FAILED, "Publish failed").deliveries.get(channel=Channel.EMAIL)
    deliver_notification.now(str(digest.pk))
    digest.refresh_from_db()
    assert digest.attempts == 0
    email = notify(user, EventType.POST_SUBMITTED, "Approval requested").deliveries.get(channel=Channel.EMAIL)
    email.attempts = MAX_RETRY_ATTEMPTS
    email.next_retry_at = timezone.now() - timedelta(minutes=1)
    email.save()
    deliver_notification.now(str(email.pk))
    assert retry_failed_deliveries() == 0
    email.refresh_from_db()
    assert email.status == DeliveryStatus.FAILED
    assert mailoutbox == []
