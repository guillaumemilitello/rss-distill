"""Unit tests for HttpxClient."""

import httpx
import pytest

from rss_distill.adapters.http_httpx import HttpxClient
from rss_distill.ports import HttpError


def test_httpx_304_not_modified() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("If-None-Match") == '"v1"'
        return httpx.Response(304)

    client = HttpxClient(transport=httpx.MockTransport(handler))
    resp = client.get("https://example.com/rss", headers={"If-None-Match": '"v1"'})
    assert resp.status_code == 304
    client.close()


def test_httpx_size_cap_raises_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 100)

    client = HttpxClient(max_bytes=50, transport=httpx.MockTransport(handler))
    with pytest.raises(HttpError, match="exceeds max_bytes"):
        client.get("https://example.com/big")
    client.close()


@pytest.mark.parametrize("bad_url", ["ftp://example.com/a", "file:///etc/passwd", "javascript:x"])
def test_httpx_rejects_non_http_schemes(bad_url: str) -> None:
    client = HttpxClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(HttpError, match="Unsupported URL scheme"):
        client.get(bad_url)
    client.close()


def test_httpx_timeout_raises_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    client = HttpxClient(transport=httpx.MockTransport(handler))
    with pytest.raises(HttpError, match="HTTP request failed"):
        client.get("https://example.com/slow")
    client.close()


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1/admin",
        "http://192.168.1.1/",
        "http://10.0.0.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://100.64.0.1/",
    ],
)
def test_httpx_blocks_private_and_special_ips(blocked_url: str) -> None:
    client = HttpxClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(HttpError, match="Blocked non-public IP address"):
        client.get(blocked_url)
    client.close()


def test_httpx_blocks_resolved_private_ip() -> None:
    client = HttpxClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        resolve_host=lambda _host, _port: ["10.0.0.5"],
    )
    with pytest.raises(HttpError, match="Blocked non-public IP address"):
        client.get("https://rebind.example.com/feed.xml")
    client.close()


def test_httpx_blocks_redirect_to_private_ip() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.com":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/internal"})
        return httpx.Response(200, content=b"should-not-reach")

    client = HttpxClient(
        transport=httpx.MockTransport(handler),
        resolve_host=lambda _host, _port: ["93.184.216.34"],
    )
    with pytest.raises(HttpError, match="Blocked non-public IP address"):
        client.get("https://example.com/start")
    client.close()


def test_httpx_strips_sensitive_headers_on_cross_origin_redirect() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.url.host == "a.example.com":
            return httpx.Response(302, headers={"Location": "https://b.example.com/target"})
        return httpx.Response(200, content=b"ok")

    client = HttpxClient(
        transport=httpx.MockTransport(handler),
        resolve_host=lambda _host, _port: ["93.184.216.34"],
    )
    resp = client.get(
        "https://a.example.com/start",
        headers={"Authorization": "Bearer secret", "X-Custom": "keep"},
    )
    assert resp.status_code == 200
    assert seen_headers[0].get("authorization") == "Bearer secret"
    assert "authorization" not in seen_headers[1]
    assert seen_headers[1].get("x-custom") == "keep"
    client.close()


def test_httpx_blocks_non_standard_port() -> None:
    client = HttpxClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(HttpError, match="Blocked port 8080"):
        client.get("https://example.com:8080/feed.xml")
    client.close()


def test_httpx_streaming_size_cap_aborts_mid_stream() -> None:
    class ChunkedStream(httpx.SyncByteStream):
        def __iter__(self):  # type: ignore[no-untyped-def]
            yield b"a" * 30
            yield b"b" * 30
            yield b"c" * 30

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=ChunkedStream())

    client = HttpxClient(max_bytes=50, transport=httpx.MockTransport(handler))
    with pytest.raises(HttpError, match="exceeds max_bytes"):
        client.get("https://example.com/stream")
    client.close()
