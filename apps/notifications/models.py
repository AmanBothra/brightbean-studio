import uuid

from django.conf import settings
from django.db import models


class EventType(models.TextChoices):
    POST_SUBMITTED = "post_submitted", "Post submitted for approval"
    POST_APPROVED = "post_approved", "Post approved"
    POST_CHANGES_REQUESTED = "post_changes_requested", "Post changes requested"
    POST_REJECTED = "post_rejected", "Post rejected"
    POST_PUBLISHED = "post_published", "Post published"
    POST_FAILED = "post_failed", "Post failed"
    NEW_INBOX_MESSAGE = "new_inbox_message", "New inbox message"
    INBOX_SLA_OVERDUE = "inbox_sla_overdue", "Inbox SLA overdue"
    CLIENT_APPROVAL_REQUESTED = "client_approval_requested", "Client approval requested"
    TEAM_MEMBER_INVITED = "team_member_invited", "Team member invited"
    SOCIAL_ACCOUNT_DISCONNECTED = "social_account_disconnected", "Social account disconnected"
    REPORT_GENERATED = "report_generated", "Report generated"
    ENGAGEMENT_ALERT = "engagement_alert", "Engagement alert"
    COMMENT_MENTION = "comment_mention", "Mentioned in a comment"
    APPROVAL_REMINDER = "approval_reminder", "Approval reminder"
    APPROVAL_STALLED = "approval_stalled", "Stalled approval escalation"
    APPROVAL_HOLD_REQUESTED = "approval_hold_requested", "Client requested a hold"
    CLIENT_CONNECTED_ACCOUNTS = "client_connected_accounts", "Client connected accounts"


class Channel(models.TextChoices):
    IN_APP = "in_app", "In-App"
    EMAIL = "email", "Email"
    WEBHOOK = "webhook", "Webhook"


class DeliveryStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    DELIVERED = "delivered", "Delivered"
    FAILED = "failed", "Failed"


class Notification(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    event_type = models.CharField(max_length=50, choices=EventType.choices, db_index=True)
    title = models.CharField(max_length=255)
    body = models.TextField(blank=True, default="")
    data = models.JSONField(default=dict, blank=True)
    source_comment = models.ForeignKey(
        "approvals.PostComment", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # Snapshot the channel decision so later preference edits don't expose
    # previously suppressed messages. Direct in-app records stay visible.
    in_app = models.BooleanField(default=True)
    is_read = models.BooleanField(default=False, db_index=True)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "notifications_notification"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["user", "is_read", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.title} → {self.user}"

    @classmethod
    def accessible_to(cls, user):
        """Share current workspace and content access checks across all channels."""
        from django.db.models import Exists, OuterRef, Q
        from django.db.models.fields.json import KT
        from django.db.models.functions import Cast

        from apps.approvals.models import PostComment
        from apps.composer.models import Post
        from apps.members.models import BUILTIN_ROLE_PERMISSIONS, WorkspaceMembership

        roles = WorkspaceMembership.WorkspaceRole
        external = PostComment.Visibility.EXTERNAL
        visible_comments = PostComment.objects.filter(
            Q(post__workspace__memberships__workspace_role__in=[r for r in roles if r != roles.CLIENT])
            | (Q(visibility=external) & (Q(parent_comment=None) | Q(parent_comment__visibility=external))),
            pk=OuterRef("source_comment_id"),
            deleted_at__isnull=True,
            parent_comment__deleted_at__isnull=True,
            post__workspace__is_archived=False,
            post__workspace__memberships__user=user,
            post__workspace__organization__memberships__user=user,
        )
        # Compare the stored JSON string with trusted UUIDs. Invalid IDs
        # must not break a whole drawer or digest by casting them to UUID.
        memberships = WorkspaceMembership.objects.filter(
            user=user,
            workspace__is_archived=False,
            workspace__organization__memberships__user=user,
        ).annotate(key=Cast("workspace_id", models.CharField()))

        def permitted(permission):
            allowed = [role for role, perms in BUILTIN_ROLE_PERMISSIONS.items() if perms.get(permission)]
            return memberships.filter(
                Q(custom_role=None, workspace_role__in=allowed) | Q(**{f"custom_role__permissions__{permission}": True})
            )

        reviews = permitted("approve_posts").exclude(workspace_role=roles.CLIENT)
        clients = memberships.filter(workspace_role=roles.CLIENT)
        managers = memberships.filter(workspace_role__in=[roles.OWNER, roles.MANAGER])
        # Before reminders recorded the stage, an internal draft excerpt and a
        # client prompt shared an event type. Never show unmarked text to clients.
        reminder = Q(event_type=EventType.APPROVAL_REMINDER)
        client_prompt = Q(data__stage="pending_client")
        scoped = (
            Q(scope__in=memberships.values("key"))
            & (
                ~Q(event_type__in=[EventType.POST_SUBMITTED, EventType.APPROVAL_HOLD_REQUESTED])
                | Q(scope__in=reviews.values("key"))
            )
            & (
                ~reminder
                | (client_prompt & Q(scope__in=clients.values("key")))
                | ((~Q(data__has_key="stage") | Q(data__stage="pending_review")) & Q(scope__in=reviews.values("key")))
            )
            & (~Q(event_type=EventType.APPROVAL_STALLED) | Q(scope__in=managers.values("key")))
            & (
                ~Q(event_type__in=[EventType.NEW_INBOX_MESSAGE, EventType.INBOX_SLA_OVERDUE])
                | Q(scope__in=permitted("use_inbox").values("key"))
            )
        )
        # Old publisher rows have post references but no workspace. Resolve
        # their current owner without treating malformed or deleted posts as
        # global messages. Guard the cast so the lookup can use the post PK.
        legacy_failure = Q(event_type=EventType.POST_FAILED, data__has_any_keys=["post_id", "platform_post_id"])
        post_id = models.Case(
            models.When(
                post_key__regex=r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$",
                then=Cast("post_key", models.UUIDField()),
            ),
        )
        visible_posts = Post.objects.filter(
            pk=OuterRef("legacy_post_id"), workspace_id__in=memberships.values("workspace_id")
        )
        unscoped = (
            ~Q(data__has_key="workspace_id")
            & ~Q(event_type__in=[EventType.APPROVAL_REMINDER, EventType.APPROVAL_STALLED])
            & (~legacy_failure | Exists(visible_posts))
        )
        return (
            cls.objects.filter(user=user)
            .alias(scope=KT("data__workspace_id"), post_key=KT("data__post_id"))
            .alias(legacy_post_id=post_id)
            .filter(
                unscoped | scoped,
                ~Q(event_type=EventType.COMMENT_MENTION) | Exists(visible_comments),
            )
        )

    @classmethod
    def in_app_for(cls, user):
        return cls.accessible_to(user).filter(in_app=True)


class NotificationPreference(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notification_preferences",
    )
    event_type = models.CharField(max_length=50, choices=EventType.choices)
    channel = models.CharField(max_length=20, choices=Channel.choices)
    is_enabled = models.BooleanField(default=True)

    class Meta:
        db_table = "notifications_preference"
        unique_together = [("user", "event_type", "channel")]

    def __str__(self):
        status = "on" if self.is_enabled else "off"
        return f"{self.user} | {self.event_type} | {self.channel} = {status}"


class NotificationDelivery(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    notification = models.ForeignKey(
        Notification,
        on_delete=models.CASCADE,
        related_name="deliveries",
    )
    channel = models.CharField(max_length=20, choices=Channel.choices)
    status = models.CharField(
        max_length=20,
        choices=DeliveryStatus.choices,
        default=DeliveryStatus.PENDING,
        db_index=True,
    )
    error_message = models.TextField(blank=True, default="")
    delivered_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    # Set by notify() when this row is deliberately queued for a digest instead
    # of dispatched. It has to be a positive marker: "PENDING with no
    # next_retry_at" also describes a row whose inline dispatch was interrupted
    # — a deploy SIGTERM or an OOM kill mid-send — and those must not be
    # silently swept into somebody's digest and marked delivered.
    batch_queued_at = models.DateTimeField(null=True, blank=True)
    # Set while a digest run owns this row, so two overlapping runs cannot both
    # put it in an email. A claim older than BATCH_CLAIM_TIMEOUT is treated as
    # abandoned and may be re-claimed — the same "a worker died holding this"
    # reasoning the publisher applies to rows stuck in ``publishing``.
    batch_claimed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "notifications_delivery"
        indexes = [
            models.Index(fields=["status", "next_retry_at"]),
        ]

    def __str__(self):
        return f"{self.notification.title} via {self.channel} ({self.status})"


class QuietHours(models.Model):
    """Per-user quiet hours configuration for notification suppression."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="quiet_hours",
    )
    is_enabled = models.BooleanField(default=False)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    timezone = models.CharField(max_length=50, default="UTC")
    digest_mode = models.BooleanField(
        default=False,
        help_text="Batch email notifications into a daily digest.",
    )

    class Meta:
        db_table = "notifications_quiet_hours"
        verbose_name_plural = "Quiet hours"

    def __str__(self):
        if self.is_enabled:
            return f"{self.user} quiet {self.start_time}–{self.end_time} ({self.timezone})"
        return f"{self.user} quiet hours disabled"
