"""Resolve a client address for authentication, throttling and audit records."""

from ipaddress import ip_address

from django.conf import settings
from django.http import HttpRequest


def client_ip(request: HttpRequest) -> str | None:
    remote = request.META.get("REMOTE_ADDR")
    trusted = settings.BB_TRUSTED_PROXIES
    if not remote or remote not in trusted:
        return remote

    # Each proxy appends its peer. Stop at the first untrusted hop from the
    # right, since entries to its left may have been supplied by the client.
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    for value in reversed(forwarded.split(",")):
        try:
            address = str(ip_address(value.strip()))
        except ValueError:
            return remote
        if address not in trusted:
            return address
    return remote
