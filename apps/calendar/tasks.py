"""Materialize recurring schedules as ordinary, independently editable posts."""

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from background_task import background
from dateutil.relativedelta import relativedelta
from django.db import transaction
from django.utils import timezone

from apps.composer.models import PlatformPost, Post, PostMedia
from apps.composer.services import platform_post_media_types, post_media_types, publish_blocker, sync_post_scheduled_at
from apps.social_accounts.youtube_compliance import authored_youtube_settings

from .models import QueueEntry, RecurrenceOccurrence, RecurrenceRule

logger = logging.getLogger(__name__)
LOOKAHEAD_DAYS = 90

_RECURRING_COMMITTED_STATUSES = frozenset({"scheduled", "publishing", "published", "failed"})


def _compute_recurrence_dates(base_date, frequency, interval, end_date, *, start_date=None):
    """Jump to the current window, always counting months from the original date."""
    if interval < 1 or frequency not in RecurrenceRule.Frequency.values:
        raise ValueError("Invalid recurrence frequency or interval.")
    start = max(start_date or base_date, base_date)
    if start > end_date:
        return []
    if frequency == "monthly":
        elapsed = (start.year - base_date.year) * 12 + start.month - base_date.month
        last = (end_date.year - base_date.year) * 12 + end_date.month - base_date.month
        # Jan 31 -> Feb 28 -> Mar 31, without drifting to the 28th.
        candidates = (
            base_date + relativedelta(months=i * interval)
            for i in range(max(1, elapsed // interval), last // interval + 1)
        )
    else:
        days = interval * (7 if frequency == "weekly" else 1)
        first = max(1, (start - base_date).days // days)
        candidates = (
            base_date + timedelta(days=i * days) for i in range(first, (end_date - base_date).days // days + 1)
        )
    return [d for d in candidates if d >= start]


def _withdraw(rule, *, keep=(), skip_id=None):
    """Return unwanted future repeats to drafts. Preserve history and skipped dates."""
    copies = rule.occurrences.exclude(occurrence_date__in=keep)
    if skip_id is not None:
        copies = copies.filter(pk=skip_id)
    post_ids = copies.filter(post__platform_posts__status="scheduled").values("post_id")
    posts = Post.objects.filter(pk__in=post_ids, workspace_id=rule.post.workspace_id)
    now = timezone.now()
    for post in posts.select_for_update().order_by("pk"):
        children = list(post.platform_posts.select_for_update().order_by("pk"))
        changed = []
        for pp in children:
            if pp.status != "scheduled" or pp.retry_count or pp.platform_post_id:
                continue
            scheduled_at = pp.scheduled_at or post.scheduled_at
            if scheduled_at is None or scheduled_at <= now:
                continue
            pp.transition_to("draft")
            pp.scheduled_at = None
            pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "scheduled_at", "updated_at"])
            changed.append(pp.social_account_id)
        if changed:
            QueueEntry.objects.filter(post=post, queue__social_account_id__in=changed).delete()
            if not any(p.status in ("scheduled", "publishing") and not p.scheduled_at for p in children):
                sync_post_scheduled_at(post)
            if skip_id is None and len(changed) == len(children):
                copies.filter(post=post).update(withdrawn_at=timezone.now())


@transaction.atomic
def skip_occurrence(rule, occurrence):
    """A single cancellation is permanent even when the pattern changes later."""
    locked = RecurrenceRule.objects.select_for_update().get(pk=rule.pk)
    _withdraw(locked, skip_id=occurrence.pk)
    locked.occurrences.filter(pk=occurrence.pk).update(withdrawn_at=None)


def _restore_withdrawn(rule, schedule):
    """Restore only untouched drafts withdrawn by the series itself, never create replacements."""
    source = rule.post
    if source.workspace.approval_workflow_mode not in ("none", "optional"):
        return
    copies = rule.occurrences.filter(
        withdrawn_at__isnull=False, occurrence_date__in=schedule, post__workspace_id=source.workspace_id
    )
    originals = {pp.social_account_id: pp for pp in source.platform_posts.all()}
    for item in copies.select_for_update(of=("self",)):
        post = Post.objects.select_for_update().get(pk=item.post_id)
        children = list(post.platform_posts.select_for_update(of=("self",)).select_related("social_account"))
        if (
            post.updated_at > item.withdrawn_at
            or not children
            or any(
                pp.status != "draft"
                or pp.updated_at > item.withdrawn_at
                or pp.social_account_id not in originals
                or originals[pp.social_account_id].status not in _RECURRING_COMMITTED_STATUSES
                or publish_blocker(
                    pp.social_account, media_types=platform_post_media_types(pp), platform_extra=pp.platform_extra
                )
                for pp in children
            )
        ):
            continue
        for pp in children:
            original = originals[pp.social_account_id]
            offset = (original.scheduled_at or source.scheduled_at) - source.scheduled_at
            pp.transition_to("scheduled")
            pp.scheduled_at = schedule[item.occurrence_date] + offset
            pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "scheduled_at", "updated_at"])
        sync_post_scheduled_at(post)
        item.withdrawn_at = None
        item.save(update_fields=["withdrawn_at"])


def stop_deleted_series(sender, instance, **kwargs):
    """A source can also be deleted by bulk calendar actions."""
    if instance.is_active:
        _withdraw(instance)


@transaction.atomic
def configure_series(post, values, *, new_id=None):
    """Serialize changes in the same source-then-rule order as the daily sweep."""
    source = Post.objects.select_for_update().get(pk=post.pk)
    rule = RecurrenceRule.objects.select_for_update().filter(post=source).first()
    if not values:
        if rule and rule.is_active:
            rule.is_active = False
            rule.save(update_fields=["is_active"])
            _withdraw(rule)
        return
    if not rule:
        rule = RecurrenceRule(post=source)
        if new_id:
            rule.id = new_id
    rule.frequency = values["recurrence_frequency"]
    rule.interval = values["recurrence_interval"]
    rule.end_date = values["recurrence_end_date"]
    rule.is_active = True
    rule.save(force_insert=rule._state.adding)
    _generate(rule, reconcile=True)


def _generate(rule, *, reconcile=False):
    """Caller holds the source and rule locks through all four bulk inserts."""
    source = rule.post
    workspace = source.workspace
    if not source.scheduled_at or workspace.is_archived:
        return 0
    now = timezone.now()
    tz = ZoneInfo(workspace.effective_timezone or "UTC")
    anchor = source.scheduled_at.astimezone(tz)
    today = now.astimezone(tz).date()
    cutoff = today + timedelta(days=LOOKAHEAD_DAYS)
    dates = _compute_recurrence_dates(
        anchor.date(), rule.frequency, rule.interval, min(rule.end_date or cutoff, cutoff), start_date=today
    )
    # A manually moved occurrence reserves its original day and its new day.
    reserved = set(rule.occurrences.filter(occurrence_date__in=dates).values_list("occurrence_date", flat=True))
    schedule = {}
    if reconcile or any(day not in reserved for day in dates):
        if reconcile:
            _withdraw(rule, keep=dates)
        existing = rule.occurrences.filter(post__scheduled_at__gte=now).values_list("post__scheduled_at", flat=True)
        occupied = {dt.astimezone(tz).date() for dt in existing}
        for day in dates:
            dt = datetime.combine(day, anchor.time(), tzinfo=tz).astimezone(UTC)
            if day not in occupied and dt > now:
                schedule[day] = dt
        if reconcile:
            _restore_withdrawn(rule, schedule)
    new_dates = {d: dt for d, dt in schedule.items() if d not in reserved}
    if new_dates:
        _create_occurrences(rule, new_dates)
    rule.last_generated_at = now
    if rule.end_date and today > rule.end_date:
        rule.is_active = False
    rule.save(update_fields=["last_generated_at", "is_active"])
    return len(new_dates)


def _create_occurrences(rule, new_dates):
    source = rule.post
    accounts = list(source.platform_posts.select_related("social_account"))
    attachments = list(source.media_attachments.all())
    media = post_media_types(source)
    # Each newly generated post needs its own approval in a required-review workspace.
    direct = source.workspace.approval_workflow_mode in ("none", "optional")
    eligible = {}
    for pp in accounts:
        if pp.social_account.workspace_id != source.workspace_id:
            raise ValueError("Recurring target belongs to another workspace.")
        eligible[pp.id] = (
            direct
            and pp.status in _RECURRING_COMMITTED_STATUSES
            and not publish_blocker(
                pp.social_account,
                media_types=platform_post_media_types(pp, base_media_types=media),
                platform_extra=pp.platform_extra,
            )
        )
    posts = Post.objects.bulk_create(
        [
            Post(
                workspace_id=source.workspace_id,
                author_id=source.author_id,
                title=source.title,
                caption=source.caption,
                first_comment=source.first_comment,
                internal_notes=source.internal_notes,
                tags=source.tags,
                category_id=source.category_id,
                scheduled_at=dt,
            )
            for dt in new_dates.values()
        ]
    )
    RecurrenceOccurrence.objects.bulk_create(
        [
            RecurrenceOccurrence(rule=rule, occurrence_date=d, post=post)
            for d, post in zip(new_dates, posts, strict=True)
        ]
    )
    targets = []
    for post in posts:
        for pp in accounts:
            offset = (pp.scheduled_at or source.scheduled_at) - source.scheduled_at
            extra = pp.platform_extra or {}
            targets.append(
                PlatformPost(
                    post=post,
                    social_account=pp.social_account,
                    platform_specific_title=pp.platform_specific_title,
                    platform_specific_caption=pp.platform_specific_caption,
                    platform_specific_first_comment=pp.platform_specific_first_comment,
                    platform_specific_media=pp.platform_specific_media,
                    platform_extra=authored_youtube_settings(extra)
                    if pp.social_account.platform == "youtube"
                    else extra,
                    scheduled_at=post.scheduled_at + offset,
                    status="scheduled" if eligible[pp.id] else "draft",
                )
            )
    PlatformPost.objects.bulk_create(targets)
    PostMedia.objects.bulk_create(
        [
            PostMedia(
                post=post,
                media_asset_id=pm.media_asset_id,
                position=pm.position,
                alt_text=pm.alt_text,
                platform_overrides=pm.platform_overrides,
            )
            for post in posts
            for pm in attachments
        ]
    )


def generate_recurring_posts():
    """One transaction per series. A broken series cannot roll back its neighbors."""
    total = 0
    sources = RecurrenceRule.objects.filter(is_active=True).values_list("post_id", flat=True)
    for post_id in sources.iterator():
        try:
            with transaction.atomic():
                source = Post.objects.select_for_update().filter(pk=post_id).first()
                if not source:
                    continue
                rule = RecurrenceRule.objects.select_for_update().filter(post=source, is_active=True).first()
                if rule:
                    rule.post = source
                    total += _generate(rule)
        except Exception:
            logger.exception("Failed to generate recurrences for post %s", post_id)
    return total


@background(schedule=0)
def run_recurrence_cycle():
    logger.info("Generated %d recurring posts", generate_recurring_posts())
