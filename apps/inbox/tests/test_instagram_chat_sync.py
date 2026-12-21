"""Instagram history, outgoing messages and manual workspace sync."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.inbox.conversations import build_dm_conversation_thread, collapse_dm_conversations
from apps.inbox.models import InboxMessage, InboxReply, InboxSLAConfig
from apps.inbox.profiles import due_instagram_profiles
from apps.inbox.reply_policy import reply_eligibility
from apps.inbox.tasks import InboxSyncEngine, refresh_instagram_dm_profiles
from apps.inbox.webhooks import _handle_facebook_messaging
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from providers.exceptions import APIError
from providers.facebook import FacebookProvider
from providers.instagram_login import InstagramLoginProvider
from providers.types import InboxMessage as ProviderMessage

pytestmark = pytest.mark.django_db


@pytest.fixture
def instagram(inbox_account):
    inbox_account.platform = "instagram_login"
    inbox_account.connection_status = SocialAccount.ConnectionStatus.CONNECTED
    inbox_account.save()
    return inbox_account


def test_instagram_profile_backfill_and_new_webhook_reuse_identity(instagram):
    peer = "123456789"
    prior = InboxMessage.objects.create(
        workspace=instagram.workspace,
        social_account=instagram,
        platform_message_id="prior",
        sender_name="customer.name",
        sender_handle=peer,
        message_type="dm",
        received_at=timezone.now(),
        body="Earlier message",
        extra={"sender_username": "customer.name"},
    )
    with patch.object(InboxSyncEngine, "_notify_new_message"):
        _handle_facebook_messaging(instagram, {"sender": {"id": peer}, "message": {"mid": "new", "text": "Hi"}})
    newest = InboxMessage.objects.get(social_account=instagram, platform_message_id="new")
    assert newest.sender_name == "customer.name"
    assert newest.display_handle == "customer.name"
    avatar = "https://cdn.example/avatar?signature=" + "a" * 600
    provider = MagicMock()
    provider.get_dm_user_profile.return_value = {
        "id": peer,
        "username": "customer.name",
        "name": "Customer Name",
        "profile_pic": avatar,
    }
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        refresh_instagram_dm_profiles.now(str(instagram.pk), peer)
        refresh_instagram_dm_profiles.now(str(instagram.pk), peer)
    provider.get_dm_user_profile.assert_called_once_with(instagram.oauth_access_token, peer)
    for message in (prior, newest):
        message.refresh_from_db()
        assert message.sender_name == "Customer Name"
        assert message.display_handle == "customer.name"
        assert message.sender_avatar_url == avatar and message.sender_handle == peer
    InboxSyncEngine()._upsert_message(
        instagram,
        ProviderMessage(
            platform_message_id="new",
            sender_id=peer,
            sender_name="customer.name",
            text="Hi",
            timestamp=newest.received_at,
            message_type="dm",
            extra={"sender_username": "customer.name"},
        ),
        notify=False,
    )
    newest.refresh_from_db()
    assert newest.sender_name == "Customer Name" and newest.sender_avatar_url == avatar
    with patch.object(InboxSyncEngine, "_notify_new_message"):
        _handle_facebook_messaging(instagram, {"sender": {"id": peer}, "message": {"mid": "next", "text": "Again"}})
    following = InboxMessage.objects.get(social_account=instagram, platform_message_id="next")
    assert following.sender_name == "Customer Name" and following.sender_avatar_url == avatar
    assert following.sender_profile_url == "https://www.instagram.com/customer.name/"


def test_new_inbound_message_retries_profile_after_consent_denial(instagram):
    peer = "123456789"
    InboxMessage.objects.create(
        workspace=instagram.workspace,
        social_account=instagram,
        platform_message_id="old",
        sender_name="customer.name",
        sender_handle=peer,
        message_type="dm",
        received_at=timezone.now(),
    )
    provider = MagicMock()
    provider.get_dm_user_profile.side_effect = APIError(
        "Consent required", status_code=403, raw_response={"error": {"code": 230}}
    )
    with patch("apps.inbox.tasks.get_provider", return_value=provider):
        refresh_instagram_dm_profiles.now(str(instagram.pk), peer)
    assert not due_instagram_profiles(instagram, peer).exists()
    with patch.object(InboxSyncEngine, "_notify_new_message"):
        _handle_facebook_messaging(instagram, {"sender": {"id": peer}, "message": {"mid": "new-consent", "text": "Hi"}})
    assert due_instagram_profiles(instagram, peer).exists()


def test_incomplete_history_response_preserves_webhook_content(instagram):
    now = timezone.now()
    engine = InboxSyncEngine()
    message = ProviderMessage(
        platform_message_id="shared-content",
        sender_id="customer",
        sender_name="Customer",
        text="A message",
        timestamp=now,
        message_type="dm",
        extra={"attachments": [{"type": "ig_reel", "url": "https://www.instagram.com/reel/example/"}]},
    )
    engine._upsert_message(instagram, message, notify=False)
    message = replace(message, text="", extra={"attachments": [], "is_unsupported": True})
    engine._upsert_message(instagram, message, notify=False)
    stored = InboxMessage.objects.get(social_account=instagram, platform_message_id="shared-content")
    assert stored.body == "A message"
    assert stored.attachments[0]["type"] == "ig_reel"
    message.extra["is_deleted"] = True
    engine._upsert_message(instagram, message, notify=False)
    stored.refresh_from_db()
    assert stored.body == "" and not stored.attachments


def test_unified_channel_reuses_previous_message_id_on_webhook_and_poll(instagram):
    instagram.instagram_login_mode = "unified"
    instagram.save(update_fields=["instagram_login_mode"])
    now = timezone.now()
    message = InboxMessage.objects.create(
        social_account=instagram,
        workspace=instagram.workspace,
        platform_message_id="unified-id",
        message_type="dm",
        sender_handle="customer",
        sender_name="Customer",
        body="Hello",
        received_at=now,
        extra={"previous_platform_message_id": "facebook-id"},
    )
    with patch.object(InboxSyncEngine, "_notify_new_message") as notify:
        _handle_facebook_messaging(
            instagram, {"sender": {"id": "customer"}, "message": {"mid": "facebook-id", "text": "Hello"}}
        )
        InboxSyncEngine()._upsert_message(
            instagram,
            ProviderMessage(
                platform_message_id="facebook-id",
                sender_id="customer",
                sender_name="Customer",
                text="Hello",
                timestamp=now,
                message_type="dm",
                extra={},
            ),
        )
        notify.assert_not_called()
    assert InboxMessage.objects.filter(social_account=instagram).count() == 1
    message.refresh_from_db()
    assert message.platform_message_id == "unified-id"


@pytest.mark.parametrize("platform", ["instagram_login", "facebook"])
def test_echo_and_poll_merge_sent_message_without_customer_notification(instagram, user, platform):
    instagram.platform = platform
    instagram.save(update_fields=["platform"])
    now = timezone.now()
    engine = InboxSyncEngine()
    customer = ProviderMessage(
        platform_message_id="incoming",
        sender_id="customer",
        sender_name="Ada",
        text="Hi",
        timestamp=now - timedelta(hours=30),
        message_type="dm",
        extra={"sender_id": "customer", "platform_timestamp": (now - timedelta(hours=30)).isoformat()},
    )
    outgoing = ProviderMessage(
        platform_message_id="outgoing",
        sender_id="customer",
        sender_name="Ada",
        text="Welcome",
        timestamp=now,
        message_type="dm",
        extra={
            "sender_id": "customer",
            "recipient_id": "customer",
            "direction": "outbound",
            "platform_timestamp": now.isoformat(),
        },
    )
    engine._upsert_message(instagram, customer, notify=False)
    inbound = InboxMessage.objects.get(platform_message_id="incoming")
    InboxReply.objects.create(
        inbox_message=inbound,
        author=user,
        body="Welcome",
        status=InboxReply.Status.SENT,
        platform_reply_id="outgoing",
        sent_at=now,
    )
    with patch.object(InboxSyncEngine, "_notify_new_message") as notify:
        _handle_facebook_messaging(
            instagram,
            {
                "sender": {"id": instagram.account_platform_id},
                "recipient": {"id": "customer"},
                "timestamp": int(now.timestamp() * 1000),
                "message": {"mid": "outgoing", "text": "Welcome", "is_echo": True},
            },
        )
        engine._upsert_message(instagram, outgoing)
        notify.assert_not_called()
    rows = InboxMessage.objects.filter(social_account=instagram)
    assert rows.count() == 2
    row = collapse_dm_conversations(rows).get()
    assert row.platform_message_id == "outgoing"
    assert row.status != InboxMessage.Status.UNREAD
    from apps.api.schemas import InboxMessageResponse

    assert InboxMessageResponse.from_message(row).direction == "outbound"
    thread, _, _ = build_dm_conversation_thread(row)
    assert [kind for kind, _, _ in thread] == ["inbound", "outbound"]
    assert thread[-1][1].local_reply.author == user
    # Our sent reply cannot open a fresh 24-hour customer-response window.
    assert reply_eligibility(row)["can_send"] is False


@pytest.mark.parametrize("platform", ["instagram_login", "facebook"])
def test_meta_continuation_persists_between_worker_runs(instagram, platform):
    instagram.platform = platform
    instagram.save(update_fields=["platform"])
    now = timezone.now()
    stamp = now.isoformat()
    calls = []

    def request(method, url, **kwargs):
        after = kwargs["params"].get("after")
        calls.append((url, after))
        if url.endswith("/conversations"):
            data = {"data": [{"id": "first", "updated_time": stamp}, {"id": "second", "updated_time": stamp}]}
        elif url.endswith("/first/messages"):
            data = {
                "data": [
                    {
                        "id": "sent",
                        "from": {"id": instagram.account_platform_id},
                        "to": {"data": [{"id": "peer"}]},
                        "created_time": stamp,
                        "message": "Sent",
                    }
                ]
            }
            clock[0] = 21
        else:
            data = {"data": [{"id": "received", "from": {"id": "peer2"}, "created_time": stamp, "message": "Received"}]}
        return SimpleNamespace(json=lambda: data)

    def factory(platform, credentials):
        if platform == "facebook":
            instance = FacebookProvider(credentials)
            instance._fetch_post_comments = MagicMock(return_value=[])
        else:
            instance = InstagramLoginProvider(credentials)
            instance._fetch_media_comments = MagicMock(return_value=[])
        instance._request = MagicMock(side_effect=request)
        return instance

    clock = [0]
    with (
        patch("apps.inbox.tasks.get_provider", side_effect=factory),
        patch("providers.meta_messaging.time.monotonic", side_effect=lambda: clock[0]),
        patch.object(InboxSyncEngine, "_notify_new_message"),
    ):
        InboxSyncEngine()._sync_account(instagram)
        instagram.refresh_from_db()
        assert instagram.meta_dm_poll_state["conversations"] == ["second"]
        assert instagram.meta_dm_last_synced_at
        clock[0] = 0
        InboxSyncEngine()._sync_account(instagram)
    instagram.refresh_from_db()
    assert instagram.meta_dm_poll_state["conversations"] == []
    assert set(InboxMessage.objects.filter(social_account=instagram).values_list("platform_message_id", flat=True)) == {
        "sent",
        "received",
    }


def test_manual_sync_is_workspace_scoped_and_shows_progress(client, instagram, inbox_workspace, user):
    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="owner")
    client.force_login(user)
    url = reverse("inbox:sync_chat", kwargs={"workspace_id": inbox_workspace.pk})
    assert client.get(url).status_code == 405
    with patch("apps.inbox.tasks.request_inbox_sync", return_value=True) as queue:
        response = client.post(url, HTTP_HX_REQUEST="true")
    queue.assert_called_once_with(inbox_workspace.pk, account_ids=[instagram.pk], force=True)
    assert "Syncing chats" in response.content.decode()
    assert 'data-sync-state="syncing"' in response.content.decode()
    assert "manual=1" in response.content.decode()


def test_sync_chat_queues_both_meta_channels_in_the_current_workspace(client, instagram, inbox_workspace, user):
    from apps.workspaces.models import Workspace

    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="owner")
    facebook = SocialAccount.objects.create(
        workspace=inbox_workspace,
        platform="facebook",
        account_platform_id="1234567890",
        account_name="Client Page",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    other_workspace = Workspace.objects.create(name="Other workspace", organization=inbox_workspace.organization)
    SocialAccount.objects.create(
        workspace=other_workspace,
        platform="facebook",
        account_platform_id="9876543210",
        account_name="Other Page",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    client.force_login(user)
    with patch("apps.inbox.tasks.request_inbox_sync", return_value=True) as queue:
        response = client.post(reverse("inbox:sync_chat", kwargs={"workspace_id": inbox_workspace.pk}))
    assert response.status_code == 200
    assert queue.call_args.args == (inbox_workspace.pk,)
    assert set(queue.call_args.kwargs["account_ids"]) == {instagram.pk, facebook.pk}
    assert queue.call_args.kwargs["force"] is True
    with patch("apps.inbox.tasks.request_inbox_sync", return_value=False):
        html = client.get(reverse("inbox:feed", kwargs={"workspace_id": inbox_workspace.pk})).content.decode()
    assert "https://www.facebook.com/1234567890" in html
    assert "https://www.facebook.com/9876543210" not in html
    assert "Facebook Messenger" in html


def test_open_thread_refreshes_outgoing_bubbles_without_composer(client, instagram, inbox_workspace, user):
    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="owner")
    client.force_login(user)
    message = InboxMessage.objects.create(
        workspace=inbox_workspace,
        social_account=instagram,
        platform_message_id="sent",
        message_type="dm",
        sender_handle="customer",
        sender_name="Ada",
        body="Sent from Instagram",
        extra={"direction": "outbound", "recipient_id": "customer"},
        received_at=timezone.now(),
    )
    url = reverse("inbox:message_thread", kwargs={"workspace_id": inbox_workspace.pk, "message_id": message.pk})
    response = client.get(url, HTTP_HX_REQUEST="true")
    html = response.content.decode()
    assert "Sent from Instagram" in html and "justify-end" in html
    assert "reply-composer" not in html
    version = html.split("version=", 1)[1].split('"', 1)[0]
    assert client.get(url + "?version=" + version, HTTP_HX_REQUEST="true").status_code == 204


def test_manual_sync_watches_history_until_the_worker_finishes(client, instagram, inbox_workspace, user):
    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="owner")
    client.force_login(user)
    url = reverse("inbox:sync_status", kwargs={"workspace_id": inbox_workspace.pk})
    now = timezone.now()
    since = int((now - timedelta(seconds=2)).timestamp())
    instagram.meta_dm_last_synced_at = now
    instagram.meta_dm_poll_state = {"conversations": ["remaining"]}
    instagram.save()
    result = client.get(f"{url}?since={since}&manual=1", HTTP_HX_REQUEST="true")
    assert "Importing history" in result.content.decode()
    assert 'data-sync-state="syncing"' in result.content.decode()
    assert "progress=1" in result.content.decode()
    instagram.meta_dm_poll_state = {}
    instagram.save()
    result = client.get(f"{url}?since={since}&manual=1&progress=1", HTTP_HX_REQUEST="true")
    assert "Chats synced." in result.content.decode()
    assert 'data-sync-state="success"' in result.content.decode()
    assert 'datetime="' in result.content.decode()
    assert "Last sync" in result.content.decode()
    assert "progress=1" not in result.content.decode()
    assert result["HX-Trigger"] == "inboxSynced"


def test_sla_checks_inbound_messages_with_legacy_json_and_skips_sent_messages(instagram):
    InboxSLAConfig.objects.create(workspace=instagram.workspace, is_active=True, target_response_minutes=5)
    engine = InboxSyncEngine()
    past = timezone.now() - timedelta(hours=1)
    inbound = InboxMessage.objects.create(
        workspace=instagram.workspace,
        social_account=instagram,
        platform_message_id="sla-inbound",
        message_type="dm",
        sender_handle="peer",
        sender_name="Peer",
        body="Question",
        received_at=past,
        extra={"sender_id": "peer"},
    )
    sent = InboxMessage.objects.create(
        workspace=instagram.workspace,
        social_account=instagram,
        platform_message_id="sla-sent",
        message_type="dm",
        sender_handle="peer",
        sender_name="Peer",
        body="Answer",
        received_at=past,
        extra={"direction": "outbound"},
    )
    with patch.object(engine, "_notify_sla_overdue") as notify:
        engine.check_sla()
    notify.assert_called_once()
    assert notify.call_args.args[0].pk == inbound.pk
    sent.refresh_from_db()
    assert "sla_notified" not in sent.extra


def test_chat_sync_help_links_to_each_connected_page_in_the_workspace(client, instagram, inbox_workspace, user):
    from apps.workspaces.models import Workspace

    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="owner")
    instagram.platform = "instagram"
    instagram.webhook_target_id = "1234567890"
    instagram.account_handle = "clientstudio"
    instagram.save()
    other_workspace = Workspace.objects.create(name="Other studio", organization=inbox_workspace.organization)
    SocialAccount.objects.create(
        workspace=other_workspace,
        platform="instagram",
        account_platform_id="other-ig",
        account_handle="otherstudio",
        account_name="Other Studio",
        webhook_target_id="9876543210",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    client.force_login(user)
    with patch("apps.inbox.tasks.request_inbox_sync", return_value=False):
        response = client.get(reverse("inbox:feed", kwargs={"workspace_id": inbox_workspace.pk}))
    html = response.content.decode()
    assert response.status_code == 200
    assert 'aria-label="Chat sync help"' in html
    assert 'id="sync-chat-help"' in html
    assert "https://www.facebook.com/1234567890" in html
    assert "https://www.facebook.com/9876543210" not in html
    assert "Open connected Facebook Page ↗" in html
    assert "Open Page for @clientstudio" not in html
    assert "https://www.facebook.com/settings/?tab=linked_instagram" in html
    assert "Allow access to Instagram messages in Inbox" in html
    assert "https://www.instagram.com/accounts/messages_and_story_replies/" in html
    assert "Connected tools" in html


def test_chat_sync_help_directs_editors_to_workspace_admin(client, instagram, inbox_workspace, user):
    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="editor")
    client.force_login(user)
    with patch("apps.inbox.tasks.request_inbox_sync", return_value=False):
        response = client.get(reverse("inbox:feed", kwargs={"workspace_id": inbox_workspace.pk}))
    assert response.status_code == 200
    html = response.content.decode()
    assert "Ask your workspace admin to reconnect the affected account" in html
    assert ">Manage connected channels</a>" not in html
    assert "Connected Instagram settings" in html


def test_feed_keeps_history_spinner_and_last_success_after_reload(client, instagram, inbox_workspace, user):
    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="owner")
    client.force_login(user)
    now = timezone.now()
    instagram.meta_dm_last_synced_at = now
    instagram.inbox_last_polled_at = now
    instagram.meta_dm_poll_state = {"conversations": ["remaining"]}
    instagram.save()
    with patch("apps.inbox.tasks.request_inbox_sync", return_value=False):
        response = client.get(reverse("inbox:feed", kwargs={"workspace_id": inbox_workspace.pk}))
    assert response.status_code == 200
    html = response.content.decode()
    assert 'data-sync-state="syncing"' in html
    assert "Importing history" in html
    assert "Last sync" in html
    assert "?monitor=1" in html


def test_monitor_updates_last_sync_and_shows_failed_poll_without_false_success(
    client, instagram, inbox_workspace, user
):
    WorkspaceMembership.objects.create(user=user, workspace=inbox_workspace, workspace_role="owner")
    client.force_login(user)
    url = reverse("inbox:sync_status", kwargs={"workspace_id": inbox_workspace.pk})
    now = timezone.now()
    instagram.meta_dm_last_synced_at = now - timedelta(minutes=5)
    instagram.inbox_last_polled_at = now
    instagram.meta_dm_poll_state = {"conversations": ["remaining"]}
    instagram.save()
    html = client.get(url + "?monitor=1", HTTP_HX_REQUEST="true").content.decode()
    assert 'data-sync-state="error"' in html
    assert "Last sync" in html
    instagram.meta_dm_last_synced_at = now
    instagram.meta_dm_poll_state = {}
    instagram.save()
    html = client.get(url + "?monitor=1", HTTP_HX_REQUEST="true").content.decode()
    assert 'data-sync-state="success"' in html
    assert "Chats synced." in html
