"""Migrations can run repeatedly without duplicating recurring worker jobs."""

import pytest
from background_task.models import Task
from background_task.tasks import tasks

from apps.analytics.apps import AnalyticsConfig
from apps.api.apps import ApiConfig
from apps.calendar.apps import CalendarConfig
from apps.intelligence.apps import IntelligenceConfig
from apps.social_accounts.apps import SocialAccountsConfig


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("register", "name", "repeat"),
    [
        (AnalyticsConfig._register_sync_task, "sync_all_account_analytics", 3600),
        (ApiConfig._register_idempotency_sweep, "sweep_idempotency", 3600),
        (CalendarConfig._register_tasks, "generate_recurring_posts", 86400),
        (IntelligenceConfig._register_recurring_tasks, "intelligence_reconcile", 21600),
        (SocialAccountsConfig._register_health_check_task, "schedule_all_health_checks", 21600),
    ],
)
def test_worker_registration_is_idempotent(register, name, repeat):
    jobs = Task.objects.filter(verbose_name=name)
    jobs.delete()
    register(sender=None)
    first = jobs.get()
    register(sender=None)
    assert jobs.get().pk == first.pk
    assert first.repeat == repeat
    assert first.task_name in tasks._tasks
