"""Cross-app regression tests for Mento Social's authoring and publishing workflows."""

import io
import uuid
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.accounts.models import User
from apps.analytics.models import PostInsightsSnapshot
from apps.analytics.services import all_posts_for
from apps.approvals import services
from apps.calendar.services import create_default_queue_and_slots
from apps.client_portal.models import MagicLinkToken
from apps.client_portal.services import consume_magic_link
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.media_library.tasks import cleanup_storage, run_orphaned_media_sweep
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.publisher.engine import PublishEngine
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import PublishError
from providers.pinterest import PinterestProvider

pytestmark = pytest.mark.django_db


@pytest.fixture
def workspace(user, client):
    workspace = WorkspaceMembership.objects.get(user=user).workspace
    client.force_login(user)
    return workspace


@pytest.fixture
def account(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="facebook",
        account_name="Page",
        account_platform_id="page",
        connection_status="connected",
    )


@pytest.fixture
def channel(workspace, account, user):
    post = Post.objects.create(workspace=workspace, author=user, caption="Original")
    return PlatformPost.objects.create(post=post, social_account=account, status="draft")


def photo():
    buf = io.BytesIO()
    Image.new("RGB", (12, 9)).save(buf, format="PNG")
    return SimpleUploadedFile("sample.png", buf.getvalue(), content_type="image/png")


def asset(workspace, *, shared=False):
    return MediaAsset.objects.create(
        workspace=None if shared else workspace,
        organization=workspace.organization,
        filename="sample.png",
        file=photo(),
        media_type="image",
    )


def test_recurring_sweep_preserves_library(workspace):
    assets = [asset(workspace), asset(workspace), asset(workspace, shared=True)]
    MediaAsset.objects.filter(pk=assets[0].pk).update(is_starred=True)
    MediaAsset.objects.update(created_at=timezone.now() - timedelta(days=60))
    run_orphaned_media_sweep.now()
    assert MediaAsset.objects.count() == 3
    assert all(a.file.storage.exists(a.file.name) for a in assets)


def test_autosave_enforces_ownership_status_and_workspace(client, user, workspace, channel):
    other = User.objects.create_user(email="other@example.com")
    url = reverse("composer:autosave", args=[workspace.pk])
    data = {
        "_autosave_post_id": str(channel.post_id),
        "caption": "Changed",
        "selected_accounts": str(channel.social_account_id),
    }
    WorkspaceMembership.objects.filter(user=user, workspace=workspace).update(workspace_role="contributor")
    channel.post.author = other
    channel.post.save()
    assert client.post(url, data).status_code == 403
    channel.post.author = user
    channel.post.save()
    foreign = SocialAccount.objects.create(
        workspace=WorkspaceMembership.objects.get(user=other).workspace,
        platform="facebook",
        account_platform_id="foreign",
        account_name="Other",
    )
    assert client.post(url, {**data, "selected_accounts": str(foreign.pk)}).status_code == 400
    channel.refresh_from_db()
    assert channel.post.caption == "Original"
    channel.status = "published"
    channel.save()
    assert b"Read-only" in client.post(url, data).content
    channel.post.refresh_from_db()
    assert channel.post.caption == "Original"
    channel.social_account = foreign
    with pytest.raises(PublishError, match="does not belong"):
        PublishEngine()._dispatch_to_provider(channel)


@pytest.mark.parametrize(
    "action", ["submit_for_approval", "add_to_queue", "add_to_queue_priority", "save_draft", "autosave"]
)
def test_pending_shared_attachment_in_its_own_tab(client, workspace, account, action):
    create_default_queue_and_slots(account)
    picked, other = asset(workspace, shared=True), asset(workspace)
    tab, second = str(uuid.uuid4()), str(uuid.uuid4())
    for tab_id, image in [(tab, picked), (second, other)]:
        result = client.post(
            reverse("composer:attach_pending_media", args=[workspace.pk]),
            {"media_asset_id": str(image.pk)},
            HTTP_X_COMPOSER_ID=tab_id,
        )
        assert result.status_code == 200
    route = "composer:autosave" if action == "autosave" else "composer:save_post"
    result = client.post(
        reverse(route, args=[workspace.pk]),
        {"action": action, "caption": "Test", "selected_accounts": str(account.pk), "composer_id": tab},
        HTTP_HX_REQUEST="true",
    )
    assert result.status_code in (200, 204, 302), result.content
    assert Post.objects.get(caption="Test").media_attachments.get().media_asset_id == picked.pk
    assert f"pending_media_{workspace.pk}_{tab}" not in client.session
    assert client.session[f"pending_media_{workspace.pk}_{second}"] == [str(other.pk)]


def test_chip_and_bulk_cannot_approve_client_stage(client, user, workspace, channel):
    workspace.approval_workflow_mode = "required_internal_and_client"
    workspace.save()
    channel.status = "pending_review"
    channel.save()
    result = client.post(
        reverse("composer:transition_platform_post", args=[workspace.pk, channel.post_id, channel.pk]),
        {"target_status": "approved"},
    )
    assert result.json()["status"] == "pending_client"
    assert not services.bulk_approve([channel.post_id], user, workspace)[0][1]
    channel.refresh_from_db()
    assert channel.status == "pending_client"
    assert channel.reviewed_revision


def test_claim_rechecks_calendar_retry_and_worker_state(channel):
    now = timezone.now()
    channel.status = "scheduled"
    channel.scheduled_at = now - timedelta(minutes=1)
    channel.save()
    engine = PublishEngine()
    due = engine._get_due_platform_posts()
    assert channel in due
    qs = PlatformPost.objects.filter(pk=channel.pk)
    qs.update(scheduled_at=now + timedelta(hours=2))
    assert not engine._publish_post_group(channel.post, due)
    qs.update(scheduled_at=channel.scheduled_at, retry_count=1, next_retry_at=now + timedelta(hours=1))
    assert not engine._claim_due(channel.post, due)
    qs.update(next_retry_at=now)
    assert len(engine._claim_due(channel.post, due)) == 1
    assert not PublishEngine()._claim_due(channel.post, due)


def test_worker_does_not_send_changed_approved_content(user, workspace, channel):
    channel.status = "pending_review"
    channel.save()
    assert services.approve_post(channel, user, workspace)
    PlatformPost.objects.filter(pk=channel.pk).update(
        status="scheduled", scheduled_at=timezone.now(), platform_specific_title="Changed"
    )
    assert not PublishEngine()._claim_due(channel.post, [channel])
    channel.refresh_from_db()
    assert channel.status == "pending_review"


def test_global_org_uses_active_workspace_and_rejects_stale_form(workspace, user, organization, client):
    second = Workspace.objects.create(organization=organization, name="Second")
    OrgMembership.objects.create(organization=organization, user=user, org_role="admin")
    WorkspaceMembership.objects.create(workspace=second, user=user, workspace_role="manager")
    user.last_workspace_id = second.pk
    user.save()
    url = reverse("organizations:settings")
    page = client.get(url)
    assert page.context["organization"] == organization
    assert (
        client.post(
            url, {"organization_id": str(workspace.organization_id), "action": "update_name", "name": "Stale"}
        ).status_code
        == 403
    )
    OrgMembership.objects.filter(user=user, organization=organization).delete()
    assert client.get(url).status_code == 403


@pytest.mark.parametrize("change", ["demote", "remove", "archive", "deactivate"])
def test_portal_is_limited_to_active_clients(workspace, user, client, change):
    portal = Workspace.objects.create(organization=workspace.organization, name="Portal")
    membership = WorkspaceMembership.objects.create(user=user, workspace=portal, workspace_role="client")
    token = MagicLinkToken.objects.create(user=user, workspace=portal)
    session = client.session
    session.update({"is_portal_session": True, "portal_workspace_id": str(portal.pk)})
    session.save()
    assert client.get(reverse("workspaces:settings", args=[workspace.pk])).status_code == 403
    if change == "remove":
        membership.delete()
    elif change == "archive":
        portal.is_archived = True
        portal.save()
    elif change == "deactivate":
        user.is_active = False
        user.save()
    else:
        membership.workspace_role = "manager"
        membership.save()
    assert not consume_magic_link(token.token)[2]
    assert client.get(reverse("client_portal:approval_queue")).status_code == 302
    token.refresh_from_db()
    assert not token.is_consumed


def test_archived_workspace_blocks_writes_and_allows_restore(client, workspace, account):
    workspace.is_archived = True
    workspace.save()
    result = client.post(
        reverse("composer:save_post", args=[workspace.pk]), {"caption": "blocked", "selected_accounts": str(account.pk)}
    )
    assert result.status_code == 403
    assert not Post.objects.filter(workspace=workspace).exists()
    assert (
        client.post(reverse("workspaces:settings", args=[workspace.pk]), {"action": "unarchive_workspace"}).status_code
        == 302
    )
    workspace.refresh_from_db()
    assert not workspace.is_archived


@pytest.mark.parametrize("shared", [True, False])
def test_quota_mixed_batch_and_html_error(shared, settings, client, workspace):
    settings.STORAGE_QUOTA_ENABLED = True
    settings.STORAGE_QUOTA_DEFAULT = photo().size
    url = reverse("media_library_org:shared_upload") if shared else reverse("media_library:upload", args=[workspace.pk])
    response = client.post(url, {"files": [photo(), photo()]})
    assert [item["status"] for item in response.json()["results"]] == ["ok", "error"]
    assert client.post(url, {"files": photo()}).status_code == 413
    html = client.post(url, {"files": photo()}, HTTP_HX_REQUEST="true")
    assert b"Storage limit reached" in html.content
    assert MediaAsset.objects.count() == 1


def test_storage_cleanup_waits_for_commit_and_honors_references(workspace, django_capture_on_commit_callbacks):
    media = asset(workspace)
    storage = media.file.storage
    copy = asset(workspace, shared=True)
    version = media.versions.create(
        version_number=1, file=copy.file.name, thumbnail=ContentFile(b"thumb", name="thumb.png")
    )
    original, thumb = media.file.name, version.thumbnail.name
    with patch("apps.media_library.tasks.cleanup_storage", side_effect=cleanup_storage.now):
        with django_capture_on_commit_callbacks(execute=True), transaction.atomic():
            Workspace.objects.filter(pk=workspace.pk).delete()
            transaction.set_rollback(True)
        assert storage.exists(original)
        with django_capture_on_commit_callbacks(execute=True):
            workspace.delete()
            assert storage.exists(original)
    assert not storage.exists(original) and not storage.exists(thumb)
    assert storage.exists(copy.file.name)


def test_analytics_paginates_latest_metrics_without_per_row_queries(account, workspace, user):
    counts = []
    for n in range(40):
        post = Post.objects.create(workspace=workspace, author=user, caption=str(n))
        pp = PlatformPost.objects.create(
            post=post, social_account=account, status="published", published_at=timezone.now()
        )
        PostInsightsSnapshot.objects.create(platform_post=pp, metric_key="reach", date=timezone.localdate(), value=n)
        if n in (9, 39):
            with CaptureQueriesContext(connection) as queries:
                result = all_posts_for(account, days_filter=None, sort_key="reach", page_size=5)
            assert result["total"] == n + 1
            assert len(result["rows"]) == 5
            assert result["rows"][0]["caption"] == str(n)
            counts.append(len(queries))
    assert counts[0] == counts[1] <= 5


@pytest.mark.parametrize("video", [True, False])
def test_pinterest_worker_uses_media_type_and_shared_cover(channel, workspace, video):
    channel.social_account.platform = "pinterest"
    media = asset(workspace)
    if video:
        media.media_type = "video"
        media.save()
    PostMedia.objects.create(post=channel.post, media_asset=media, position=0)
    cover = asset(workspace, shared=True)
    channel.platform_extra = {"board_id": "board", "cover_image_asset_id": str(cover.pk)}
    provider = PinterestProvider({})
    with (
        patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "local")),
        patch.object(provider, "_request") as send,
    ):
        send.return_value.json.return_value = {
            "media_id": "123",
            "id": "pin",
            "upload_url": "https://upload.example.invalid/",
            "upload_parameters": {"key": "video"},
            "status": "succeeded",
        }
        PublishEngine()._dispatch_to_provider(channel, media_cache=Mock(**{"path_for.return_value": media.file.path}))
    payload = send.call_args.kwargs["json"]["media_source"]
    assert payload["source_type"] == ("video_id" if video else "image_url")
    if video:
        assert payload["cover_image_data"]
        assert payload["cover_image_content_type"] == "image/png"
        upload = send.call_args_list[1]
        assert upload.args == ("POST", "https://upload.example.invalid/")
        assert upload.kwargs["data"] == {"key": "video"}
        assert "file" in upload.kwargs["files"]
        assert "access_token" not in upload.kwargs
        assert send.call_args_list[2].args[0] == "GET"


def test_stale_approval_form_cannot_sign_off_new_copy(workspace, user, channel):
    from apps.composer.review import review_stamp

    channel.status = "pending_review"
    channel.save()
    stamp = review_stamp([channel], "pending_review")
    channel.post.caption = "New copy"
    channel.post.save()
    with pytest.raises(ValueError, match="Content changed"):
        services.approve_post(channel.post, user, workspace, stamp=stamp)
    channel.refresh_from_db()
    assert channel.status == "pending_review"


def test_internal_reminders_skip_clients(channel, user, workspace):
    from apps.approvals.tasks import _remind_reviewers

    client_user = User.objects.create_user(email="portal@example.com")
    WorkspaceMembership.objects.create(workspace=workspace, user=client_user, workspace_role="client")
    with patch("apps.approvals.services.notify") as submit, patch("apps.approvals.tasks.notify") as remind:
        services.submit_for_review(channel.post, user, workspace)
        _remind_reviewers(channel.post)
        assert all(call.kwargs["user"] != client_user for call in submit.call_args_list + remind.call_args_list)
        assert remind.called


def test_csv_without_direct_publishing_stays_draft_even_when_optional(user, workspace, account, client):
    workspace.approval_workflow_mode = "optional"
    workspace.save()
    WorkspaceMembership.objects.filter(user=user, workspace=workspace).update(workspace_role="contributor")
    session = client.session
    session[f"csv_import_{workspace.pk}"] = {"rows": [["Imported", "2030-01-01", "12:00", account.platform]]}
    session[f"csv_mapping_{workspace.pk}"] = {"caption": 0, "date": 1, "time": 2, "platforms": 3}
    session.save()
    response = client.post(reverse("composer:csv_confirm_import", args=[workspace.pk]))
    assert b"Bulk scheduling requires" in response.content
    assert PlatformPost.objects.get(social_account=account).status == "draft"
    for action in ("add_to_queue", "add_to_queue_priority", "publish_now"):
        result = client.post(
            reverse("composer:save_post", args=[workspace.pk]),
            {"caption": "Not authorized", "selected_accounts": str(account.pk), "action": action},
        )
        assert result.status_code == 403


def test_failed_queue_preserves_pending_media_and_no_partial_post(client, account, workspace):
    from apps.calendar.models import Queue

    Queue.objects.create(workspace=workspace, social_account=account, name="No slots")
    media = asset(workspace)
    key = f"pending_media_{workspace.pk}"
    session = client.session
    session[key] = [str(media.pk)]
    session.save()
    result = client.post(
        reverse("composer:save_post", args=[workspace.pk]),
        {"action": "add_to_queue", "selected_accounts": str(account.pk), "caption": "Full queue"},
    )
    assert result.status_code == 400
    assert client.session[key] == [str(media.pk)]
    assert not Post.objects.filter(caption="Full queue").exists()


def test_trim_promotes_result_and_invalidates_review(user, workspace, channel):
    from pathlib import Path

    from apps.media_library.services import create_version
    from apps.media_library.tasks import process_video_trim

    media = MediaAsset.objects.create(
        workspace=workspace,
        organization=workspace.organization,
        media_type="video",
        filename="clip.mp4",
        file=ContentFile(b"full video", name="clip.mp4"),
        duration=5,
    )
    PostMedia.objects.create(post=channel.post, media_asset=media, position=0)
    channel.status = "approved"
    channel.save()
    version = create_version(media, media.file, "Trim", user)

    def trim(source, destination, start, end):
        assert Path(source).read_bytes() == b"full video"
        Path(destination).write_bytes(b"trimmed")

    with (
        patch("apps.media_library.tasks.trim_video", side_effect=trim),
        patch(
            "apps.media_library.tasks.extract_video_metadata",
            return_value={"width": 120, "height": 60, "duration_seconds": 2},
        ),
        patch("apps.media_library.tasks.generate_video_thumbnail", return_value=None),
    ):
        process_video_trim.now(str(version.pk), 1, 3)
    media.refresh_from_db()
    channel.refresh_from_db()
    assert media.file.read() == b"trimmed"
    assert (media.duration, media.file_size, media.width, media.height) == (2, 7, 120, 60)
    assert channel.status == "pending_review"


def two_workers(operation):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections

    ready = Barrier(2)

    def run():
        try:
            ready.wait(timeout=10)
            return operation()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run) for _ in range(2)]
        return sorted(job.result(timeout=20) for job in jobs)


@pytest.mark.django_db(transaction=True)
def test_concurrent_claims_respect_calendar_move_and_retry(channel, client, workspace):
    now = timezone.now()
    channel.status = "scheduled"
    channel.scheduled_at = now - timedelta(minutes=2)
    channel.retry_count = 1
    channel.next_retry_at = now - timedelta(minutes=1)
    channel.save()
    engine = PublishEngine()
    selected = engine._get_due_platform_posts()
    response = client.post(
        reverse("calendar:reschedule", args=[workspace.pk]),
        {"platform_post_id": str(channel.pk), "new_datetime": (now + timedelta(days=1)).isoformat()},
    )
    assert response.status_code in (200, 204)

    def claim():
        return len(PublishEngine()._claim_due(channel.post, selected))

    assert two_workers(claim) == [0, 0]
    PlatformPost.objects.filter(pk=channel.pk).update(scheduled_at=now)
    assert two_workers(claim) == [0, 1]


@pytest.mark.django_db(transaction=True)
def test_quota_serializes_concurrent_registrations(settings, workspace, user):
    from apps.media_library.quotas import StorageQuotaExceededError
    from apps.media_library.services import create_asset

    settings.STORAGE_QUOTA_ENABLED = True
    settings.STORAGE_QUOTA_DEFAULT = photo().size
    org = workspace.organization

    def upload():
        try:
            create_asset(org, workspace, photo(), user)
        except StorageQuotaExceededError:
            return False
        return True

    assert two_workers(upload) == [False, True]
    assert MediaAsset.objects.filter(organization=org).count() == 1
