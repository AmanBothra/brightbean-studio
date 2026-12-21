"""Background tasks for media processing."""

import logging
import os
import tempfile
from datetime import timedelta

from background_task import background
from django.core.files.base import File
from django.db import transaction
from django.utils import timezone

from .models import MediaAsset, MediaAssetVersion
from .services import (
    ImageTooLargeError,
    apply_image_edits,
    extract_image_metadata,
    extract_video_metadata,
    generate_image_thumbnail,
    generate_video_thumbnail,
    promote_version,
    transcode_image_to_jpeg,
    trim_video,
)
from .staging import publish_upload, sweep_staged_uploads
from .storage import download_to_path
from .validators import TRANSCODED_IMAGE_MIMES

logger = logging.getLogger(__name__)


@background(schedule=0)
def process_media_asset(asset_id):
    """Process a newly uploaded media asset: extract metadata and generate thumbnail."""
    try:
        asset = MediaAsset.objects.get(pk=asset_id)
    except MediaAsset.DoesNotExist:
        logger.warning("MediaAsset %s not found for processing", asset_id)
        return

    # A worker can claim the job before the web process finishes its
    # on_commit callback, or the web process can die before running it.
    publish_upload(asset.pk, asset.file.name)
    original = asset.file.name
    # A promotion can win while Pillow or FFmpeg runs. Every state write
    # belongs only to the input revision, including failures.
    source = MediaAsset.objects.filter(pk=asset.pk, file=original, current_version_id=asset.current_version_id)
    if not source.update(processing_status=MediaAsset.ProcessingStatus.PROCESSING):
        return
    try:
        if asset.media_type in (MediaAsset.MediaType.IMAGE, MediaAsset.MediaType.GIF):
            _process_image(asset)
        elif asset.media_type == MediaAsset.MediaType.VIDEO:
            _process_video(asset)
        asset.processing_status = MediaAsset.ProcessingStatus.COMPLETED
        fields = ["processing_status", "width", "height", "duration", "thumbnail", "updated_at"]
        if original != asset.file.name:
            _commit_conversion(asset, original, fields)
        else:
            if (
                not source.update(
                    processing_status=asset.processing_status,
                    width=asset.width,
                    height=asset.height,
                    duration=asset.duration,
                    thumbnail=asset.thumbnail.name or "",
                    updated_at=timezone.now(),
                )
                and asset.thumbnail
            ):
                cleanup_storage.now([asset.thumbnail.name])
    except ImageTooLargeError as exc:
        # Determinate, and the user can act on it, so say so at WARNING with the
        # dimensions rather than dumping a traceback. Still FAILED — an asset we
        # cannot thumbnail is not a processed asset. Keep the dimensions we did
        # read, so the library can show what was wrong with it.
        logger.warning("Media asset %s rejected: %s", asset_id, exc)
        asset.processing_status = MediaAsset.ProcessingStatus.FAILED
        source.update(
            processing_status=asset.processing_status, width=asset.width, height=asset.height, updated_at=timezone.now()
        )
    except Exception:
        if original != asset.file.name:
            cleanup_storage.now([asset.file.name, asset.thumbnail.name])
        logger.exception("Failed to process media asset %s", asset_id)
        asset.processing_status = MediaAsset.ProcessingStatus.FAILED
        source.update(processing_status=asset.processing_status)


def _process_image(asset):
    """Extract metadata and generate thumbnail for an image.

    ``ImageTooLargeError`` is allowed to propagate to ``process_media_asset``,
    which marks the asset FAILED. Swallowing it left the asset COMPLETED with
    0x0 dimensions and no thumbnail, which reads as "this worked" everywhere
    in the UI.
    """
    if asset.mime_type in TRANSCODED_IMAGE_MIMES:
        _replace_with_jpeg(asset)

    metadata = extract_image_metadata(asset.file)
    asset.width = metadata.get("width", 0)
    asset.height = metadata.get("height", 0)

    thumbnail = generate_image_thumbnail(asset.file)
    if thumbnail:
        asset.thumbnail.save(f"thumb_{asset.id}.jpg", thumbnail, save=False)


def _replace_with_jpeg(asset):
    """Prepare JPEG output. Commit the replacement with its metadata."""
    jpeg = transcode_image_to_jpeg(asset.file)
    old_name = asset.file.name
    stem = os.path.splitext(os.path.basename(old_name))[0] or "image"
    asset.file.save(f"{stem}.jpg", jpeg, save=False)
    asset.filename = f"{os.path.splitext(asset.filename)[0] or stem}.jpg"
    asset.mime_type = "image/jpeg"
    asset.file_size = jpeg.size


def _commit_conversion(asset, original, fields):
    """Serialize conversion with edit reservations and switch their input together."""
    from .services import reserve_replacement_quota

    with transaction.atomic():
        current = MediaAsset.objects.select_for_update().get(pk=asset.pk)
        if current.file.name != original or current.current_version_id != asset.current_version_id:
            cleanup_storage.now([asset.file.name, asset.thumbnail.name])
            return
        reserve_replacement_quota(current, asset.file_size)
        asset.save(update_fields=[*fields, "file", "filename", "mime_type", "file_size"])
        # Pre-0004 reservations have no pending flag. Keep the placeholder
        # recognizable until its own task adopts it, even if conversion wins.
        _legacy_inputs(asset, original).update(file=asset.file.name, file_size=asset.file_size)
        asset.versions.filter(is_pending=True, file=original).update(
            file=asset.file.name, filename=asset.filename, mime_type=asset.mime_type, file_size=asset.file_size
        )
    # Completed historical versions may still reference the original.
    try:
        cleanup_storage.now([original])
    except Exception:
        logger.warning("Could not remove the converted original %s", original, exc_info=True)
        cleanup_storage([original])


def _process_video(asset):
    """Extract metadata and generate thumbnail for a video."""
    with tempfile.NamedTemporaryFile(suffix=f".{asset.file_extension}", delete=False) as tmp:
        tmp_path = tmp.name
    download_to_path(asset.file, tmp_path)

    try:
        metadata = extract_video_metadata(tmp_path)
        asset.width = metadata.get("width", 0)
        asset.height = metadata.get("height", 0)
        if "duration_seconds" in metadata:
            asset.duration = metadata["duration_seconds"]

        thumbnail = generate_video_thumbnail(tmp_path)
        if thumbnail:
            asset.thumbnail.save(f"thumb_{asset.id}.jpg", thumbnail, save=False)
    finally:
        import os

        os.unlink(tmp_path)


def _legacy_inputs(asset, filename):
    return asset.versions.filter(
        is_pending=False,
        filename="",
        mime_type="",
        file=filename,
        width__isnull=True,
        height__isnull=True,
    )


def _prepare_edit(version):
    """Resolve the source before entering the terminal edit failure handler."""
    asset = version.media_asset
    if not version.is_pending:
        # Lock in the same order as conversion. A worker may have loaded
        # the HEIC version just before the JPEG replacement committed.
        with transaction.atomic():
            asset = MediaAsset.objects.select_for_update().get(pk=asset.pk)
            if (
                not _legacy_inputs(asset, asset.file.name)
                .filter(pk=version.pk)
                .update(is_pending=True, filename=asset.filename, mime_type=asset.mime_type)
            ):
                return False
            version.refresh_from_db()
            version.media_asset = asset
    # A failed commit callback can leave the input staged. Moving it is
    # idempotent. Propagate temporary storage errors for task-runner retry.
    publish_upload(asset.pk, version.file.name)
    return True


@background(schedule=0)
def process_image_edit(version_id, operations):
    """Apply image edits to create a new version file."""
    try:
        version = MediaAssetVersion.objects.select_related("media_asset").get(pk=version_id)
    except MediaAssetVersion.DoesNotExist:
        logger.warning("MediaAssetVersion %s not found", version_id)
        return

    if not _prepare_edit(version):
        return
    if version.mime_type in TRANSCODED_IMAGE_MIMES and version.media_asset.processing_status in (
        MediaAsset.ProcessingStatus.PENDING,
        MediaAsset.ProcessingStatus.PROCESSING,
    ):
        # The upload worker will switch this version to the JPEG under lock.
        # A stalled upload falls back to the worker's bounded retry policy.
        if timezone.now() - version.created_at > timedelta(minutes=10):
            raise RuntimeError("Still waiting for HEIF conversion")
        process_image_edit(str(version.pk), operations, schedule=5)
        return
    source_name = version.file.name
    try:
        edited_file, (width, height) = apply_image_edits(version.file, operations)

        suffix = os.path.splitext(edited_file.name)[1]
        version.file.save(f"edited_{version.id}{suffix}", edited_file, save=False)
        version.width = width
        version.height = height
        version.file_size = edited_file.size if hasattr(edited_file, "size") else len(edited_file.read())
        version.filename = os.path.splitext(version.media_asset.filename)[0][:251] + suffix
        version.mime_type = "image/png" if suffix == ".png" else "image/jpeg"

        thumbnail = generate_image_thumbnail(version.file)
        if thumbnail:
            version.thumbnail.save(f"thumb_v{version.id}.jpg", thumbnail, save=False)
        promote_version(version)
    except Exception:
        logger.exception("Failed to process image edit for version %s", version_id)
        _discard_edit(version, source_name)


def _discard_edit(version, source_name):
    # Failed output was written to unique, unpublished storage keys. Never remove
    # the shared source, or the output another worker already committed.
    for field in (version.thumbnail, version.file):
        if field and field.name != source_name:
            cleanup_storage.now([field.name])
    MediaAssetVersion.objects.filter(pk=version.pk, is_pending=True).delete()


@background(schedule=0)
def process_video_trim(version_id, start_seconds, end_seconds):
    """Trim a video and update the version."""
    try:
        version = MediaAssetVersion.objects.select_related("media_asset").get(pk=version_id)
    except MediaAssetVersion.DoesNotExist:
        logger.warning("MediaAssetVersion %s not found", version_id)
        return

    if not _prepare_edit(version):
        return
    source_name = version.file.name
    asset = version.media_asset

    try:
        with tempfile.NamedTemporaryFile(suffix=f".{asset.file_extension}", delete=False) as tmp_in:
            input_path = tmp_in.name
        output_path = f"{input_path}_trimmed.mp4"

        try:
            download_to_path(version.file, input_path)
            trim_video(input_path, output_path, start_seconds, end_seconds)

            metadata = extract_video_metadata(output_path)
            if not metadata.get("width") or not metadata.get("height") or not metadata.get("duration_seconds"):
                raise ValueError("Trimmed output contains no playable video.")
            # Wrapped, not read: ContentFile(f.read()) held the whole trimmed
            # video in memory on its way back to storage, which the upload
            # streams from disk perfectly well without.
            with open(output_path, "rb") as f:
                version.file.save(f"trimmed_{version.id}.mp4", File(f, name=f"trimmed_{version.id}.mp4"), save=False)
            version.duration = metadata["duration_seconds"]
            version.width = metadata["width"]
            version.height = metadata["height"]

            version.file_size = os.path.getsize(output_path)
            version.filename = os.path.splitext(asset.filename)[0][:251] + ".mp4"
            version.mime_type = "video/mp4"

            thumbnail = generate_video_thumbnail(output_path)
            if thumbnail:
                version.thumbnail.save(f"thumb_v{version.id}.jpg", thumbnail, save=False)
            promote_version(version)

        finally:
            os.unlink(input_path)
            if os.path.exists(output_path):
                os.unlink(output_path)

    except Exception:
        logger.exception("Failed to process video trim for version %s", version_id)
        _discard_edit(version, source_name)


@background(schedule=0)
def cleanup_storage(names):
    """Idempotent, retryable deletion. Restored versions often reuse a storage key."""
    from django.core.files.storage import default_storage
    from django.db.models import Q

    from apps.workspaces.models import Workspace

    for key in set(names):
        if not key or "://" in key or key.startswith("/") or ".." in key.split("/"):
            continue
        lookup = Q(file=key) | Q(thumbnail=key)
        if (
            MediaAsset.objects.filter(lookup).exists()
            or MediaAssetVersion.objects.filter(lookup).exists()
            or Workspace.objects.filter(icon=key).exists()
        ):
            continue
        default_storage.delete(key)


# How often the recurring pending-upload sweep runs; registered on a repeating
# schedule by apps.media_library.apps.MediaLibraryConfig.
PENDING_UPLOAD_SWEEP_INTERVAL_SECONDS = 60 * 60  # hourly


@background(schedule=0)
def sweep_pending_uploads():
    """Delete expired, never-finalized presigned uploads and their objects.

    ``request_media_upload`` presigns a key and writes a ``PendingUpload`` row; if
    the agent never finalizes, the row (and any partially-uploaded object) would
    linger. This reaps anything past its expiry that was never finalized. Object
    deletion is best-effort — the object may never have been uploaded at all.
    """
    import contextlib

    from .models import PendingUpload
    from .storage import delete_object

    stale = PendingUpload.objects.filter(finalized_at__isnull=True, expires_at__lt=timezone.now())
    for pending in stale.iterator():
        with contextlib.suppress(Exception):
            delete_object(pending.storage_key)
        pending.delete()
    sweep_staged_uploads()


# How often the recurring orphaned-media sweep runs; registered on a repeating
# schedule by apps.media_library.apps.MediaLibraryConfig.
ORPHANED_MEDIA_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60  # daily


@background(schedule=0)
def run_orphaned_media_sweep():
    """Report unused assets. A saved library item need never be attached.

    Wraps ``services.sweep_orphaned_media`` (the same code path as the
    ``cleanup_orphaned_media`` command) so the cleanup runs on the shared
    ``process_tasks`` worker everywhere, not just the VPS maintenance container.
    """
    from .services import sweep_orphaned_media

    # min_age_days falls through to services.ORPHANED_MEDIA_MIN_AGE_DAYS (the
    # single source), matching the management command's default.
    sweep_orphaned_media(dry_run=True, log=logger.info)
