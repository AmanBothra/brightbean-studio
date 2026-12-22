"""Portal authentication decorator."""

import functools

from django.contrib.auth import logout
from django.shortcuts import redirect

from .services import client_membership


def portal_auth_required(view_func):
    """Decorator that enforces portal session authentication.

    Checks that the user is authenticated, has an active portal session,
    and resolves the portal workspace onto the request.
    """

    @functools.wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("client_portal:magic_link_expired")

        if not request.session.get("is_portal_session"):
            return redirect("client_portal:magic_link_expired")

        workspace_id = request.session.get("portal_workspace_id")
        if not workspace_id:
            return redirect("client_portal:magic_link_expired")

        membership = client_membership(request.user, workspace_id)
        if not membership:
            logout(request)
            return redirect("client_portal:magic_link_expired")

        request.portal_workspace = membership.workspace
        request.portal_membership = membership

        # Portal-only capabilities never grant access to the staff endpoints.
        # Custom roles continue to respect their explicit permission switches.
        permissions = membership.effective_permissions
        request.portal_can_upload = not membership.custom_role_id or permissions.get("upload_media", False)
        request.portal_can_connect = not membership.custom_role_id or permissions.get("manage_social_accounts", False)
        request.portal_can_analyze = permissions.get("view_analytics", False)
        return view_func(request, *args, **kwargs)

    return _wrapped
