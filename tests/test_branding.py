import json
from pathlib import Path

import pytest
from django.contrib.staticfiles import finders
from django.templatetags.static import static
from django.urls import reverse
from PIL import Image


@pytest.mark.django_db
@pytest.mark.parametrize("view", ["account_login", "account_signup"])
def test_account_branding(client, view):
    response = client.get(reverse(view))
    assert response.status_code == 200
    html = response.content.decode()
    assert "Mento Social</title>" in html
    assert static("img/mento-social.png") in html
    assert static("favicon/favicon.svg") in html
    assert static("favicon/site.webmanifest") in html


def test_installable_app_branding():
    manifest = json.loads(Path(finders.find("favicon/site.webmanifest")).read_text())
    assert manifest["name"] == "Mento Social"
    assert manifest["theme_color"] == "#111310"
    assert manifest["background_color"] == "#F5F7F2"
    for icon in manifest["icons"]:
        with Image.open(finders.find(f"favicon/{icon['src']}")) as image:
            assert icon["sizes"] == f"{image.width}x{image.height}"
    with Image.open(finders.find("favicon/favicon.ico")) as image:
        assert {(16, 16), (32, 32), (48, 48)} <= image.ico.sizes()


@pytest.mark.django_db
def test_workspace_keeps_its_own_identity_alongside_the_brand(client, org_owner, organization):
    from apps.members.models import WorkspaceMembership
    from apps.workspaces.models import Workspace

    workspace = Workspace.objects.create(organization=organization, name="Example Agency", timezone="Asia/Kolkata")
    WorkspaceMembership.objects.create(
        user=org_owner, workspace=workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
    )
    client.force_login(org_owner)
    response = client.get(reverse("calendar:calendar", kwargs={"workspace_id": workspace.pk}))
    assert response.status_code == 200
    html = response.content.decode()
    assert static("img/mento-social-mark.svg") in html
    assert static("img/mento-social-wordmark-dark.svg") in html
    assert f"{workspace.name} - Mento Social</title>" in html
