from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

from providers import get_provider
from providers.instagram_login import InstagramLoginProvider
from providers.instagram_unified import InstagramUnifiedProvider

CREDS = {"unified_config_id": "config", "unified_app_id": "app", "unified_app_secret": "secret"}


def response(data):
    return SimpleNamespace(json=lambda: data)


def test_unified_login_uses_config_and_signed_state():
    provider = get_provider("instagram_login", CREDS)
    assert isinstance(provider, InstagramUnifiedProvider)
    callback = "https://example.com/callback/instagram_login/"
    url = urlparse(provider.get_auth_url(callback, "signed-state"))
    assert url.netloc == "www.facebook.com"
    params = parse_qs(url.query)
    assert params["client_id"] == ["app"]
    assert params["config_id"] == ["config"]
    assert params["redirect_uri"] == [callback]
    assert params["state"] == ["signed-state"]
    assert params["prompt"] == ["login"]
    assert "scope" not in params
    assert isinstance(
        get_provider("instagram_login", {**CREDS, "instagram_login_mode": "legacy"}), InstagramLoginProvider
    )


def test_unified_token_lists_only_assigned_accounts_and_resumes_pagination():
    provider = InstagramUnifiedProvider(CREDS)
    provider._request = MagicMock(
        side_effect=[
            response({"access_token": "integration-token"}),
            response({"client_business_id": "business"}),
            response(
                {
                    "data": [
                        {
                            "id": "ig-1",
                            "username": "one",
                            "name": "One Studio",
                            "profile_picture_url": "https://cdn.example/one.jpg",
                            "followers_count": 42,
                        }
                    ],
                    "paging": {"next": "ignored", "cursors": {"after": "next"}},
                }
            ),
            response({"data": [{"id": "ig-2", "username": "two"}]}),
        ]
    )
    tokens = provider.exchange_code("code", "https://example.com/callback/")
    accounts = provider.get_user_pages(tokens.access_token)
    assert tokens.refresh_token is None
    assert [a["id"] for a in accounts] == ["ig-1", "ig-2"]
    assert accounts[0]["name"] == "One Studio"
    assert accounts[0]["picture"] == "https://cdn.example/one.jpg"
    assert accounts[0]["followers_count"] == 42
    assert accounts[1]["name"] == "two" and accounts[1]["picture"] == ""
    assert all(a["instagram_business_id"] == "business" and a["access_token"] == "integration-token" for a in accounts)
    assert provider._request.call_args_list[0].args == ("GET", "https://graph.facebook.com/v27.0/oauth/access_token")
    assert provider._request.call_args_list[3].args[1].endswith("/me/assigned_instagram_accounts")
    assert (
        provider._request.call_args_list[2].kwargs["params"]["fields"]
        == "id,username,name,profile_picture_url,followers_count"
    )
    assert provider._request.call_args_list[3].kwargs["params"]["after"] == "next"


def test_unified_dm_send_and_poll_use_instagram_account_id():
    provider = InstagramUnifiedProvider({**CREDS, "ig_user_id": "ig-1"})
    provider._request = MagicMock(side_effect=[response({"data": []}), response({"message_id": "sent"})])
    assert provider._fetch_direct_messages("integration-token").poll_state == {}
    provider.reply_to_message("integration-token", "incoming", "Hello", {"sender_id": "customer"})
    assert provider._request.call_args_list[0].args[1] == "https://graph.facebook.com/v27.0/ig-1/conversations"
    assert provider._request.call_args_list[1].args[1] == "https://graph.facebook.com/v27.0/ig-1/messages"


def test_unified_subscription_recognizes_app_id_and_preserves_fields():
    provider = InstagramUnifiedProvider(CREDS)
    provider._request = MagicMock(
        side_effect=[
            response({"data": [{"app_id": "app", "subscribed_fields": ["story_insights"]}]}),
            response({"success": True}),
            response(
                {
                    "data": [
                        {"app_id": "app", "subscribed_fields": ["comments", "mentions", "messages", "story_insights"]}
                    ]
                }
            ),
        ]
    )
    assert provider.subscribe_webhooks("integration-token", "ig-1")
    assert set(provider._request.call_args_list[1].kwargs["params"]["subscribed_fields"].split(",")) == {
        "comments",
        "mentions",
        "messages",
        "story_insights",
    }
