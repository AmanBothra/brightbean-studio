"""Instagram API with Unified Login (Meta business-integration tokens)."""

from urllib.parse import urlencode

from .exceptions import APIError, OAuthError
from .instagram import BASE_URL, OAUTH_URL, TOKEN_URL, InstagramProvider
from .meta_messaging import merge_page_message_subscription
from .types import OAuthTokens


class InstagramUnifiedProvider(InstagramProvider):
    """Instagram accounts authorized directly, without a Facebook Page."""

    def __init__(self, credentials: dict | None = None):
        credentials = dict(credentials or {})
        credentials["client_id"] = credentials.get("unified_app_id") or ""
        credentials["client_secret"] = credentials.get("unified_app_secret") or ""
        # The Conversations and Send edges are on the Instagram account itself.
        credentials["page_id"] = credentials.get("ig_user_id")
        super().__init__(credentials)

    @property
    def platform_name(self) -> str:
        return "Instagram (Direct)"

    @property
    def required_scopes(self) -> list[str]:
        return [
            "instagram_basic",
            "instagram_content_publish",
            "instagram_manage_comments",
            "instagram_manage_messages",
            "instagram_manage_insights",
        ]

    def get_auth_url(self, redirect_uri: str, state: str, code_verifier: str | None = None) -> str:
        params = {
            "client_id": self.credentials["client_id"],
            "config_id": self.credentials["unified_config_id"],
            "redirect_uri": redirect_uri,
            "state": state,
            "response_type": "code",
            "override_default_response_type": "true",
            "display": "popup",
            "prompt": "login",
        }
        return f"{OAUTH_URL}?{urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str | None = None) -> OAuthTokens:
        data = self._request(
            "GET",
            TOKEN_URL,
            params={
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": self.credentials["client_id"],
                "client_secret": self.credentials["client_secret"],
            },
        ).json()
        if not data.get("access_token"):
            raise OAuthError("Instagram Unified Login token exchange failed", platform=self.platform_name)
        return OAuthTokens(
            access_token=data["access_token"],
            expires_in=data.get("expires_in") or None,
            token_type=data.get("token_type", "Bearer"),
        )

    def refresh_token(self, refresh_token: str) -> OAuthTokens:
        # Unified Login grants are system-user tokens, not ordinary short-lived
        # Facebook user tokens. A revoked grant requires a new authorization.
        raise OAuthError("Reconnect Instagram to renew the Unified Login grant.", platform=self.platform_name)

    def get_user_pages(self, access_token: str) -> list[dict]:
        """List only the Instagram assets granted to this integration."""
        business = self._request(
            "GET", f"{BASE_URL}/me", access_token=access_token, params={"fields": "client_business_id"}
        ).json()
        business_id = str(business.get("client_business_id") or "")
        if not business_id:
            raise OAuthError("Meta did not return the connected business ID.", platform=self.platform_name)

        accounts: dict[str, dict] = {}
        after = None
        seen = set()
        while True:
            params = {"fields": "id,username,name,profile_picture_url,followers_count", "limit": 100}
            if after:
                params["after"] = after
            data = self._request(
                "GET", f"{BASE_URL}/me/assigned_instagram_accounts", access_token=access_token, params=params
            ).json()
            for account in data.get("data", []):
                if account.get("id"):
                    account_id = str(account["id"])
                    username = account.get("username") or ""
                    accounts[account_id] = {
                        "id": account_id,
                        "name": account.get("name") or username or account_id,
                        "handle": username,
                        "picture": account.get("profile_picture_url") or "",
                        "followers_count": account.get("followers_count") or 0,
                        "access_token": access_token,
                        "instagram_business_id": business_id,
                    }
            paging = data.get("paging") or {}
            after = (paging.get("cursors") or {}).get("after")
            if not paging.get("next") or not after or after in seen:
                return list(accounts.values())
            seen.add(after)

    def _get_ig_user_id(self, access_token: str) -> str:
        if not self.credentials.get("ig_user_id"):
            raise APIError("Select the Instagram account first.", platform=self.platform_name)
        return str(self.credentials["ig_user_id"])

    def subscribe_webhooks(self, access_token: str, account_id: str) -> bool:
        return merge_page_message_subscription(
            self._request,
            base_url=BASE_URL,
            page_id=account_id,
            access_token=access_token,
            app_id=self.credentials["client_id"],
            required_fields=("comments", "mentions", "messages"),
        )

    def unsubscribe_webhooks(self, access_token: str, account_id: str) -> bool:
        data = self._request("DELETE", f"{BASE_URL}/{account_id}/subscribed_apps", access_token=access_token).json()
        return bool(data.get("success"))
