"""Small async HTTP client for the PrusaLink REST API (Buddy firmware).

Authentication: when a password is set the printer is asked with HTTP Digest
(``httpx.DigestAuth``), otherwise the API key is sent as ``X-Api-Key``. The
secrets never end up in a message: every error text goes through ``sanitize``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx


class PrusaLinkError(RuntimeError):
    """A failed PrusaLink request with a message that is safe to show."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class PrusaLinkClient:
    def __init__(
        self,
        base_url: str,
        *,
        username: str = "maker",
        password: str = "",
        api_key: str = "",
        verify_tls: bool = True,
        timeout: float = 10,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self._username = username
        self._password = password
        self._api_key = api_key
        self._timeout = timeout
        # The printer is a small microcontroller: keep the connection count low.
        self._http = httpx.AsyncClient(
            auth=httpx.DigestAuth(username, password) if password else None,
            headers=self._headers(),
            verify=verify_tls,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=1),
            transport=transport,
        )

    # ------------------------------------------------------------ helpers

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if not self._password and self._api_key:
            headers["X-Api-Key"] = self._api_key
        return headers

    def sanitize(self, text: str) -> str:
        """Remove password and API key from any text before it leaves here."""
        for secret in (self._password, self._api_key):
            if secret:
                text = text.replace(secret, "***")
        return text

    def _transport_error(self, exc: Exception) -> PrusaLinkError:
        if isinstance(exc, httpx.TimeoutException):
            return PrusaLinkError(f"PrusaLink did not answer within {self._timeout:g} s")
        text = str(exc) or exc.__class__.__name__
        if "CERTIFICATE" in text.upper() or "SSL" in text.upper():
            return PrusaLinkError(
                self.sanitize(
                    f"TLS error talking to PrusaLink ({text}); "
                    "check the certificate or switch off TLS verification"
                )
            )
        return PrusaLinkError(
            self.sanitize(f"PrusaLink is not reachable at {self.base_url}: {text}")
        )

    def _status_error(self, status: int) -> PrusaLinkError | None:
        if 300 <= status < 400:
            return PrusaLinkError(
                f"PrusaLink answered with a redirect (HTTP {status}); "
                "check the URL (http vs https)",
                status,
            )
        if status in (401, 403):
            return PrusaLinkError(
                f"PrusaLink rejected the credentials (HTTP {status}): "
                "check username and password (or the API key)",
                status,
            )
        if status == 404:
            return PrusaLinkError("PrusaLink: not found (HTTP 404)", status)
        if status >= 400:
            return PrusaLinkError(f"PrusaLink answered with HTTP {status}", status)
        return None

    # ----------------------------------------------------------- requests

    async def get_json(self, path: str) -> tuple[int, Any]:
        """GET a JSON document. 204 (no content) returns ``(204, None)``."""
        try:
            response = await self._http.get(f"{self.base_url}{path}")
        except httpx.HTTPError as exc:
            raise self._transport_error(exc) from None
        error = self._status_error(response.status_code)
        if error is not None:
            raise error
        if response.status_code == 204 or not response.content:
            return response.status_code, None
        try:
            return response.status_code, response.json()
        except ValueError:
            raise PrusaLinkError(
                "PrusaLink answered with something that is not JSON; "
                "is the URL really a PrusaLink printer?",
                response.status_code,
            ) from None

    async def download(
        self,
        path: str,
        *,
        max_bytes: int,
        timeout: float,
        stop: Callable[[bytearray], bool] | None = None,
    ) -> bytearray | None:
        """Download a file, at most ``max_bytes``.

        ``stop`` is called with the (not copied) buffer received so far after
        each chunk and may end the download early (returns True); it must be
        cheap and must not keep the buffer. Returns None when the file is
        larger than ``max_bytes``.
        """

        async def run() -> bytearray | None:
            buffer = bytearray()
            async with self._http.stream(
                "GET",
                f"{self.base_url}{path}",
                headers={"Accept": "*/*"},
                timeout=httpx.Timeout(self._timeout),
            ) as response:
                error = self._status_error(response.status_code)
                if error is not None:
                    raise error
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    return None
                async for chunk in response.aiter_bytes(64 * 1024):
                    buffer.extend(chunk)
                    if len(buffer) > max_bytes:
                        return None
                    if stop is not None and stop(buffer):
                        break
            return buffer

        try:
            return await asyncio.wait_for(run(), timeout=timeout)
        except asyncio.TimeoutError:
            raise PrusaLinkError(
                f"Downloading {path} from PrusaLink took longer than {timeout:g} s"
            ) from None
        except httpx.HTTPError as exc:
            raise self._transport_error(exc) from None

    async def aclose(self) -> None:
        await self._http.aclose()


def scrub(value: Any, secrets: tuple[str, ...]) -> Any:
    """Copy of a JSON-like value with the secrets blanked (for the debug log)."""
    live = tuple(s for s in secrets if s)
    if not live:
        return value
    try:
        text = json.dumps(value, default=str)
    except (TypeError, ValueError):
        return "<unserializable>"
    for secret in live:
        text = text.replace(secret, "***")
    return json.loads(text)
