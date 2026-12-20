"""Security settings shared by Django views and the native OAuth server."""

import re

import pytest

from apps.common.client_ip import client_ip


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["/accounts/signup/", "/api/v1/docs"])
def test_nonce_matches_each_response_and_changes_on_reload(client, path):
    nonces = set()
    for _ in range(2):
        response = client.get(path)
        assert response.status_code == 200
        assert response["X-Frame-Options"] == "DENY"
        policy = response["Content-Security-Policy"]
        assert "object-src 'none'" in policy
        assert "frame-ancestors 'none'" in policy
        scripts = re.findall(r'<script[^>]* nonce="([^"]*)"', response.content.decode())
        assert scripts and all(nonce and f"'nonce-{nonce}'" in policy for nonce in scripts)
        nonces.update(scripts)
    assert len(nonces) == 2


@pytest.mark.parametrize(
    ("peer", "forwarded", "expected"),
    [
        ("192.0.2.51", "192.0.2.99", "192.0.2.51"),
        ("10.0.0.1", "192.0.2.99, 192.0.2.51, 10.0.0.2", "192.0.2.51"),
        ("10.0.0.1", "bad", "10.0.0.1"),
    ],
)
def test_only_trusted_proxy_hops_affect_client_ip(settings, rf, peer, forwarded, expected):
    settings.BB_TRUSTED_PROXIES = ("10.0.0.1", "10.0.0.2")
    assert client_ip(rf.get("/", REMOTE_ADDR=peer, HTTP_X_FORWARDED_FOR=forwarded)) == expected
