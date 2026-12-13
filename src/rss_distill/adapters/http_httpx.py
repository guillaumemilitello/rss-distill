"""HttpxClient adapter implementing the HttpClient port."""

import ipaddress
import socket
from collections.abc import Callable
from urllib.parse import urljoin, urlparse

import httpx

from rss_distill.domain import HttpResponse
from rss_distill.ports import HttpError

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


def _is_public_ip(ip_str: str) -> bool:
    """Return True iff ip_str is a publicly routable IP address."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NETWORK:
        return False
    return bool(
        addr.is_global
        and not (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        )
    )


class HttpxClient:
    """HttpClient implementation backed by httpx.Client."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 15.0,
        max_bytes: int = 5 * 1024 * 1024,
        max_redirects: int = 5,
        user_agent: str = "rss-distill/0.1",
        transport: httpx.BaseTransport | None = None,
        allow_private_ips: bool = False,
        allowed_ports: frozenset[int] = frozenset({80, 443}),
        resolve_host: Callable[[str, int], list[str]] | None = None,
    ) -> None:
        self._max_bytes = max_bytes
        self._max_redirects = max_redirects
        self._allow_private_ips = allow_private_ips
        self._allowed_ports = allowed_ports
        self._resolve_host = resolve_host
        self._transport_is_custom = transport is not None
        self._client = httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
            headers={"User-Agent": user_agent},
            transport=transport,
        )

    def close(self) -> None:
        """Close the underlying httpx client."""
        self._client.close()

    def _validate_url_and_ips(self, url: str) -> None:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise HttpError(f"Unsupported URL scheme '{scheme}' for {url}")
        hostname = parsed.hostname
        if not hostname:
            raise HttpError(f"Missing hostname for {url}")

        try:
            explicit_port = parsed.port
        except ValueError as exc:
            raise HttpError(f"Invalid port in URL {url}: {exc}") from exc
        port = explicit_port or (443 if scheme == "https" else 80)

        if not self._allow_private_ips and port not in self._allowed_ports:
            raise HttpError(f"Blocked port {port} for {url}")

        try:
            ipaddress.ip_address(hostname)
            is_ip_literal = True
        except ValueError:
            is_ip_literal = False

        if is_ip_literal:
            if not self._allow_private_ips and not _is_public_ip(hostname):
                raise HttpError(f"Blocked non-public IP address '{hostname}' for {url}")
            return

        if self._allow_private_ips:
            return

        if self._resolve_host is not None:
            ips = self._resolve_host(hostname, port)
            if not ips:
                raise HttpError(f"DNS resolution returned no addresses for {hostname}")
        elif not self._transport_is_custom:
            try:
                infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
            except OSError as exc:
                raise HttpError(f"DNS resolution failed for {hostname}: {exc}") from exc
            ips = [str(info[4][0]) for info in infos if info[4]]
            if not ips:
                raise HttpError(f"DNS resolution returned no addresses for {hostname}")
        else:
            ips = []

        for ip in ips:
            if not _is_public_ip(ip):
                raise HttpError(f"Blocked non-public IP address '{ip}' for {url}")

    def get(self, url: str, headers: dict[str, str] | None = None) -> HttpResponse:
        """Perform an HTTP GET request enforcing scheme, SSRF, redirect, and size caps."""
        current_url = url
        req_headers = dict(headers) if headers else {}

        for _hop in range(self._max_redirects + 1):
            self._validate_url_and_ips(current_url)
            try:
                with self._client.stream("GET", current_url, headers=req_headers) as resp:
                    if not self._allow_private_ips:
                        stream = resp.extensions.get("network_stream")
                        if stream is not None and hasattr(stream, "get_extra_info"):
                            server_addr = stream.get_extra_info("server_addr")
                            if (
                                isinstance(server_addr, tuple)
                                and server_addr
                                and isinstance(server_addr[0], str)
                                and not _is_public_ip(server_addr[0])
                            ):
                                raise HttpError(
                                    f"Blocked non-public peer IP '{server_addr[0]}' "
                                    f"for {current_url}"
                                )

                    if resp.status_code in _REDIRECT_STATUSES and (
                        location := resp.headers.get("location")
                    ):
                        if _hop >= self._max_redirects:
                            raise HttpError(f"Too many redirects for {url}")
                        next_url = urljoin(current_url, location)
                        cur_parsed = urlparse(current_url)
                        next_parsed = urlparse(next_url)
                        if (cur_parsed.scheme.lower(), cur_parsed.netloc.lower()) != (
                            next_parsed.scheme.lower(),
                            next_parsed.netloc.lower(),
                        ):
                            for key in list(req_headers):
                                if key.lower() in _SENSITIVE_REDIRECT_HEADERS:
                                    del req_headers[key]
                        current_url = next_url
                        continue

                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_bytes(65536):
                        total += len(chunk)
                        if total > self._max_bytes:
                            raise HttpError(
                                f"Response body ({total} bytes) exceeds max_bytes "
                                f"({self._max_bytes}) for {current_url}"
                            )
                        chunks.append(chunk)
                    return HttpResponse(
                        status_code=resp.status_code,
                        headers={k.lower(): v for k, v in resp.headers.items()},
                        body=b"".join(chunks),
                        final_url=str(resp.url),
                    )
            except httpx.HTTPError as exc:
                raise HttpError(f"HTTP request failed for {current_url}: {exc}") from exc

        raise HttpError(f"Too many redirects for {url}")
