"""Series lifecycle, end-to-end Composer requests and PostgreSQL concurrency."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from unittest.mock import patch

from background_task.models import Task
from django.db import IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.members.models import WorkspaceMembership
from apps.publisher.engine import PublishEngine
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

from .apps import CalendarConfig
from .models import RecurrenceOccurrence, RecurrenceRule
from .recurrence import _compute_recurrence_dates, generate_recurring_posts
from .tasks import run_recurrence_cycle


class RecurrenceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="series@example.com", tos_accepted_at=timezone.now())
        self.ws = Workspace.objects.get(pk=self.user.last_workspace_id)
        self.ws.timezone = "UTC"
        self.ws.save()
        self.account = SocialAccount.objects.create(
            workspace=self.ws, platform="linkedin_personal", account_platform_id="first", account_name="First"
        )
        self.client.force_login(self.user)
        self.start = timezone.now().date() + timedelta(days=2)
        self.data = {
            "action": "schedule",
            "title": "Update",
            "caption": "Caption",
            "selected_accounts": str(self.account.pk),
            "scheduled_date": self.start.isoformat(),
            "scheduled_time": "09:30",
            "make_recurring": "on",
            "recurrence_request_id": str(uuid.uuid4()),
            "recurrence_frequency": "weekly",
            "recurrence_interval": "1",
            "recurrence_end_date": (self.start + timedelta(days=21)).isoformat(),
            f"override_title_{self.account.pk}": "Channel title",
        }
        self.url = reverse("composer:save_post", args=[self.ws.pk])

    def schedule(self):
        response = self.client.post(self.url, self.data, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 204, response.content[:400])
        return RecurrenceRule.objects.get(post__workspace=self.ws)

    def series_url(self, rule):
        return reverse("calendar:recurring_series", args=[self.ws.pk, rule.pk])

    def test_schedule_render_retry_and_cycle(self):
        new = self.client.get(reverse("composer:compose", args=[self.ws.pk]))
        self.assertContains(new, 'name="make_recurring"')
        self.data["recurrence_request_id"] = str(new.context["recurrence_request_id"])
        rule = self.schedule()
        self.schedule()
        self.assertEqual(generate_recurring_posts(), 0)
        self.assertEqual(Post.objects.count(), 4)
        self.assertEqual(PlatformPost.objects.count(), 4)
        copies = list(rule.occurrences.order_by("occurrence_date"))
        self.assertEqual([x.occurrence_date for x in copies], [self.start + timedelta(days=i) for i in (7, 14, 21)])
        for item in copies:
            child = item.post.platform_posts.get()
            self.assertEqual(child.platform_specific_title, "Channel title")
            self.assertEqual(child.status, "scheduled")
            self.assertEqual(item.post.title, "Update")
            self.assertEqual(item.post.scheduled_at.hour, 9)
        response = self.client.get(self.series_url(rule))
        self.assertContains(response, "All recurrences (3)")
        original = self.client.get(reverse("composer:compose_edit", args=[self.ws.pk, rule.post_id]))
        self.assertContains(original, "View all recurrences")
        self.assertContains(original, 'name="make_recurring"')
        copy = self.client.get(reverse("composer:compose_edit", args=[self.ws.pk, copies[0].post_id]))
        self.assertContains(copy, "View all recurrences")
        self.assertNotContains(copy, 'name="make_recurring"')
        calendar = self.client.get(reverse("calendar:calendar", args=[self.ws.pk]), {"date": self.start.isoformat()})
        self.assertEqual(calendar.status_code, 200)

    def test_deleted_edited_and_moved_copies_stay_independent(self):
        rule = self.schedule()
        first, second, third = list(rule.occurrences.order_by("occurrence_date"))
        first.post.delete()
        Post.objects.filter(pk=second.post_id).update(caption="Independent")
        Post.objects.filter(pk=third.post_id).update(scheduled_at=third.post.scheduled_at + timedelta(days=1))
        Post.objects.filter(pk=rule.post_id).update(caption="Changed source")
        self.assertEqual(generate_recurring_posts(), 0)
        self.assertEqual(Post.objects.count(), 3)
        self.assertTrue(Post.objects.filter(caption="Independent").exists())
        self.assertTrue(rule.occurrences.filter(post=None).exists())
        with self.assertRaises(IntegrityError), transaction.atomic():
            RecurrenceOccurrence.objects.create(rule=rule, occurrence_date=first.occurrence_date)

    def test_same_caption_different_series_and_draft_ignored(self):
        self.schedule()
        self.data["recurrence_request_id"] = str(uuid.uuid4())
        self.client.post(self.url, self.data)
        self.assertEqual(RecurrenceRule.objects.count(), 2)
        self.assertEqual(RecurrenceOccurrence.objects.count(), 6)
        self.client.post(self.url, self.data | {"action": "save_draft"})
        self.assertEqual(RecurrenceRule.objects.count(), 2)

    def test_invalid_requests_do_not_partially_save(self):
        for invalid in (
            {"recurrence_frequency": "hourly"},
            {"recurrence_interval": 0},
            {"recurrence_interval": "abc"},
            {"recurrence_interval": -1},
            {"recurrence_end_date": "x"},
            {"recurrence_end_date": self.start.isoformat()},
            {"selected_accounts": str(uuid.uuid4())},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.client.post(self.url, self.data | invalid).status_code, 400)
                self.assertFalse(Post.objects.exists())

    def test_creation_rolls_back_on_failure(self):
        with (
            patch("apps.calendar.recurrence.PostMedia.objects.bulk_create", side_effect=RuntimeError("fail")),
            self.assertRaises(RuntimeError),
        ):
            self.client.post(self.url, self.data)
        self.assertFalse(Post.objects.exists())
        self.assertFalse(RecurrenceRule.objects.exists())

    def test_frequency_edit_and_stop_preserve_history(self):
        rule = self.schedule()
        first = rule.occurrences.order_by("occurrence_date").first().post
        first.platform_posts.update(status="published", platform_post_id="remote")
        result = self.client.post(self.series_url(rule), self.data | {"action": "update", "recurrence_interval": 2})
        self.assertEqual(result.status_code, 302)
        self.assertEqual(PlatformPost.objects.filter(status="scheduled").count(), 2)
        self.assertEqual(self.client.post(self.series_url(rule), {"action": "stop"}).status_code, 302)
        rule.refresh_from_db()
        self.assertFalse(rule.is_active)
        self.assertEqual(first.platform_posts.get().platform_post_id, "remote")
        self.assertEqual(PlatformPost.objects.filter(status="scheduled").get().post_id, rule.post_id)
        self.assertEqual(generate_recurring_posts(), 0)

    def test_skip_one_stop_and_resume_reuses_the_same_rows(self):
        rule = self.schedule()
        url = self.series_url(rule)
        first, second, third = list(rule.occurrences.order_by("occurrence_date"))
        ids = set(Post.objects.values_list("pk", flat=True))
        self.assertContains(self.client.get(url), 'value="skip"')
        self.assertEqual(self.client.post(url, {"action": "skip", "occurrence": first.pk}).status_code, 302)
        self.assertEqual(first.post.status, "draft")
        self.assertEqual(second.post.status, "scheduled")
        self.client.post(url, {"action": "stop"})
        second.post.caption = "Edited while paused"
        second.post.save()
        self.client.post(url, self.data | {"action": "update"})
        self.assertEqual(first.post.status, "draft")
        self.assertEqual(second.post.status, "draft")
        self.assertEqual(third.post.status, "scheduled")
        self.assertEqual(set(Post.objects.values_list("pk", flat=True)), ids)
        self.assertEqual(generate_recurring_posts(), 0)

    def test_disable_in_composer_and_no_nested_series(self):
        rule = self.schedule()
        occurrence = rule.occurrences.first()
        copy_url = reverse("composer:save_post_edit", args=[self.ws.pk, occurrence.post_id])
        self.assertEqual(self.client.post(copy_url, self.data).status_code, 400)
        source_url = reverse("composer:save_post_edit", args=[self.ws.pk, rule.post_id])
        self.assertEqual(
            self.client.post(source_url, self.data | {"make_recurring": "", "recurrence_present": "1"}).status_code, 302
        )
        rule.refresh_from_db()
        self.assertFalse(rule.is_active)
        self.assertEqual(PlatformPost.objects.filter(status="scheduled").count(), 1)

    def test_expired_series_deactivates(self):
        rule = self.schedule()
        with patch("apps.calendar.recurrence.timezone.now", return_value=timezone.now() + timedelta(days=40)):
            self.assertEqual(generate_recurring_posts(), 0)
        rule.refresh_from_db()
        self.assertFalse(rule.is_active)

    def test_original_delete_stops_future_delivery(self):
        rule = self.schedule()
        rule.post.delete()
        self.assertFalse(RecurrenceRule.objects.exists())
        self.assertFalse(PlatformPost.objects.filter(status="scheduled").exists())

    def test_permissions_and_review(self):
        self.ws.approval_workflow_mode = "required_internal"
        self.ws.save()
        self.assertEqual(self.client.post(self.url, self.data).status_code, 400)
        self.ws.approval_workflow_mode = "none"
        self.ws.save()
        rule = self.schedule()
        self.ws.approval_workflow_mode = "required_internal"
        self.ws.save()
        rule.end_date = self.start + timedelta(days=28)
        rule.save()
        self.assertEqual(generate_recurring_posts(), 1)
        self.assertEqual(rule.occurrences.latest("occurrence_date").post.status, "draft")
        WorkspaceMembership.objects.filter(user=self.user, workspace=self.ws).update(workspace_role="editor")
        self.assertEqual(self.client.post(self.series_url(rule), {"action": "stop"}).status_code, 403)
        stranger = User.objects.create_user(email="elsewhere@example.com", tos_accepted_at=timezone.now())
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(self.series_url(rule)).status_code, 403)
        self.assertEqual(
            self.client.get(
                reverse("calendar:recurring_series", args=[stranger.last_workspace_id, rule.pk])
            ).status_code,
            404,
        )

    def test_long_running_rule_and_month_end(self):
        dates = _compute_recurrence_dates(date(2020, 1, 1), "daily", 1, date(2029, 1, 4), start_date=date(2029, 1, 3))
        self.assertEqual(dates, [date(2029, 1, 3), date(2029, 1, 4)])
        self.assertEqual(
            _compute_recurrence_dates(date(2028, 1, 31), "monthly", 1, date(2028, 3, 31)),
            [date(2028, 2, 29), date(2028, 3, 31)],
        )

    def test_daily_task_refreshes_window_once_and_copies_media(self):
        CalendarConfig._register_tasks(None)
        CalendarConfig._register_tasks(None)
        task = Task.objects.get(verbose_name="generate_recurring_posts")
        self.assertEqual(task.repeat, 86400)
        self.assertEqual(task.task_name, "apps.calendar.tasks.run_recurrence_cycle")
        self.data.update(recurrence_frequency="daily", recurrence_end_date="")
        rule = self.schedule()
        self.assertEqual(rule.occurrences.count(), 88)
        asset = MediaAsset.objects.create(
            workspace=self.ws,
            organization=self.ws.organization,
            file="test/i.jpg",
            filename="i.jpg",
            media_type="image",
            mime_type="image/jpeg",
        )
        PostMedia.objects.create(post=rule.post, media_asset=asset)
        with patch("apps.calendar.recurrence.timezone.now", return_value=timezone.now() + timedelta(days=1)):
            run_recurrence_cycle.now()
            run_recurrence_cycle.now()
        self.assertEqual(rule.occurrences.count(), 89)
        self.assertEqual(
            rule.occurrences.latest("occurrence_date").post.media_attachments.get().media_asset_id, asset.id
        )


class ConcurrentRecurrenceTest(TransactionTestCase):
    def test_repeated_worker_and_publisher_cycles_dispatch_a_due_copy_once(self):
        user = User.objects.create_user(email="worker@example.com")
        workspace = Workspace.objects.get(pk=user.last_workspace_id)
        workspace.timezone = "UTC"
        workspace.save()
        account = SocialAccount.objects.create(
            workspace=workspace, platform="linkedin_personal", account_platform_id="worker", account_name="Worker"
        )
        start = timezone.now() + timedelta(days=1)
        source = Post.objects.create(workspace=workspace, author=user, scheduled_at=start, caption="Repeat")
        PlatformPost.objects.create(post=source, social_account=account, scheduled_at=start, status="scheduled")
        rule = RecurrenceRule.objects.create(post=source, frequency="daily", end_date=start.date() + timedelta(days=1))
        run_recurrence_cycle.now()
        copy = rule.occurrences.get().post
        target = copy.platform_posts.get()
        source.platform_posts.update(status="published", published_at=start)
        success = {"success": True, "platform_post_id": "remote-copy", "status_code": 200, "response": {}}
        engine = PublishEngine()
        with (
            patch("django.utils.timezone.now", return_value=target.scheduled_at + timedelta(seconds=10)),
            patch.object(PublishEngine, "_dispatch_to_provider", return_value=success) as dispatch,
        ):
            self.assertEqual(engine.poll_and_publish(), 1)
            run_recurrence_cycle.now()
            self.assertEqual(engine.poll_and_publish(), 0)
        dispatch.assert_called_once()
        target.refresh_from_db()
        self.assertEqual(target.status, "published")
        self.assertEqual(target.platform_post_id, "remote-copy")
        self.assertEqual(rule.occurrences.count(), 1)

    def test_two_dispatchers_materialize_one_copy_per_date(self):
        user = User.objects.create_user(email="concurrent@example.com")
        start = datetime.combine(timezone.now().date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
        post = Post.objects.create(workspace_id=user.last_workspace_id, author=user, scheduled_at=start, caption="one")
        rule = RecurrenceRule.objects.create(post=post, frequency="daily", end_date=start.date() + timedelta(days=3))
        barrier = Barrier(2)

        def run():
            try:
                barrier.wait(timeout=5)
                return generate_recurring_posts()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            counts = list(pool.map(lambda _: run(), range(2)))
        self.assertEqual(sorted(counts), [0, 3])
        self.assertEqual(rule.occurrences.count(), 3)
        self.assertEqual(Post.objects.count(), 4)
