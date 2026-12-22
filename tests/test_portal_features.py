"""Exercise the new client surfaces through a real magic-link session."""

from datetime import UTC, datetime
from unittest.mock import Mock, patch

import pytest
from background_task.models import Task
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from apps.analytics.models import AccountInsightsSnapshot
from apps.approvals.models import PostComment
from apps.client_portal.models import MagicLinkToken
from apps.composer.models import PlatformPost, Post
from apps.media_library.models import MediaAsset
from apps.media_library.tasks import process_media_asset
from apps.media_library.tests.test_asset_processing import _png_bytes
from apps.members.models import CustomRole, WorkspaceMembership
from apps.social_accounts import views as social
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount
from apps.workspaces.models import Workspace
from providers.types import AccountProfile, OAuthTokens

pytestmark = pytest.mark.django_db


def url(view, *args):
    return reverse("client_portal:" + view, args=args)


@pytest.fixture
def portal(client, user, organization):
    workspace = Workspace.objects.create(organization=organization, name="Studio", timezone="Asia/Kolkata")
    WorkspaceMembership.objects.create(workspace=workspace, user=user, workspace_role="client")
    token = MagicLinkToken.objects.create(user=user, workspace=workspace)
    assert client.post(url("magic_link_entry", token.token)).url == url("dashboard")
    return workspace


def channel(workspace, name="Test channel"):
    return SocialAccount.objects.create(
        workspace=workspace, platform="facebook", account_name=name, account_platform_id=name
    )


def make_post(account, user, status="pending_client", caption="Visible copy"):
    post = Post.objects.create(workspace=account.workspace, author=user, caption=caption)
    return PlatformPost.objects.create(post=post, social_account=account, status=status)


def test_calendar_respects_channel_time_visibility_and_workspace(client, portal, user):
    when = datetime(2026, 1, 31, 20, tzinfo=UTC)
    account = channel(portal)
    row = make_post(account, user, "scheduled")
    row.scheduled_at = when
    row.save()
    for state in ["draft", "pending_review"]:
        private = make_post(account, user, state, "Private copy")
        private.post.scheduled_at = when
        private.post.save()
    other = make_post(
        channel(user.workspace_memberships.exclude(workspace=portal).get().workspace), user, "published", "Other org"
    )
    other.published_at = when
    other.save()
    page = client.get(url("calendar"), {"month": "2026-02"})
    assert page.status_code == 200
    assert b"Visible copy" in page.content and b"Private copy" not in page.content and b"Other org" not in page.content
    assert url("discussion", row.post_id).encode() in page.content
    assert b"Visible copy" not in client.get(url("calendar"), {"month": "2026-01"}).content
    assert client.get(url("calendar"), {"month": "invalid"}).status_code == 400
    assert client.post(url("calendar")).status_code == 405


def test_analytics_uses_current_snapshots_and_platform_gates(client, portal, user):
    account = channel(portal)
    AnalyticsPlatformConfig.objects.update_or_create(platform="facebook", defaults={"is_enabled": True})
    snapshot = AccountInsightsSnapshot.objects.create(
        social_account=account, metric_key="views", date=timezone.now().date(), value=356
    )
    query = {"account": account.pk, "range": 7}
    response = client.get(url("analytics"), query)
    assert response.status_code == 200 and response.context["days"] == 7
    assert b">356<" in response.content
    snapshot.value = 482
    snapshot.save()
    assert b">482<" in client.get(url("analytics"), query, headers={"HX-Request": "true"}).content
    foreign = channel(user.workspace_memberships.exclude(workspace=portal).get().workspace)
    assert client.get(url("analytics"), {"account": foreign.pk}).status_code == 404
    AnalyticsPlatformConfig.objects.filter(platform="facebook").update(is_enabled=False)
    assert client.get(url("analytics"), query).status_code == 404


def test_discussion_external_threads_only_and_no_decision(client, portal, user):
    row = make_post(channel(portal), user)
    path = url("discussion", row.post_id)
    assert client.post(path, {"body": "Good start", "visibility": "internal"}).url == path
    parent = PostComment.objects.get(post=row.post)
    assert parent.visibility == "external"
    assert client.post(path, {"parent_id": parent.id, "body": "Please adjust logo"}).status_code == 302
    assert parent.replies.get().body == "Please adjust logo"
    internal = PostComment.objects.create(post=row.post, author=user, body="Staff notes", visibility="internal")
    PostComment.objects.create(
        post=row.post, author=user, parent_comment=parent, body="Staff reply", visibility="internal"
    )
    page = client.get(path)
    assert b"Please adjust logo" in page.content and b"Staff" not in page.content
    assert client.post(path, {"parent_id": internal.pk, "body": "test"}).status_code == 404
    assert client.post(path, {"body": "   "}).status_code == 400
    row.refresh_from_db()
    assert row.status == "pending_client"
    assert path.encode() in client.get(url("approval_queue")).content


def test_discussion_rejects_draft_and_foreign_posts(client, portal, user):
    other = user.workspace_memberships.exclude(workspace=portal).get().workspace
    for row in [make_post(channel(portal), user, "draft"), make_post(channel(other), user)]:
        path = url("discussion", row.post_id)
        assert client.get(path).status_code == 404
        assert client.post(path, {"body": "test"}).status_code == 404
    assert not PostComment.objects.exists()


def test_brand_upload_and_media_are_validated_and_scoped(client, portal, user, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    for kind in ("portal_brand", "portal_media"):
        image = SimpleUploadedFile(kind + ".png", _png_bytes(30, 20), content_type="image/png")
        response = client.post(
            url("assets"), {"files": image, "category": kind, "workspace_id": user.last_workspace_id}
        )
        assert response.status_code == 302
        asset = MediaAsset.objects.get(source=kind)
        assert asset.workspace == portal and asset.uploaded_by == user
        assert Task.objects.get_task(process_media_asset.name, args=[str(asset.pk)]).exists()
    invalid = SimpleUploadedFile("not-an-image.png", b"invalid", content_type="image/png")
    response = client.post(url("assets"), {"files": invalid}, follow=True)
    assert b"not-an-image.png" in response.content
    assert MediaAsset.objects.count() == 2
    asset.source = "upload"
    asset.save()
    page = client.get(url("assets"))
    assert [item.source for item in page.context["files"]] == ["portal_brand"]
    assert b"portal_brand.png" in page.content and b"portal_media.png" not in page.content


@pytest.mark.parametrize("view", ["assets", "connections", "analytics"])
def test_restricted_custom_client(client, portal, view):
    role = CustomRole.objects.create(
        organization=portal.organization, name="Review only", permissions={"approve_posts": True}
    )
    portal.memberships.update(custom_role=role)
    assert client.get(url(view)).status_code == 403
    assert url(view).encode() not in client.get(url("dashboard")).content


@pytest.fixture
def oauth(monkeypatch):
    provider = Mock(uses_pkce=True)
    provider.get_auth_url.return_value = "https://provider.example/authorize"
    provider.exchange_code.return_value = OAuthTokens(access_token="test-private")
    provider.get_profile.return_value = AccountProfile(platform_id="123", name="New channel")
    monkeypatch.setattr(social, "_get_provider_for_platform", lambda *a, **kw: provider)
    monkeypatch.setattr(
        social, "_get_visible_platform_choices", lambda: [("threads", "Threads"), ("facebook", "Facebook")]
    )
    monkeypatch.setattr(social, "_get_configured_platforms", lambda org: {"threads", "facebook"})
    return provider


def start(client, oauth, platform="threads"):
    response = client.post(url("connections"), {"platform": platform})
    assert response.url == oauth.get_auth_url.return_value
    return reverse("social_accounts:oauth_callback", args=[platform]), {
        "code": "sample",
        "state": oauth.get_auth_url.call_args.args[1],
    }


def test_connect_reconnect_and_disconnect(client, portal, user, oauth):
    assert b"Connect Threads" in client.get(url("connections")).content
    for _ in range(2):
        callback, params = start(client, oauth)
        assert client.get(reverse("social_accounts:list", args=[portal.pk])).status_code == 403
        assert client.get(callback, params).url == url("connections")
        assert (
            oauth.exchange_code.call_args.kwargs["code_verifier"]
            == oauth.get_auth_url.call_args.kwargs["code_verifier"]
        )
        account = SocialAccount.objects.get(workspace=portal)
        assert account.portal_connected_by == user
        assert client.get(callback, params).status_code == 403
    assert b"test-private" not in client.get(url("connections")).content
    path = url("disconnect", account.pk)
    assert client.get(path).status_code == 405
    client.post(path)
    assert SocialAccount.objects.filter(pk=account.pk).exists()
    with patch.object(social, "unsubscribe_account_webhooks"), patch("providers.get_provider"):
        assert client.post(path, {"confirm": "yes"}).status_code == 302
    assert not SocialAccount.objects.filter(pk=account.pk).exists()


def test_connect_rechecks_client_after_authorization(client, portal, oauth):
    callback, params = start(client, oauth)
    portal.memberships.update(workspace_role="viewer")
    assert client.get(callback, params).url == url("magic_link_expired")
    oauth.exchange_code.assert_not_called()


def test_page_selection_and_workspace_guard(client, portal, user, oauth):
    oauth.get_user_pages.return_value = [
        {"id": k, "name": k, "access_token": "secret-token"} for k in ("first", "second")
    ]
    with patch.object(social, "promote_meta_user_token", return_value=(oauth.exchange_code.return_value, True)):
        callback, params = start(client, oauth, "facebook")
        assert client.get(callback, params).url == url("select_account")
    page = client.get(url("select_account"))
    assert b"second" in page.content and b"secret-token" not in page.content
    assert client.post(url("select_account"), {"selected_pages": ["second"]}).url == url("connections")
    account = SocialAccount.objects.get(workspace=portal)
    assert account.account_name == "second" and account.portal_connected_by == user
    assert client.post(url("connections"), {"platform": "unconfigured"}).status_code == 403


def test_clients_cannot_remove_staff_foreign_or_used_accounts(client, portal, user):
    staff = channel(portal)
    other = channel(user.workspace_memberships.exclude(workspace=portal).get().workspace)
    own = channel(portal, "My channel")
    SocialAccount.objects.filter(pk__in=[own.pk, other.pk]).update(portal_connected_by=user)
    row = make_post(own, user)
    for account in [staff, other]:
        assert client.post(url("disconnect", account.pk), {"confirm": "yes"}).status_code == 404
    assert client.post(url("disconnect", own.pk), {"confirm": "yes"}).status_code == 302
    assert PlatformPost.objects.filter(pk=row.pk).exists()
    assert SocialAccount.objects.count() == 3


def test_portal_picker_refuses_stale_workspace_and_staff_grants(client, portal, user):
    session = client.session
    for origin, workspace_id in [(True, str(user.last_workspace_id)), (False, str(portal.pk))]:
        session["oauth_page_select"] = {"portal": origin, "workspace_id": workspace_id, "user_id": str(user.pk)}
        session.save()
        assert client.post(url("select_account"), {"selected_pages": ["first"]}).status_code == 403
    assert not SocialAccount.objects.exists()


def test_portal_standard_login_cannot_use_magic_link_features(client, user):
    client.force_login(user)
    for name in ("connections", "calendar", "analytics", "assets"):
        assert client.get(url(name)).url == url("magic_link_expired")


def test_brand_pdf_upload_respects_quota(client, portal, settings, tmp_path):
    from apps.media_library.quotas import StorageQuotaExceededError

    settings.MEDIA_ROOT = tmp_path
    payload = b"%PDF-1.4\n%%EOF"
    with patch(
        "apps.media_library.services._reserve_quota",
        side_effect=StorageQuotaExceededError(used=10, limit=10, attempted=len(payload)),
    ):
        response = client.post(
            url("assets"),
            {
                "files": SimpleUploadedFile("guide.pdf", payload, content_type="application/pdf"),
                "category": "portal_brand",
            },
            follow=True,
        )
    assert b"storage is full" in response.content
    assert not MediaAsset.objects.exists()
    client.post(
        url("assets"),
        {"files": SimpleUploadedFile("guide.pdf", payload, content_type="application/pdf"), "category": "portal_brand"},
    )
    assert MediaAsset.objects.get().media_type == "document"


def test_client_session_connection_and_staff_ownership(client, portal, monkeypatch):
    provider = Mock(pds_url="https://provider.example")
    provider.create_session.return_value = OAuthTokens(access_token="temporary")
    provider.get_profile.return_value = AccountProfile(platform_id="team", name="Existing")
    monkeypatch.setattr(social, "_get_provider_for_platform", lambda *a, **kw: provider)
    monkeypatch.setattr(social, "_get_visible_platform_choices", lambda: [("bluesky", "Bluesky")])
    monkeypatch.setattr(social, "_get_configured_platforms", lambda org: {"bluesky"})
    existing = SocialAccount.objects.create(
        workspace=portal, platform="bluesky", account_platform_id="team", account_name="Team"
    )
    response = client.post(
        url("connections"), {"platform": "bluesky", "handle": "tester", "app_password": "test-key"}, follow=True
    )
    assert b"Existing" in response.content and b"test-key" not in response.content
    existing.refresh_from_db()
    assert existing.portal_connected_by_id is None
    assert existing.oauth_access_token == "temporary"
    assert client.post(url("disconnect", existing.id), {"confirm": "yes"}).status_code == 404
