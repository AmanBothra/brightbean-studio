"""Stage uploads owned by an outer transaction until the asset is committed."""

import os
import re
from datetime import timedelta

from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone

from .models import MediaAsset
from .storage import move_upload

_STAGING = "upload_staging"
_UPLOADS = "media_library/uploads"
_STAGED_NAME = re.compile(r"([a-f0-9]{32})\.[a-z0-9]+")
_STAGING_TTL = timedelta(days=1)


def stage_upload(asset, uploaded_file):
    """Use an asset-specific key with the extension from the MIME sniff."""
    suffix = os.path.splitext(uploaded_file.name)[1]
    name = f"{asset.pk.hex}{suffix}"
    staged = default_storage.save(f"{_STAGING}/{name}", uploaded_file)
    if staged != f"{_STAGING}/{name}":
        default_storage.delete(staged)
        raise FileExistsError("Upload staging key already in use.")
    asset.file = f"{_UPLOADS}/{name}"
    return staged


def publish_upload(asset_id, destination):
    """Publish at most once, even if both the callback and worker are running."""
    if not destination or not destination.startswith(f"{_UPLOADS}/") or default_storage.exists(destination):
        return
    name = os.path.basename(destination)
    match = _STAGED_NAME.fullmatch(name)
    if not match or match[1] != asset_id.hex:
        return
    with transaction.atomic():
        current = MediaAsset.objects.select_for_update().filter(pk=asset_id, file=destination).first()
        if current and not default_storage.exists(destination):
            move_upload(f"{_STAGING}/{name}", destination)


def sweep_staged_uploads():
    """Expire abandoned uploads, recovering a committed upload before deletion."""
    from .tasks import cleanup_storage

    try:
        _, names = default_storage.listdir(_STAGING)
    except FileNotFoundError:
        return
    cutoff = timezone.now() - _STAGING_TTL
    for name in names:
        match = _STAGED_NAME.fullmatch(name)
        if not match:
            continue
        key = f"{_STAGING}/{name}"
        try:
            if default_storage.get_modified_time(key) >= cutoff:
                continue
            asset = MediaAsset.objects.filter(pk=match[1], file=f"{_UPLOADS}/{name}").first()
            if asset:
                publish_upload(asset.pk, asset.file.name)
            cleanup_storage.now([key])
        except FileNotFoundError:
            # A worker already published it.
            continue
