"""Social connections with the portal's workspace and membership boundary."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_ratelimit.decorators import ratelimit

from apps.common.csp import allow_form_actions
from apps.composer.models import PlatformPost
from apps.social_accounts import views as social
from apps.social_accounts.models import SocialAccount

from .decorators import portal_auth_required


def _workspace(request):
    if not request.portal_can_connect:
        raise PermissionDenied
    workspace = request.portal_workspace
    request.org = workspace.organization
    return workspace


@portal_auth_required
@allow_form_actions("https:")
@require_http_methods(["GET", "POST"])
@ratelimit(key="user", rate="20/m", method="POST", block=True)
def connections(request):
    workspace = _workspace(request)
    configured = social._get_configured_platforms(workspace.organization_id)
    choices = {slug: label for slug, label in social._get_visible_platform_choices() if slug in configured}
    if request.method == "GET":
        accounts = SocialAccount.objects.filter(workspace=workspace).order_by("platform", "account_name")
        return render(
            request, "client_portal/connections.html", dict(workspace=workspace, choices=choices, accounts=accounts)
        )

    platform = request.POST.get("platform", "")
    if platform not in choices:
        raise PermissionDenied
    request.session.pop("oauth_page_select", None)
    request.session.pop(social.OAUTH_SESSION_KEY, None)
    special = {"bluesky": social.start_bluesky, "devto": social.start_devto, "mastodon": social.start_mastodon}
    if platform in special:
        response = special[platform](request, workspace.pk)
    else:
        response = social.start_oauth(request, workspace.pk, platform)
    if social.OAUTH_SESSION_KEY in request.session:
        request.session[social.OAUTH_SESSION_KEY]["portal"] = True
    return response


@portal_auth_required
@require_GET
def portal_callback(request, platform):
    workspace = _workspace(request)
    state = request.session.get(social.OAUTH_SESSION_KEY, {})
    if not state.get("portal") or state.get("workspace_id") != str(workspace.pk):
        raise PermissionDenied
    return social.finish_oauth(request, platform)


@portal_auth_required
@require_http_methods(["GET", "POST"])
def select_account(request):
    _workspace(request)
    return social.pick_accounts(request)


@portal_auth_required
@require_POST
@transaction.atomic
def disconnect(request, account_id):
    workspace = _workspace(request)
    account = get_object_or_404(
        SocialAccount.objects.select_for_update(), pk=account_id, workspace=workspace, portal_connected_by=request.user
    )
    # The staff disconnect flow deletes channel posts. Clients must never
    # remove the team's content through a connection action.
    if PlatformPost.objects.filter(social_account=account).exists():
        messages.error(request, "This channel has posts. Ask the team to disconnect it.")
    elif request.POST.get("confirm") == "yes":
        social.disconnect_account(request, account)
    else:
        messages.error(request, "Confirm the disconnection first.")
    return redirect("client_portal:connections")
