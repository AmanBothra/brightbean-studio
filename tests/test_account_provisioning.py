"""Database setup is synchronous, idempotent and scoped to the signing-up account."""

from datetime import timedelta

import pytest
from allauth.account.signals import user_signed_up
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.services import provision_organization_and_workspace
from apps.members.models import Invitation, OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


def test_provision_once_across_signup_and_resaves(rf):
    user = User.objects.create_user(email="owner@example.org")
    workspace = Workspace.objects.get(pk=user.last_workspace_id)
    request = rf.post("/")
    request.session = {}
    request.COOKIES["browser_timezone"] = "Asia%2FKolkata"
    user_signed_up.send(sender=User, request=request, user=user)
    user.save()
    provision_organization_and_workspace(user)
    assert user.org_memberships.get().org_role == OrgMembership.OrgRole.OWNER
    assert user.workspace_memberships.get().workspace_role == WorkspaceMembership.WorkspaceRole.OWNER
    assert user.last_workspace_id == workspace.pk
    assert workspace.organization.default_timezone == "Asia/Kolkata"
    assert user.tos_accepted_at is not None


def test_fixture_load_skips_provisioning():
    user = User(email="fixture@example.org")
    user.created_at = user.updated_at = timezone.now()
    user.save_base(raw=True)
    assert not user.org_memberships.exists()


def test_provisioning_failure_rolls_back_the_whole_setup(monkeypatch):
    user = User(email="unprovisioned@example.org")
    user.created_at = user.updated_at = timezone.now()
    user.save_base(raw=True)

    def fail(**kwargs):
        raise RuntimeError("workspace failed")

    monkeypatch.setattr(WorkspaceMembership.objects, "create", fail)
    before = Organization.objects.count()
    with pytest.raises(RuntimeError, match="workspace failed"):
        provision_organization_and_workspace(user)
    assert Organization.objects.count() == before
    assert not user.org_memberships.exists()


def test_invite_cleanup_keeps_unrelated_organizations(rf):
    user = User.objects.create_user(email="invited@example.org")
    original_org_id = user.org_memberships.get().organization_id
    other = Organization.objects.create(name="My Organization")
    OrgMembership.objects.create(user=user, organization=other, org_role=OrgMembership.OrgRole.OWNER)
    invitation = Invitation.objects.create(
        organization=Organization.objects.create(name="Inviting org"),
        email=user.email,
        expires_at=timezone.now() + timedelta(days=1),
    )
    request = rf.post("/")
    request.session = {"pending_invite_token": invitation.token}
    user_signed_up.send(sender=User, request=request, user=user)
    assert "pending_invite_token" not in request.session
    assert set(user.org_memberships.values_list("organization_id", flat=True)) == {invitation.organization_id, other.pk}
    assert not Organization.objects.filter(pk=original_org_id).exists()
    user.refresh_from_db()
    assert user.last_workspace_id is None
