"""Contract tests for the HttpClient port."""

from collections.abc import Iterator

import httpx
import pytest

from rss_distill.adapters.http_httpx import HttpxClient
from rss_distill.domain import HttpResponse
from rss_distill.ports import HttpClient, HttpError
from tests.fakes import FakeHttpClient


class HttpClientContract:
    """Base contract every HttpClient implementation must satisfy."""

    @pytest.fixture
    def http_client(self) -> HttpClient:
        raise NotImplementedError

    def test_get_returns_http_response(self, http_client: HttpClient) -> None:
        resp = http_client.get("https://example.com/feed.xml")
        assert isinstance(resp, HttpResponse)
        assert resp.status_code == 200

    def test_missing_or_error_raises_http_error(self, http_client: HttpClient) -> None:
        with pytest.raises(HttpError):
            http_client.get("https://example.com/missing")


class TestFakeHttpClient(HttpClientContract):
    @pytest.fixture
    def http_client(self) -> HttpClient:
        return FakeHttpClient(
            {
                "https://example.com/feed.xml": HttpResponse(
                    status_code=200,
                    headers={"content-type": "application/xml"},
                    body=b"<rss></rss>",
                    final_url="https://example.com/feed.xml",
                )
            }
        )


class TestHttpxClient(HttpClientContract):
    @pytest.fixture
    def http_client(self) -> Iterator[HttpClient]:
        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == "https://example.com/feed.xml":
                return httpx.Response(200, content=b"<rss></rss>")
            raise httpx.ConnectError("Not found")

        client = HttpxClient(transport=httpx.MockTransport(handler))
        yield client
        client.close()
