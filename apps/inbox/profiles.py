"""Cache Instagram messaging profiles on the account-scoped conversation."""

import re
from datetime import timedelta
from urllib.parse import urlsplit

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from providers.meta_messaging import INSTAGRAM_DM_PLATFORMS

from .conversations import dm_peer_id, dm_thread_queryset
from .models import InboxMessage

PROFILE_REFRESH = timedelta(days=1)
PROFILE_RETRY = timedelta(minutes=15)


def instagram_dm_rows(account, peer_id=None):
    rows = InboxMessage.objects.filter(
        workspace_id=account.workspace_id,
        social_account=account,
        message_type=InboxMessage.MessageType.DM,
        sender_handle__regex=r"^[0-9]+$",
    ).exclude(sender_handle__in=[account.account_platform_id, account.webhook_target_id])
    if peer_id is not None:
        rows = rows.filter(sender_handle=peer_id)
    return rows


def due_instagram_profiles(account, peer_id=None):
    if account.platform not in INSTAGRAM_DM_PLATFORMS:
        return InboxMessage.objects.none()
    return instagram_dm_rows(account, peer_id).filter(
        Q(extra__sender_profile_refresh_after__isnull=True)
        | Q(extra__sender_profile_refresh_after__lt=timezone.now().isoformat())
    )


def inherit_instagram_dm_profile(message):
    """Use a known customer identity immediately when an ID-only event arrives."""
    if message.message_type != InboxMessage.MessageType.DM or message.platform not in INSTAGRAM_DM_PLATFORMS:
        return
    peer = dm_peer_id(message)
    if not peer:
        return
    previous = (
        dm_thread_queryset(message)
        .exclude(pk=message.pk)
        .filter(Q(extra__sender_profile_refresh_after__isnull=False) | ~Q(sender_name=F("sender_handle")))
        .order_by(F("extra__sender_profile_refresh_after").desc(nulls_last=True), "-received_at", "-pk")
        .first()
    )
    if not previous:
        return
    cached = previous.extra or {}
    extra = dict(message.extra or {})
    if (
        previous.sender_name
        and previous.sender_name != peer
        and (message.sender_name == peer or cached.get("sender_profile_refresh_after"))
    ):
        message.sender_name = previous.sender_name
    if not message.sender_avatar_url:
        message.sender_avatar_url = previous.sender_avatar_url
    for key in ("sender_username", "sender_profile_refresh_after", "sender_profile_consent_required"):
        if cached.get(key) and not extra.get(key):
            extra[key] = cached[key]
    # A new customer message can grant profile consent after an older denial.
    if (
        cached.get("sender_profile_consent_required")
        and extra.get("direction") != "outbound"
        and (message.received_at >= previous.received_at)
    ):
        extra.pop("sender_profile_refresh_after", None)
    message.extra = extra
    message.save(update_fields=["sender_name", "sender_avatar_url", "extra"])


@transaction.atomic
def store_instagram_dm_profile(account, peer_id, profile, *, consent_required=False):
    """Apply a profile to all messages without overwriting concurrent chat data."""
    from apps.social_accounts.models import SocialAccount

    current = SocialAccount.objects.select_for_update().filter(pk=account.pk).first()
    if (
        not current
        or current.platform != account.platform
        or current.instagram_login_mode != account.instagram_login_mode
        or current.oauth_access_token != account.oauth_access_token
    ):
        return
    rows = list(instagram_dm_rows(current, peer_id).select_for_update())
    profile = profile or {}
    if profile.get("id") and str(profile["id"]) != peer_id:
        profile = {}
    username = profile.get("username") or ""
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
        username = ""
    name = profile.get("name") or username
    name = name[:255] if isinstance(name, str) else ""
    avatar = profile.get("profile_pic") or ""
    if not isinstance(avatar, str):
        avatar = ""
    try:
        parsed = urlsplit(avatar)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or len(avatar) > 2000:
            avatar = ""
    except TypeError, ValueError:
        avatar = ""
    refresh_after = timezone.now() + (PROFILE_REFRESH if profile or consent_required else PROFILE_RETRY)
    for message in rows:
        if name:
            message.sender_name = name
        if "profile_pic" in profile:
            message.sender_avatar_url = avatar
        if username:
            message.extra["sender_username"] = username
        message.extra["sender_profile_consent_required"] = consent_required
        message.extra["sender_profile_refresh_after"] = refresh_after.isoformat()
    if rows:
        InboxMessage.objects.bulk_update(rows, ["sender_name", "sender_avatar_url", "extra"], batch_size=200)
