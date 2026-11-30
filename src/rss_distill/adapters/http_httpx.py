"""HttpxClient adapter implementing the HttpClient port."""

from urllib.parse import urlparse

import httpx

from rss_distill.domain import HttpResponse
from rss_distill.ports import HttpError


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
    ) -> None:
        self._max_bytes = max_bytes
        self._client = httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=True,
            max_redirects=max_redirects,
            headers={"User-Agent": user_agent},
            transport=transport,
        )

    def close(self) -> None:
        """Close the underlying httpx client."""
        self._client.close()

    def get(self, url: str, headers: dict[str, str] | None = None) -> HttpResponse:
        """Perform an HTTP GET request enforcing scheme, timeout, and size cap."""
        scheme = urlparse(url).scheme.lower()
        if scheme not in {"http", "https"}:
            raise HttpError(f"Unsupported URL scheme '{scheme}' for {url}")
        try:
            resp = self._client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise HttpError(f"HTTP request failed for {url}: {exc}") from exc

        body = resp.content
        if len(body) > self._max_bytes:
            raise HttpError(
                f"Response body ({len(body)} bytes) exceeds max_bytes ({self._max_bytes}) for {url}"
            )
        return HttpResponse(
            status_code=resp.status_code,
            headers={k.lower(): v for k, v in resp.headers.items()},
            body=body,
            final_url=str(resp.url),
        )
