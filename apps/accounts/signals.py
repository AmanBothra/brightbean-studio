"""Translate Django and allauth events into account service calls."""

from allauth.account.signals import user_signed_up
from django.db.models.signals import post_save
from django.dispatch import receiver

from . import services


@receiver(post_save, sender="accounts.User", dispatch_uid="accounts.provision_user")
def create_organization_on_user_create(sender, instance, created, raw=False, **kwargs):
    if created and not raw:
        # allauth sends user_signed_up with this same instance.
        instance._signup_default_org_id = services.provision_organization_and_workspace(instance)


@receiver(user_signed_up, dispatch_uid="accounts.complete_signup")
def create_organization_on_signup(sender, request, user, **kwargs):
    services.complete_signup(
        user,
        invite_token=request.session.pop("pending_invite_token", None),
        browser_timezone=request.COOKIES.get("browser_timezone", ""),
        default_org_id=getattr(user, "_signup_default_org_id", None),
        social_login=bool(kwargs.get("sociallogin")),
    )
