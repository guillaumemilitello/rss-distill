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
