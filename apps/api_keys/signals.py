"""Keep the verification cache in sync with API keys and their account allowlists."""

from django.db.models.signals import m2m_changed, post_save, pre_delete
from django.dispatch import receiver

from .models import ApiKey
from .services import invalidate_api_key_cache


@receiver(post_save, sender=ApiKey, dispatch_uid="api_keys.saved")
@receiver(pre_delete, sender=ApiKey, dispatch_uid="api_keys.deleted")
def invalidate_key(sender, instance, **kwargs):
    invalidate_api_key_cache(instance)


@receiver(m2m_changed, sender=ApiKey.social_accounts.through, dispatch_uid="api_keys.allowlist")
def invalidate_allowlist(sender, instance, action, reverse, pk_set, using, **kwargs):
    if not reverse:
        if action in {"post_add", "post_remove", "post_clear"}:
            invalidate_api_key_cache(instance)
        return

    # Reverse clear has no pk_set. Capture the affected keys while the
    # relation exists. Reverse remove provides the original IDs in pk_set.
    if action == "pre_clear":
        instance._apikeys_pre_clear_snapshot = list(instance.api_keys.using(using).only("lookup_prefix"))
    elif action == "post_clear":
        for key in instance.__dict__.pop("_apikeys_pre_clear_snapshot", []):
            invalidate_api_key_cache(key)
    elif action in {"post_add", "post_remove"} and pk_set:
        for key in ApiKey.objects.using(using).filter(pk__in=pk_set).only("lookup_prefix"):
            invalidate_api_key_cache(key)


@receiver(pre_delete, sender="social_accounts.SocialAccount", dispatch_uid="api_keys.account_deleted")
def invalidate_deleted_account(sender, instance, using, **kwargs):
    # A cascading delete removes the join rows without sending m2m_changed.
    for key in instance.api_keys.using(using).only("lookup_prefix"):
        invalidate_api_key_cache(key)
