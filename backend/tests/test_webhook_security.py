from __future__ import annotations

import socket

import httpcore
import pytest

import app.services.webhook_security as webhook_security
from app.services.webhook_security import (
    PinnedNetworkBackend,
    WebhookDestinationError,
    WebhookDestinationValidator,
)


@pytest.mark.parametrize(
    "endpoint_url",
    [
        "http://93.184.216.34/webhook",
        "https://user:secret@93.184.216.34/webhook",
        "https://93.184.216.34/webhook#fragment",
        "https://localhost/webhook",
        "https://service.localhost/webhook",
        "https://127.0.0.1/webhook",
        "https://10.0.0.10/webhook",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/webhook",
        "https://[fe80::1]/webhook",
        "https://[::ffff:127.0.0.1]/webhook",
        "https://[::169.254.169.254]/webhook",
        "https://[64:ff9b::169.254.169.254]/webhook",
        "https://[64:ff9b:1::a9fe:a9fe]/webhook",
        "https://[2002:a9fe:a9fe::]/webhook",
        "https://[2001:0000:4136:e378:8000:63bf:3fff:fdd2]/webhook",
    ],
)
def test_rejects_unsafe_webhook_destinations(endpoint_url: str) -> None:
    with pytest.raises(WebhookDestinationError):
        WebhookDestinationValidator().validate(endpoint_url)


def test_accepts_hostname_when_every_resolved_address_is_public(monkeypatch) -> None:
    monkeypatch.setattr(
        webhook_security.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2606:2800:220:1:248:1893:25c8:1946", 443, 0, 0)),
        ],
    )

    endpoint_url = "https://ats.example.com/webhooks/hireos"

    destination = WebhookDestinationValidator().validate(endpoint_url)

    assert destination.url == endpoint_url
    assert destination.hostname == "ats.example.com"
    assert {str(address) for address in destination.addresses} == {
        "93.184.216.34",
        "2606:2800:220:1:248:1893:25c8:1946",
    }


def test_rejects_hostname_when_any_resolved_address_is_private(monkeypatch) -> None:
    monkeypatch.setattr(
        webhook_security.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.8", 443)),
        ],
    )

    with pytest.raises(WebhookDestinationError, match="only to public"):
        WebhookDestinationValidator().validate("https://ats.example.com/webhooks/hireos")


def test_rejects_unresolvable_hostname(monkeypatch) -> None:
    def fail_resolution(*_args, **_kwargs):
        raise socket.gaierror("not found")

    monkeypatch.setattr(webhook_security.socket, "getaddrinfo", fail_resolution)

    with pytest.raises(WebhookDestinationError, match="could not be resolved"):
        WebhookDestinationValidator().validate("https://missing.example/webhook")


def test_rejects_url_that_http_client_cannot_parse(monkeypatch) -> None:
    monkeypatch.setattr(
        WebhookDestinationValidator,
        "_resolve_addresses",
        lambda _self, _hostname, _port: {webhook_security.ip_address("93.184.216.34")},
    )

    with pytest.raises(WebhookDestinationError, match="URL is invalid"):
        WebhookDestinationValidator().validate("https://ats.example.com/webhook\tinjected")


def test_pinned_network_backend_connects_to_validated_address(monkeypatch) -> None:
    destination = WebhookDestinationValidator().validate("https://93.184.216.34/webhook")
    backend = PinnedNetworkBackend(destination)
    connected_hosts: list[str] = []
    stream = object()

    def connect_tcp(host: str, *_args, **_kwargs):
        connected_hosts.append(host)
        return stream

    monkeypatch.setattr(backend._backend, "connect_tcp", connect_tcp)

    assert backend.connect_tcp("93.184.216.34", 443) is stream
    assert connected_hosts == ["93.184.216.34"]


def test_pinned_network_backend_rejects_unexpected_hostname() -> None:
    destination = WebhookDestinationValidator().validate("https://93.184.216.34/webhook")

    with pytest.raises(httpcore.ConnectError, match="unexpected hostname"):
        PinnedNetworkBackend(destination).connect_tcp("127.0.0.1", 443)
