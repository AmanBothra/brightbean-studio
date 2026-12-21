"""Additional regression checks for Mento Social, using local test settings and synthetic records."""

import json
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from background_task.models import Task
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics.backfills import retry_pending_backfills
from apps.analytics.models import AnalyticsBackfillRequest
from apps.analytics.tasks import backfill_account_analytics
from apps.approvals.comments import create_comment
from apps.composer.models import Post
from apps.media_library.models import MediaAsset
from apps.media_library.services import create_asset, queue_asset_edit
from apps.media_library.tasks import process_image_edit, process_media_asset, sweep_pending_uploads
from apps.media_library.tests.test_heif_uploads import _heic
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.members.services import remove_member
from apps.notifications.engine import notify, retry_failed_deliveries, send_batched_email_digests
from apps.notifications.models import (
    Channel,
    EventType,
    Notification,
    NotificationDelivery,
    NotificationPreference,
    QuietHours,
)
from apps.notifications.tasks import deliver_notification
from apps.notifications.views import unread_count
from apps.social_accounts.models import SocialAccount
from apps.social_accounts.views import _create_or_update_account

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def owner(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return User.objects.create_user(email="owner@example.org", name="Owner")


@pytest.fixture
def workspace(owner):
    return owner.workspace_memberships.get().workspace


def test_internal_mention_after_removal(owner, workspace, mailoutbox):
    colleague = User.objects.create_user(email="alex@example.org", name="Alex")
    membership = OrgMembership.objects.create(user=colleague, organization=workspace.organization)
    WorkspaceMembership.objects.create(user=colleague, workspace=workspace, workspace_role="editor")
    post = Post.objects.create(workspace=workspace, author=owner, caption="Draft")
    create_comment(post, owner, "@Alex team-only note", "internal")
    delivery = NotificationDelivery.objects.get(notification__user=colleague, channel=Channel.EMAIL)
    assert not mailoutbox
    assert Notification.in_app_for(colleague).filter(pk=delivery.notification_id).exists()
    remove_member(workspace.organization, membership, owner)
    assert not WorkspaceMembership.objects.filter(user=colleague, workspace=workspace).exists()
    deliver_notification.now(str(delivery.pk))
    assert not any("team-only note" in mail.body for mail in mailoutbox), "Internal comment emailed after removal"
    delivery.refresh_from_db()
    assert delivery.status == "failed" and delivery.next_retry_at is None
    assert not Notification.in_app_for(colleague).filter(pk=delivery.notification_id).exists()


def test_signup_provisioning_failure_rolls_back_user():
    with (
        patch.object(WorkspaceMembership.objects, "create", side_effect=RuntimeError("provisioning failure")),
        pytest.raises(RuntimeError),
    ):
        User.objects.create_user(email="new@example.org", password="example")
    assert not User.objects.filter(email="new@example.org").exists(), "User persisted without default memberships"


def test_no_false_webhook_delivery(owner, workspace):
    NotificationPreference.objects.create(
        user=owner, event_type=EventType.POST_APPROVED, channel=Channel.WEBHOOK, is_enabled=True
    )
    n = notify(owner, EventType.POST_APPROVED, "Post approved", data={"workspace_id": str(workspace.pk)})
    d = n.deliveries.get(channel=Channel.WEBHOOK)
    with patch("httpx.post") as post:
        deliver_notification.now(str(d.pk))
    d.refresh_from_db()
    post.assert_not_called()
    assert d.status == "failed" and d.delivered_at is None and d.next_retry_at is None
    assert "destination" in d.error_message


def test_in_app_disabled_silences_badge(owner, rf):
    NotificationPreference.objects.create(
        user=owner, event_type=EventType.POST_APPROVED, channel=Channel.IN_APP, is_enabled=False
    )
    notification = notify(owner, EventType.POST_APPROVED, "Post approved")
    assert not notification.deliveries.exists()
    request = rf.get("/")
    request.user = owner
    assert json.loads(unread_count(request).content)["count"] == 0


def test_switching_digest_off_preserves_waiting_email(owner, mailoutbox):
    preferences = QuietHours.objects.create(user=owner, digest_mode=True)
    n = notify(owner, EventType.POST_SUBMITTED, "Review due")
    n.deliveries.filter(channel=Channel.EMAIL).update(batch_queued_at=timezone.now() - timedelta(hours=2))
    preferences.digest_mode = False
    preferences.save()
    for _ in range(3):
        send_batched_email_digests()
    d = n.deliveries.get(channel=Channel.EMAIL)
    assert len(mailoutbox) == 1, (d.status, d.attempts, d.error_message)


def test_daily_digest_enabled_before_worker_runs(owner, mailoutbox):
    n = notify(owner, EventType.POST_SUBMITTED, "Review due")
    d = n.deliveries.get(channel=Channel.EMAIL)
    QuietHours.objects.create(user=owner, digest_mode=True)
    deliver_notification.now(str(d.pk))
    d.refresh_from_db()
    assert not mailoutbox and d.batch_queued_at, "Individual mail still sent after enabling daily digest"
    assert d.attempts == 0 and d.next_retry_at is None
    n.deliveries.filter(channel=Channel.EMAIL).update(batch_queued_at=timezone.now() - timedelta(days=2))
    assert send_batched_email_digests() == 1
    assert len(mailoutbox) == 1 and "Review due" in mailoutbox[0].body


@pytest.mark.parametrize("edit_worker_first", [False, True])
def test_edit_requested_before_heic_processing(owner, workspace, edit_worker_first):
    payload = _heic().getvalue()
    asset = create_asset(
        workspace.organization, workspace, SimpleUploadedFile("photo.heic", payload, content_type="image/heic"), owner
    )
    original = asset.file.name
    v = queue_asset_edit(asset, {"rotate": "90"}, owner)
    if edit_worker_first:
        with patch("apps.media_library.tasks.process_image_edit") as reschedule:
            process_image_edit.now(str(v.pk), {"rotate": 90})
        reschedule.assert_called_once_with(str(v.pk), {"rotate": 90}, schedule=5)
        assert asset.versions.get().is_pending
    process_media_asset.now(str(asset.pk))
    asset.refresh_from_db()
    assert asset.processing_status == "completed"
    v.refresh_from_db()
    assert v.file.name == asset.file.name and v.mime_type == "image/jpeg"
    assert not asset.file.storage.exists(original)
    process_image_edit.now(str(v.pk), {"rotate": 90})
    asset.refresh_from_db()
    assert (asset.width, asset.height) == (200, 400), (asset.width, asset.height, asset.versions.count())


def test_rolled_back_upload_leaves_no_storage_object(owner, workspace, tmp_path):
    with transaction.atomic():
        asset = create_asset(
            workspace.organization,
            workspace,
            SimpleUploadedFile("photo.heic", _heic().getvalue(), content_type="image/heic"),
            owner,
        )
        transaction.set_rollback(True)
    assert not MediaAsset.objects.filter(pk=asset.pk).exists()
    assert not Task.objects.filter(task_name=process_media_asset.name).exists()
    assert not (tmp_path / asset.file.name).is_file(), "Database rollback left an untracked upload"
    staged = next((tmp_path / "upload_staging").iterdir())
    sweep_pending_uploads.now()
    assert staged.exists()
    old = (timezone.now() - timedelta(days=2)).timestamp()
    os.utime(staged, (old, old))
    sweep_pending_uploads.now()
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


def test_backfill_failure_does_not_fail_a_committed_connection(workspace):
    profile = SimpleNamespace(platform_id="example", name="Example", handle="handle", avatar_url="", follower_count=1)
    with patch("apps.analytics.tasks.backfill_account_analytics", side_effect=RuntimeError("queue unavailable")):
        _create_or_update_account(
            workspace_id=workspace.pk, platform="linkedin_personal", profile=profile, access_token="example"
        )
    account = SocialAccount.objects.get(workspace=workspace, account_platform_id="example")
    assert AnalyticsBackfillRequest.objects.filter(account=account).exists()
    retry_pending_backfills()
    retry_pending_backfills()
    assert not AnalyticsBackfillRequest.objects.filter(account=account).exists()
    assert Task.objects.get(task_name=backfill_account_analytics.name).params() == ([str(account.pk)], {})


def test_full_save_on_reconnect(workspace):
    account = SocialAccount.objects.create(
        workspace=workspace,
        platform="linkedin_personal",
        account_platform_id="example",
        account_name="Test",
        oauth_access_token="old",
    )
    jobs = Task.objects.filter(task_name=backfill_account_analytics.name)
    assert jobs.count() == 1
    jobs.delete()
    account.oauth_access_token = "new"
    account.save()
    assert jobs.count() == 1, "Full save persisted new credentials without queueing a backfill"
    jobs.delete()
    account.account_name = "Renamed"
    account.save()
    assert not jobs.exists()


@pytest.mark.parametrize("htmx", [False, True])
def test_restore_reports_publishing_conflict(owner, workspace, client, htmx):
    from django.urls import reverse

    from apps.composer.models import PlatformPost, PostMedia
    from apps.media_library.models import MediaAssetVersion
    from apps.media_library.tests.test_asset_processing import _png_bytes

    owner.tos_accepted_at = timezone.now()
    owner.save(update_fields=["tos_accepted_at"])
    client.force_login(owner)
    account = SocialAccount.objects.create(
        workspace=workspace, platform="facebook", account_name="Page", account_platform_id="test"
    )
    post = Post.objects.create(workspace=workspace, author=owner, caption="Review")
    PlatformPost.objects.create(post=post, social_account=account, status="publishing")
    asset = MediaAsset.objects.create(
        organization=workspace.organization,
        workspace=workspace,
        filename="new.png",
        media_type="image",
        file=SimpleUploadedFile("new.png", _png_bytes(5, 6)),
    )
    PostMedia.objects.create(post=post, media_asset=asset)
    version = MediaAssetVersion.objects.create(
        media_asset=asset,
        file=SimpleUploadedFile("old.png", _png_bytes(6, 5)),
        version_number=1,
        width=6,
        height=5,
        file_size=78,
    )
    url = reverse("media_library:version_restore", args=[workspace.id, asset.id, version.id])
    original = asset.file.name
    response = client.post(url, headers={"HX-Request": "true"} if htmx else {})
    assert response.status_code == 409 and b"publishing" in response.content
    asset.refresh_from_db()
    assert asset.file.name == original and asset.current_version_id is None
    assert asset.versions.get() == version


def test_active_asset_bytes_after_resize_respect_quota(owner, workspace, settings):
    from apps.media_library.quotas import used_storage_bytes
    from apps.media_library.tests.test_asset_processing import _png_bytes

    settings.STORAGE_QUOTA_ENABLED = True
    settings.STORAGE_QUOTA_DEFAULT = 1024
    asset = create_asset(
        workspace.organization,
        workspace,
        SimpleUploadedFile("small.png", _png_bytes(10, 10), content_type="image/png"),
        owner,
    )
    process_media_asset.now(str(asset.pk))
    asset.refresh_from_db()
    assert used_storage_bytes(workspace.organization) <= 1024
    original = asset.file.name
    version = queue_asset_edit(asset, {"resize_width": "800", "resize_height": "800"}, owner)
    process_image_edit.now(str(version.pk), {"resize": {"width": 800, "height": 800}})
    assert used_storage_bytes(workspace.organization) <= 1024
    asset.refresh_from_db()
    assert asset.file.name == original and asset.file.storage.exists(original)
    assert not asset.versions.exists()
    assert (asset.width, asset.height) == (10, 10)


@pytest.mark.parametrize("revoke", ["role", "parent", "membership"])
def test_digest_omits_inaccessible_mention_but_keeps_other_messages(owner, workspace, mailoutbox, revoke):
    colleague = User.objects.create_user(email="alex@example.org", name="Alex")
    QuietHours.objects.create(user=colleague, digest_mode=True)
    OrgMembership.objects.create(user=colleague, organization=workspace.organization)
    member = WorkspaceMembership.objects.create(user=colleague, workspace=workspace, workspace_role="editor")
    post = Post.objects.create(workspace=workspace, author=owner, caption="Draft")
    parent = create_comment(post, owner, "Discussion", "internal")
    create_comment(post, owner, "@Alex private reply", "external", parent_id=parent.pk)
    notify(colleague, EventType.POST_SUBMITTED, "Available submission")
    deliveries = NotificationDelivery.objects.filter(channel=Channel.EMAIL, notification__user=colleague)
    deliveries.update(batch_queued_at=timezone.now() - timedelta(days=2))
    if revoke == "role":
        member.workspace_role = "client"
        member.save()
    elif revoke == "parent":
        parent.deleted_at = timezone.now()
        parent.save()
    else:
        member.delete()
    assert send_batched_email_digests() == 1
    assert len(mailoutbox) == 1 and "Available submission" in mailoutbox[0].body
    assert "private reply" not in mailoutbox[0].body
    assert deliveries.get(notification__event_type=EventType.COMMENT_MENTION).status == "failed"


def test_mention_retry_rechecks_visibility(owner, workspace, mailoutbox):
    colleague = User.objects.create_user(email="alex@example.org", name="Alex")
    OrgMembership.objects.create(user=colleague, organization=workspace.organization)
    member = WorkspaceMembership.objects.create(user=colleague, workspace=workspace, workspace_role="editor")
    post = Post.objects.create(workspace=workspace, author=owner, caption="Draft")
    create_comment(post, owner, "@Alex private", "internal")
    delivery = NotificationDelivery.objects.get(notification__user=colleague, channel=Channel.EMAIL)
    with patch("apps.notifications.engine._dispatch_email", side_effect=TimeoutError) as send:
        deliver_notification.now(str(delivery.pk))
    send.assert_called_once()
    member.workspace_role = "client"
    member.save()
    NotificationDelivery.objects.filter(pk=delivery.pk).update(next_retry_at=timezone.now())
    assert retry_failed_deliveries() == 1
    assert not mailoutbox
    create_comment(post, owner, "@Alex public", "external")
    external = NotificationDelivery.objects.exclude(pk=delivery.pk).get(
        notification__user=colleague, channel=Channel.EMAIL
    )
    deliver_notification.now(str(external.pk))
    assert len(mailoutbox) == 1 and "@Alex public" in mailoutbox[0].body


def test_disabled_in_app_stays_out_of_history_and_read_actions(owner, client):
    owner.tos_accepted_at = timezone.now()
    owner.save(update_fields=["tos_accepted_at"])
    client.force_login(owner)
    preference = NotificationPreference.objects.create(
        user=owner, event_type=EventType.POST_SUBMITTED, channel=Channel.IN_APP, is_enabled=False
    )
    hidden = notify(owner, EventType.POST_SUBMITTED, "Email only")
    assert hidden.deliveries.get().channel == Channel.EMAIL
    preference.is_enabled = True
    preference.save()
    visible = notify(owner, EventType.POST_SUBMITTED, "Visible submission")
    for path in ("/notifications/", "/notifications/drawer/"):
        response = client.get(path)
        assert response.status_code == 200
        assert b"Visible submission" in response.content and b"Email only" not in response.content
        assert response.context["unread_notification_count"] == 1
    client.post(f"/notifications/{hidden.pk}/read/")
    client.post("/notifications/mark-all-read/")
    hidden.refresh_from_db()
    visible.refresh_from_db()
    assert not hidden.is_read and visible.is_read


@pytest.mark.parametrize("callback_fails", [False, True])
def test_nested_upload_publication_recovers_after_commit(owner, workspace, tmp_path, callback_fails):
    from apps.media_library.staging import move_upload
    from apps.media_library.tests.test_asset_processing import _png_bytes

    payload = _png_bytes(18, 11)
    with (
        patch("apps.media_library.staging.move_upload", side_effect=OSError if callback_fails else move_upload),
        transaction.atomic(),
    ):
        asset = create_asset(
            workspace.organization,
            workspace,
            SimpleUploadedFile("photo.png", payload, content_type="image/png"),
            owner,
        )
        path = tmp_path / asset.file.name
        assert not path.exists()
    assert path.exists() != callback_fails
    process_media_asset.now(str(asset.pk))
    asset.refresh_from_db()
    assert asset.processing_status == "completed" and path.read_bytes() == payload
    assert not list((tmp_path / "upload_staging").iterdir())


def test_upload_enqueue_failure_cleans_bytes(owner, workspace, tmp_path):
    from apps.media_library.tests.test_asset_processing import _png_bytes

    with patch("apps.media_library.tasks.process_media_asset", side_effect=RuntimeError), pytest.raises(RuntimeError):
        create_asset(
            workspace.organization,
            workspace,
            SimpleUploadedFile("photo.png", _png_bytes(12, 12), content_type="image/png"),
            owner,
        )
    assert not MediaAsset.objects.exists()
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


@pytest.mark.parametrize("failed", [False, True])
def test_bucket_staging_only_removes_source_after_copy(failed):
    from unittest.mock import Mock

    from apps.media_library import storage

    client = Mock()
    source, target = "upload_staging/file.jpg", "media_library/uploads/file.jpg"
    with (
        patch.object(storage, "is_s3_backend", return_value=True),
        patch.object(storage, "_client_and_bucket", return_value=(client, "bucket")),
        patch.object(storage, "_normalize", side_effect=lambda name: "prefix/" + name),
        patch.object(storage.default_storage, "delete") as delete,
    ):
        if failed:
            client.copy_object.side_effect = TimeoutError()
            with pytest.raises(TimeoutError):
                storage.move_upload(source, target)
            delete.assert_not_called()
        else:
            storage.move_upload(source, target)
            delete.assert_called_once_with(source)
    client.copy_object.assert_called_once_with(
        Bucket="bucket", Key="prefix/" + target, CopySource={"Bucket": "bucket", "Key": "prefix/" + source}
    )
