"""Reviewed content, shared by the composer, API, media library and publisher."""

import hashlib
import json

from django.db import transaction
from django.utils import timezone

from .models import Post, resolve_media_assets


def review_stamp(channels, stage):
    """Bind a rendered approval button to the exact channels shown at that stage."""
    versions = sorted(
        (str(pp.pk), getattr(pp, "displayed_revision", None) or revision(pp)) for pp in channels if pp.status == stage
    )
    return hashlib.sha256(json.dumps(versions).encode()).hexdigest()


def revision(channel, *, assets=None):
    """Identify the exact publishable content, independent of scheduling time."""
    extra = channel.platform_extra or {}
    ids = [extra.get(key) for key in ("thumbnail_asset_id", "cover_image_asset_id") if extra.get(key)]
    if assets is None:
        assets = channel.effective_media_assets()
    if ids:
        assets = [*assets, *resolve_media_assets(ids, channel.post.workspace)]
    values = (
        channel.social_account_id,
        channel.effective_title,
        channel.effective_caption,
        channel.effective_first_comment,
        channel.post.tags or [],
        extra,
        [(a.pk, a.current_version_id, a.file.name) for a in assets],
    )
    return hashlib.sha256(json.dumps(values, default=str, sort_keys=True).encode()).hexdigest()


def content_snapshot(post):
    """Compare existing channels only. Adding a new draft does not change its siblings."""
    base = (
        post.title,
        post.caption,
        post.first_comment,
        tuple(post.tags or []),
        tuple(post.media_attachments.values_list("media_asset_id", flat=True)),
    )
    channels = {
        pp.pk: (
            pp.platform_specific_title,
            pp.platform_specific_caption,
            pp.platform_specific_first_comment,
            tuple(pp.media_override_ids),
            pp.platform_extra or {},
        )
        for pp in post.platform_posts.all()
    }
    return base, channels


def invalidate_if_changed(post, before):
    if before is None:
        return []
    base, channels = content_snapshot(post)
    old_base, old_channels = before
    if base != old_base or any(channels[k] != old_channels[k] for k in channels.keys() & old_channels.keys()):
        return invalidate_review(post)
    return []


@transaction.atomic
def invalidate_review(post):
    """Editing reviewed material withdraws it from publishing, including the retry queue."""
    from apps.calendar.models import QueueEntry

    post = Post.objects.select_for_update().get(pk=post.pk)
    required = post.workspace.approval_workflow_mode in {"required_internal", "required_internal_and_client"}
    changed = []
    rows = (
        post.platform_posts.select_for_update()
        .filter(status__in=["approved", "pending_client", "on_hold", "scheduled", "failed"])
        .order_by("pk")
    )
    for pp in rows:
        if pp.status in {"scheduled", "failed"} and not (required or pp.reviewed_revision):
            continue
        pp.status = "pending_review"
        pp.reviewed_revision = ""
        pp.retry_count = 0
        pp.next_retry_at = None
        pp.updated_at = timezone.now()
        pp.save(update_fields=["status", "reviewed_revision", "retry_count", "next_retry_at", "updated_at"])
        changed.append(pp)
    if changed:
        from apps.approvals.models import ApprovalReminder

        ApprovalReminder.objects.update_or_create(
            post=post,
            stage="pending_review",
            defaults={"reminder_count": 0, "last_reminder_at": None, "escalated": False},
        )
        QueueEntry.objects.filter(
            post=post, queue__social_account_id__in=[p.social_account_id for p in changed]
        ).delete()
    return changed
