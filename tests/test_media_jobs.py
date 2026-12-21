"""The upload and edit services own the matching background tasks."""

import io
from unittest.mock import patch

import pytest
from background_task.models import Task
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from PIL import Image

from apps.media_library.models import MediaAsset
from apps.media_library.services import create_asset, queue_asset_edit
from apps.media_library.tasks import process_image_edit, process_media_asset, process_video_trim
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture
def upload(user, organization, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    workspace = Workspace.objects.create(organization=organization, name="Library")

    def create(shared=False):
        content = io.BytesIO()
        Image.new("RGB", (25, 20)).save(content, format="PNG")
        file = SimpleUploadedFile("photo.png", content.getvalue(), content_type="image/png")
        return create_asset(organization, None if shared else workspace, file, user)

    return create


@pytest.mark.parametrize("shared", [False, True])
def test_upload_and_edit_register_once_with_their_actual_worker_payloads(upload, user, shared):
    asset = upload(shared)
    job = Task.objects.get(task_name=process_media_asset.name)
    assert job.params() == ([str(asset.pk)], {})
    process_media_asset.now(str(asset.pk))
    asset.refresh_from_db()
    assert asset.processing_status == MediaAsset.ProcessingStatus.COMPLETED
    version = queue_asset_edit(asset, {"rotate": "90", "flip": "vertical"}, user)
    edit = Task.objects.get(task_name=process_image_edit.name)
    args, kwargs = edit.params()
    assert args == [str(version.pk), {"rotate": 90, "flip": "vertical"}]
    assert version.is_pending
    process_image_edit.now(*args, **kwargs)
    asset.refresh_from_db()
    assert (asset.width, asset.height) == (20, 25)


def test_upload_rollback_removes_job(upload):
    with transaction.atomic():
        asset = upload()
        assert Task.objects.filter(task_name=process_media_asset.name).count() == 1
        transaction.set_rollback(True)
    assert not MediaAsset.objects.filter(pk=asset.pk).exists()
    assert not Task.objects.filter(task_name=process_media_asset.name).exists()


def test_queue_failure_does_not_leave_a_stuck_pending_version(upload, user):
    asset = upload()
    with (
        patch("apps.media_library.tasks.process_image_edit", side_effect=RuntimeError("queue unavailable")),
        pytest.raises(RuntimeError, match="queue unavailable"),
    ):
        queue_asset_edit(asset, {"rotate": "90"}, user)
    assert not asset.versions.exists()


def test_invalid_changes_create_no_job_or_pending_version(upload, user):
    asset = upload()
    with pytest.raises(ValidationError):
        queue_asset_edit(asset, {"crop_x": "0"}, user)
    asset.media_type = MediaAsset.MediaType.VIDEO
    asset.save(update_fields=["media_type"])
    for start, end in [("NaN", "3"), ("2", "1"), ("bad", "3"), ("0", "inf")]:
        with pytest.raises(ValidationError):
            queue_asset_edit(asset, {"trim_start": start, "trim_end": end}, user)
    assert not asset.versions.exists()
    assert not Task.objects.filter(task_name__in=[process_image_edit.name, process_video_trim.name]).exists()
    version = queue_asset_edit(asset, {"trim_start": "1.5", "trim_end": "4"}, user)
    assert Task.objects.get(task_name=process_video_trim.name).params() == ([str(version.pk), 1.5, 4.0], {})
