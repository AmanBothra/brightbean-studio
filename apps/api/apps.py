from django.apps import AppConfig


class ApiConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.api"
    label = "agent_api"
    verbose_name = "Agent API"

    def ready(self):
        from django.db.models.signals import post_migrate

        post_migrate.connect(self._register_idempotency_sweep, sender=self)
        post_migrate.connect(self._register_usage_sweep, sender=self)

    @staticmethod
    def _register_idempotency_sweep(sender, **kwargs):
        """Register the recurring stale-idempotency sweep after migrations.

        Mirrors the pattern in ``apps.publisher.apps`` so the sweep is
        re-registered idempotently on every migrate. Without this, the
        24h replay window the model docstring promises would not be
        enforced and PENDING placeholders left by crashed workers would
        accumulate forever.
        """
        from apps.api.tasks import SWEEP_INTERVAL_SECONDS, sweep_stale_idempotency_records
        from apps.common.background import register_recurring_task

        register_recurring_task(
            sweep_stale_idempotency_records, repeat=SWEEP_INTERVAL_SECONDS, verbose_name="sweep_idempotency"
        )

    @staticmethod
    def _register_usage_sweep(sender, **kwargs):
        """Register the daily audit-log / usage-counter retention sweep."""
        from apps.api.tasks import USAGE_SWEEP_INTERVAL_SECONDS, sweep_api_usage_records
        from apps.common.background import register_recurring_task

        register_recurring_task(
            sweep_api_usage_records,
            repeat=USAGE_SWEEP_INTERVAL_SECONDS,
            verbose_name="sweep_api_usage",
        )
