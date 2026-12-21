from django.apps import AppConfig


class MediaLibraryConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.media_library"
    verbose_name = "Media Library"

    def ready(self):
        from django.db.models.signals import post_delete, post_migrate
        from pillow_heif import register_heif_opener

        # Teach Pillow to open HEIF/HEIC. The registration is global and has to
        # happen before the first Image.open, so it belongs at app startup
        # rather than next to any one call site.
        register_heif_opener()

        post_migrate.connect(self._register_tasks, sender=self)
        for model in ("media_library.MediaAsset", "media_library.MediaAssetVersion", "workspaces.Workspace"):
            post_delete.connect(self._queue_cleanup, sender=model)

    @staticmethod
    def _queue_cleanup(sender, instance, using, **kwargs):
        from django.db import transaction

        from .tasks import cleanup_storage

        fields = ("icon",) if sender._meta.model_name == "workspace" else ("file", "thumbnail")
        names = [getattr(instance, field).name for field in fields if getattr(instance, field)]
        if names:
            transaction.on_commit(lambda: cleanup_storage(names), using=using)

    @staticmethod
    def _register_tasks(sender, **kwargs):
        from apps.common.background import register_recurring_task
        from apps.media_library.tasks import (
            ORPHANED_MEDIA_SWEEP_INTERVAL_SECONDS,
            PENDING_UPLOAD_SWEEP_INTERVAL_SECONDS,
            run_orphaned_media_sweep,
            sweep_pending_uploads,
        )

        # Reap expired, never-finalized presigned uploads (hourly) and media
        # report unused library media without deleting it (daily).
        register_recurring_task(
            sweep_pending_uploads,
            repeat=PENDING_UPLOAD_SWEEP_INTERVAL_SECONDS,
            verbose_name="sweep_pending_uploads",
        )
        register_recurring_task(
            run_orphaned_media_sweep,
            repeat=ORPHANED_MEDIA_SWEEP_INTERVAL_SECONDS,
            verbose_name="run_orphaned_media_sweep",
        )
