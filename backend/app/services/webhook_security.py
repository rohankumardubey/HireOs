from __future__ import annotations

import socket
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address
from urllib.parse import urlsplit

import httpcore
import httpx

IPV6_TRANSLATION_NETWORKS = (
    IPv6Network("::/96"),
    IPv6Network("64:ff9b::/96"),
    IPv6Network("64:ff9b:1::/48"),
)


class WebhookDestinationError(ValueError):
    pass


@dataclass(frozen=True)
class ValidatedWebhookDestination:
    url: str
    hostname: str
    addresses: tuple[IPv4Address | IPv6Address, ...]


class WebhookDestinationValidator:
    def validate(self, endpoint_url: str) -> ValidatedWebhookDestination:
        try:
            normalized_url = str(httpx.URL(endpoint_url))
            parsed = urlsplit(normalized_url)
            port = parsed.port
        except (httpx.InvalidURL, ValueError) as exc:
            raise WebhookDestinationError("ATS webhook endpoint URL is invalid.") from exc

        if parsed.scheme.lower() != "https":
            raise WebhookDestinationError("ATS webhook endpoint must use HTTPS.")
        if parsed.username is not None or parsed.password is not None:
            raise WebhookDestinationError("ATS webhook endpoint must not include credentials.")
        if parsed.fragment:
            raise WebhookDestinationError("ATS webhook endpoint must not include a URL fragment.")

        hostname = (parsed.hostname or "").rstrip(".").lower()
        if not hostname:
            raise WebhookDestinationError("ATS webhook endpoint must include a hostname.")
        if "%" in hostname or hostname == "localhost" or hostname.endswith(".localhost"):
            raise WebhookDestinationError("ATS webhook endpoint must resolve to a public network address.")

        addresses = self._resolve_addresses(hostname, port or 443)
        if not addresses or any(not self._is_public(address) for address in addresses):
            raise WebhookDestinationError("ATS webhook endpoint must resolve only to public network addresses.")
        return ValidatedWebhookDestination(
            url=normalized_url,
            hostname=hostname,
            addresses=tuple(sorted(addresses, key=str)),
        )

    def _resolve_addresses(self, hostname: str, port: int) -> set[IPv4Address | IPv6Address]:
        try:
            return {ip_address(hostname)}
        except ValueError:
            pass

        try:
            results = socket.getaddrinfo(
                hostname,
                port,
                family=socket.AF_UNSPEC,
                type=socket.SOCK_STREAM,
                proto=socket.IPPROTO_TCP,
            )
        except socket.gaierror as exc:
            raise WebhookDestinationError("ATS webhook endpoint hostname could not be resolved.") from exc

        addresses: set[IPv4Address | IPv6Address] = set()
        for _family, _type, _proto, _canonical_name, socket_address in results:
            try:
                addresses.add(ip_address(socket_address[0]))
            except ValueError as exc:
                raise WebhookDestinationError("ATS webhook endpoint resolved to an invalid network address.") from exc
        return addresses

    @staticmethod
    def _is_public(address: IPv4Address | IPv6Address) -> bool:
        if isinstance(address, IPv6Address):
            if address.ipv4_mapped:
                return address.ipv4_mapped.is_global
            if address.sixtofour or address.teredo:
                return False
            if any(address in network for network in IPV6_TRANSLATION_NETWORKS):
                return False
        return address.is_global


class PinnedNetworkBackend(httpcore.NetworkBackend):
    def __init__(self, destination: ValidatedWebhookDestination) -> None:
        self._hostname = destination.hostname
        self._addresses = destination.addresses
        self._backend = httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.NetworkStream:
        if host.rstrip(".").lower() != self._hostname:
            raise httpcore.ConnectError("Webhook transport blocked an unexpected hostname.")

        last_error: httpcore.ConnectError | httpcore.ConnectTimeout | None = None
        for address in self._addresses:
            try:
                return self._backend.connect_tcp(
                    str(address),
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc

        if last_error is not None:
            raise last_error
        raise httpcore.ConnectError("Webhook destination has no approved network addresses.")

    def connect_unix_socket(self, path: str, timeout: float | None = None, socket_options=None) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("Webhook transport does not permit Unix socket connections.")


class PinnedWebhookTransport(httpx.HTTPTransport):
    def __init__(self, destination: ValidatedWebhookDestination) -> None:
        super().__init__(trust_env=False)
        self._pool.close()
        # Preserve the original URL hostname for Host/SNI while connecting only to validated IPs.
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=True, trust_env=False),
            network_backend=PinnedNetworkBackend(destination),
        )
