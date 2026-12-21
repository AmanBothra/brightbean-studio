"""Worker access, upload recovery and upgrade regressions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import pytest
from background_task.models import CompletedTask, Task
from background_task.tasks import bg_runner
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from PIL import Image

from apps.accounts.models import User
from apps.approvals.services import submit_for_review
from apps.approvals.tasks import _escalate, _remind_clients, _remind_reviewers
from apps.common.db import in_worker_thread
from apps.composer.models import PlatformPost, Post
from apps.inbox.models import InboxMessage
from apps.inbox.tasks import InboxSyncEngine
from apps.media_library import tasks as media
from apps.media_library.services import create_asset, queue_asset_edit, restore_version
from apps.media_library.tests.test_asset_processing import _png_bytes
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.members.services import remove_member
from apps.notifications.engine import notify, send_batched_email_digests
from apps.notifications.models import (
    Channel,
    DeliveryStatus,
    EventType,
    Notification,
    NotificationDelivery,
    NotificationPreference,
    QuietHours,
)
from apps.notifications.tasks import deliver_notification
from apps.social_accounts.models import SocialAccount

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def owner(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return User.objects.create_user(email="owner@example.org", name="Owner")


@pytest.fixture
def workspace(owner):
    return owner.workspace_memberships.get().workspace


@pytest.fixture
def manager(workspace):
    user = User.objects.create_user(email="reviewer@example.org", name="Manager")
    OrgMembership.objects.create(organization=workspace.organization, user=user)
    WorkspaceMembership.objects.create(workspace=workspace, user=user, workspace_role="manager")
    return user


@pytest.fixture
def channel(workspace):
    return SocialAccount.objects.create(
        workspace=workspace, platform="facebook", account_name="Demo", account_platform_id="sample"
    )


def revoke(owner, workspace, manager):
    remove_member(
        workspace.organization, OrgMembership.objects.get(organization=workspace.organization, user=manager), owner
    )
    assert not WorkspaceMembership.objects.filter(workspace=workspace, user=manager).exists()


@pytest.mark.parametrize("mode", ["individual", "digest", "drawer"])
def test_review_request_after_removal(owner, workspace, manager, channel, mailoutbox, mode):
    if mode == "digest":
        QuietHours.objects.create(user=manager, digest_mode=True)
    post = Post.objects.create(author=owner, workspace=workspace, caption="Private launch draft")
    PlatformPost.objects.create(post=post, social_account=channel, status="draft")
    submit_for_review(post, owner, workspace)
    row = NotificationDelivery.objects.get(channel=Channel.EMAIL, notification__user=manager)
    assert row.notification.event_type == EventType.POST_SUBMITTED and not mailoutbox
    assert Notification.in_app_for(manager).filter(pk=row.notification_id).exists()
    revoke(owner, workspace, manager)
    if mode == "drawer":
        assert not Notification.in_app_for(manager).filter(pk=row.notification_id).exists()
        return
    if mode == "digest":
        assert row.batch_queued_at
        NotificationDelivery.objects.filter(pk=row.pk).update(batch_queued_at=timezone.now() - timedelta(days=2))
        send_batched_email_digests()
    else:
        deliver_notification.now(str(row.pk))
    assert not any("Private launch draft" in m.body and manager.email in m.to for m in mailoutbox)


def test_inbox_excerpt_after_removal(owner, workspace, manager, channel, mailoutbox):
    NotificationPreference.objects.create(
        user=manager, event_type=EventType.NEW_INBOX_MESSAGE, channel=Channel.EMAIL, is_enabled=True
    )
    msg = InboxMessage.objects.create(
        workspace=workspace,
        social_account=channel,
        platform_message_id="example",
        message_type="dm",
        sender_name="Customer",
        body="Private customer question",
        received_at=timezone.now(),
    )
    InboxSyncEngine()._notify_new_message(msg)
    row = NotificationDelivery.objects.get(channel=Channel.EMAIL, notification__user=manager)
    assert Notification.in_app_for(manager).filter(pk=row.notification_id).exists()
    revoke(owner, workspace, manager)
    deliver_notification.now(str(row.pk))
    assert not any("Private customer question" in m.body and manager.email in m.to for m in mailoutbox)


def upload(owner, workspace):
    return create_asset(
        workspace.organization,
        workspace,
        SimpleUploadedFile("original.png", _png_bytes(40, 20), content_type="image/png"),
        owner,
    )


def test_upload_worker_cannot_overwrite_edited_dimensions(owner, workspace):
    asset = upload(owner, workspace)
    version = queue_asset_edit(asset, {"rotate": "90"}, owner)
    process = media._process_image

    def interleaved_process(current):
        process(current)
        # Pause the upload after metadata extraction. Run the actual edit on another DB connection.
        with ThreadPoolExecutor(1) as pool:
            pool.submit(in_worker_thread, media.process_image_edit.now, str(version.pk), {"rotate": 90}).result(
                timeout=10
            )

    with patch.object(media, "_process_image", side_effect=interleaved_process):
        media.process_media_asset.now(str(asset.pk))
    asset.refresh_from_db()
    version.refresh_from_db()
    assert asset.current_version_id == version.pk
    with Image.open(asset.file.path) as img:
        assert (version.width, version.height) == img.size == (20, 40)
        assert (asset.width, asset.height) == img.size


def test_edit_survives_interrupted_upload_publication(owner, workspace):
    with (
        patch("apps.media_library.staging.move_upload", side_effect=OSError("temporary storage failure")),
        transaction.atomic(),
    ):
        asset = upload(owner, workspace)
    assert not asset.file.storage.exists(asset.file.name)
    # Simulate a transient outage extending through the first upload task.
    # Its retry moves behind the edit even with a single general worker.
    with patch("apps.media_library.staging.move_upload", side_effect=OSError("still offline")):
        bg_runner(media.process_media_asset, Task.objects.get(task_name=media.process_media_asset.name))
    deferred = Task.objects.get(task_name=media.process_media_asset.name)
    assert deferred.attempts == 1
    version = queue_asset_edit(asset, {"rotate": "90"}, owner)
    edit = Task.objects.get(task_name=media.process_image_edit.name)
    assert edit.run_at < deferred.run_at
    bg_runner(media.process_image_edit, edit)
    bg_runner(media.process_media_asset, deferred)
    asset.refresh_from_db()
    assert asset.processing_status == "completed"
    assert asset.current_version_id == version.pk
    assert (asset.width, asset.height) == (20, 40)


@pytest.mark.parametrize("convert_after_upgrade", [False, True], ids=["png", "queued-heic"])
def test_edit_queued_before_upgrade(owner, workspace, convert_after_upgrade):
    if convert_after_upgrade:
        from apps.media_library.tests.test_heif_uploads import _heic

        asset = create_asset(
            workspace.organization,
            workspace,
            SimpleUploadedFile("photo.heic", _heic((40, 20)).getvalue(), content_type="image/heic"),
            owner,
        )
    else:
        asset = upload(owner, workspace)
        media.process_media_asset.now(str(asset.pk))
    asset.refresh_from_db()
    assert connection.settings_dict["NAME"].startswith("test_"), "Requires a disposable test database"
    before = [("media_library", "0003_pendingupload")]
    after = [("media_library", "0004_mediaassetversion_filename_and_more")]
    executor = MigrationExecutor(connection)
    original = executor.loader.project_state(before).apps
    try:
        executor.migrate(before)
        version = original.get_model("media_library", "MediaAssetVersion").objects.create(
            media_asset_id=asset.pk,
            version_number=1,
            file=asset.file.name,
            file_size=asset.file_size,
            created_by_id=owner.pk,
            change_description="Rotated 90deg",
        )
        original.get_model("media_library", "MediaAsset").objects.filter(pk=asset.pk).update(
            current_version_id=version.pk
        )
        media.process_image_edit(str(version.pk), {"rotate": 90})
    finally:
        MigrationExecutor(connection).migrate(after)
    if convert_after_upgrade:
        bg_runner(media.process_media_asset, Task.objects.get(task_name=media.process_media_asset.name))
        asset.refresh_from_db()
        assert asset.mime_type == "image/jpeg"
        assert (asset.width, asset.height) == (40, 20)
    bg_runner(media.process_image_edit, Task.objects.get(task_name=media.process_image_edit.name))
    assert CompletedTask.objects.filter(task_name=media.process_image_edit.name, failed_at__isnull=True).exists()
    assert not Task.objects.filter(task_name=media.process_image_edit.name).exists()
    asset.refresh_from_db()
    assert (asset.width, asset.height) == (20, 40)
    with Image.open(asset.current_version.file.path) as img:
        assert img.size == (20, 40), (img.size, asset.current_version.is_pending)


@pytest.mark.parametrize("event", [EventType.APPROVAL_REMINDER, EventType.APPROVAL_STALLED])
def test_internal_notification_after_demotion(owner, workspace, manager, channel, mailoutbox, event):
    post = Post.objects.create(author=owner, workspace=workspace, caption="Private launch draft")
    PlatformPost.objects.create(post=post, social_account=channel, status="draft")
    submit_for_review(post, owner, workspace)
    if event == EventType.APPROVAL_REMINDER:
        _remind_reviewers(post)
    else:
        _escalate(post, "pending_review")
    row = NotificationDelivery.objects.get(
        channel=Channel.EMAIL, notification__user=manager, notification__event_type=event
    )
    assert Notification.in_app_for(manager).filter(pk=row.notification_id).exists()
    WorkspaceMembership.objects.filter(workspace=workspace, user=manager).update(workspace_role="client")
    deliver_notification.now(str(row.pk))
    emailed = any("Private launch draft" in m.body and manager.email in m.to for m in mailoutbox)
    visible = Notification.in_app_for(manager).filter(pk=row.notification_id).exists()
    assert (emailed, visible) == (False, False)
    row.refresh_from_db()
    assert row.status == DeliveryStatus.FAILED

    if event == EventType.APPROVAL_REMINDER:
        # Client-facing reminders must remain deliverable for the same user.
        _remind_clients(post)
        prompt = NotificationDelivery.objects.get(
            channel=Channel.EMAIL, notification__user=manager, notification__data__stage="pending_client"
        )
        deliver_notification.now(str(prompt.pk))
        assert Notification.in_app_for(manager).filter(pk=prompt.notification_id).exists()
        assert any(manager.email in m.to and "Private launch draft" not in m.body for m in mailoutbox)


def test_pre_upgrade_publish_failure(owner, workspace, manager, channel, mailoutbox):
    post = Post.objects.create(author=manager, workspace=workspace, caption="Private launch draft")
    pp = PlatformPost.objects.create(post=post, social_account=channel, status="failed")
    n = notify(
        manager,
        EventType.POST_FAILED,
        "Failed",
        body="private failure",
        data={"post_id": str(post.pk), "platform_post_id": str(pp.pk), "platform": channel.platform},
    )
    NotificationDelivery.objects.filter(notification=n, channel=Channel.EMAIL).update(
        batch_queued_at=timezone.now() - timedelta(days=2)
    )
    invalid = Notification.objects.create(
        user=manager, event_type=EventType.POST_FAILED, title="Invalid post", data={"post_id": "malformed"}
    )
    assert not Notification.in_app_for(manager).filter(pk=invalid.pk).exists()
    assert Notification.in_app_for(manager).filter(pk=n.pk).exists()
    revoke(owner, workspace, manager)
    send_batched_email_digests()
    emailed = any("private failure" in m.body and manager.email in m.to for m in mailoutbox)
    visible = Notification.in_app_for(manager).filter(pk=n.pk).exists()
    assert (emailed, visible) == (False, False)
    assert n.deliveries.get(channel=Channel.EMAIL).status == DeliveryStatus.FAILED


def test_restore_original_when_edit_won_upload_race(owner, workspace):
    asset = upload(owner, workspace)
    version = queue_asset_edit(asset, {"rotate": "90"}, owner)
    bg_runner(media.process_image_edit, Task.objects.get(task_name=media.process_image_edit.name))
    bg_runner(media.process_media_asset, Task.objects.get(task_name=media.process_media_asset.name))
    asset.refresh_from_db()
    assert asset.current_version_id == version.pk
    original = asset.versions.get(version_number=0)
    restored = restore_version(asset, original, owner)
    restored.refresh_from_db()
    assert (restored.width, restored.height) == (40, 20)
    asset.refresh_from_db()
    assert asset.processing_status == "completed"
    with Image.open(asset.file.path) as img:
        assert img.size == (40, 20)
        assert (asset.width, asset.height) == img.size
