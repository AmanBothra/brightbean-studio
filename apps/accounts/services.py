"""Account setup shared by signup, administrative creation and organization deletion."""

from django.db import transaction
from django.utils import timezone

from .models import User


@transaction.atomic
def provision_organization_and_workspace(user):
    """Create a default Organization, Workspace, and memberships for a new user.

    Skips if the user already belongs to an organization (e.g. invited users).
    Safe to call multiple times - the guard is idempotent.
    """
    from apps.members.models import OrgMembership, WorkspaceMembership
    from apps.organizations.models import Organization
    from apps.workspaces.models import Workspace

    # User creation and organization deletion can both request provisioning.
    # Serialize the membership check even when no membership row exists yet.
    User.objects.select_for_update().only("pk").get(pk=user.pk)
    if OrgMembership.objects.filter(user=user).exists():
        return

    org = Organization.objects.create(
        name="My Organization",
        default_timezone="UTC",
    )

    OrgMembership.objects.create(
        user=user,
        organization=org,
        org_role=OrgMembership.OrgRole.OWNER,
    )

    # Create a default workspace so the user can start immediately
    workspace = Workspace.objects.create(
        organization=org,
        name="My Workspace",
        description="Your default workspace. Rename it anytime.",
    )

    WorkspaceMembership.objects.create(
        user=user,
        workspace=workspace,
        workspace_role=WorkspaceMembership.WorkspaceRole.OWNER,
    )

    # Set as last workspace so dashboard redirects here
    user.last_workspace_id = workspace.id
    user.save(update_fields=["last_workspace_id"])
    return org.pk


def _set_org_timezone_from_browser(user, browser_tz):
    """Update the user's organization timezone from the browser_timezone cookie."""
    from urllib.parse import unquote
    from zoneinfo import available_timezones

    from apps.members.models import OrgMembership

    # Defensive length cap: IANA timezone names are all under 40 chars.
    # Reject anything suspiciously long before decoding/validating.
    if not browser_tz or len(browser_tz) > 64:
        return
    browser_tz = unquote(browser_tz)
    if len(browser_tz) > 64 or browser_tz not in available_timezones():
        return
    membership = OrgMembership.objects.filter(user=user).select_related("organization").first()
    if membership and membership.organization.default_timezone == "UTC":
        membership.organization.default_timezone = browser_tz
        membership.organization.save(update_fields=["default_timezone"])


def _join_invited_org(token, user, default_org_id):
    """Put a just-signed-up user into the org of the invite in their session.

    In invite mode the invite was already accepted while the account was being
    created (``apps.accounts.adapters.create_account_under_invitation``, which
    makes it single-use); otherwise it is accepted here. Either way the default
    "My Organization" that post_save provisioned is then removed. Returns False
    when the invite cannot be used, so the default org stays.
    """
    from apps.members.models import Invitation, OrgMembership
    from apps.members.services import accept_invitation
    from apps.workspaces.models import Workspace

    invitation = Invitation.objects.select_for_update().filter(token=token).first()
    if invitation is None:
        return False
    invited_org_id = invitation.organization_id

    if invitation.accepted_at is None:
        if invitation.is_expired:
            return False
        try:
            # Skip the email-match check: the session token is proof of
            # delivery, and social logins return a provider-controlled email
            # that often differs from the invited address.
            with transaction.atomic():
                accept_invitation(invitation, user, require_email_match=False)
        except ValueError:
            return False  # Invite acceptance failed - keep default org
    elif not OrgMembership.objects.filter(user=user, organization_id=invited_org_id).exists():
        return False  # Accepted by someone else - keep default org

    # Only the organization created for this signup is disposable. A name
    # match alone could also identify an unrelated organization the user owns.
    if default_org_id is None or default_org_id == invited_org_id:
        return True
    membership = (
        OrgMembership.objects.select_related("organization")
        .filter(user=user, organization_id=default_org_id, org_role=OrgMembership.OrgRole.OWNER)
        .first()
    )
    if membership and not membership.organization.memberships.exclude(user=user).exists():
        workspaces = Workspace.objects.filter(organization_id=default_org_id)
        if workspaces.filter(pk=user.last_workspace_id).exists():
            user.last_workspace_id = None
            user.save(update_fields=["last_workspace_id"])
        workspaces.delete()
        membership.organization.delete()
    return True


@transaction.atomic
def complete_signup(user, *, invite_token, browser_timezone, social_login, default_org_id=None):
    """Finish account setup synchronously so the first request sees the right workspace."""
    if invite_token and _join_invited_org(invite_token, user, default_org_id):
        return
    provision_organization_and_workspace(user)
    _set_org_timezone_from_browser(user, browser_timezone)

    # Email signup displays the terms. Social signups use a dedicated page.
    if not social_login:
        user.tos_accepted_at = timezone.now()
        user.save(update_fields=["tos_accepted_at"])
