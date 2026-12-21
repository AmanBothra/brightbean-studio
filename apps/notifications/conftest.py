import pytest
from background_task.models import Task
from background_task.tasks import bg_runner

from .tasks import deliver_notification


@pytest.fixture
def run_notification_jobs():
    """Execute only the outbound jobs enqueued by the test, with real task arguments."""

    def run():
        jobs = list(Task.objects.filter(task_name=deliver_notification.name).order_by("pk"))
        for job in jobs:
            bg_runner(deliver_notification, job)
        return len(jobs)

    return run
