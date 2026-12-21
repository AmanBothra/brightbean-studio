from django.apps import AppConfig
from django.db.models.signals import post_migrate


class CalendarConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.calendar"
    verbose_name = "Content Calendar"

    def ready(self):
        from . import signals  # noqa: F401

        post_migrate.connect(self._register_tasks, sender=self)

    @staticmethod
    def _register_tasks(sender, **kwargs):
        from apps.common.background import register_recurring_task

        from .tasks import run_recurrence_cycle

        register_recurring_task(run_recurrence_cycle, repeat=86400, verbose_name="generate_recurring_posts")
