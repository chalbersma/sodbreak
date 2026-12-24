"""One small JSON client, shared by both forge implementations.

GitHub and Bitbucket differ in their paths, their payloads, and their field names. They do
not differ in how a JSON call works. So the connection handling, the error mapping, and
the header assembly live here, and each forge module holds only the part that is actually
forge specific.

The client builds its ``httpx.AsyncClient`` lazily. A forge object is built during
configuration, and a client built at that moment would hold a socket pool open for a
process that may never make a call. It also lets a test inject its own client.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from sodbreak.forges.base import ForgeError, raise_for_status

__all__ = ["JsonClient"]


@dataclass(slots=True)
class JsonClient:
    """An async JSON client for one forge API.

    :ivar base_url: The API root, with no trailing slash.
    :ivar headers: Every request carries these. The authorization header belongs here.
    :ivar timeout: Seconds one request may take. A forge that hangs must not hang a cycle.
    :ivar client: An injected client. ``None`` builds one on the first call.
    """

    base_url: str
    headers: dict[str, str] = field(default_factory=dict)
    timeout: float = 30.0
    client: httpx.AsyncClient | None = None

    def ensure_client(self) -> httpx.AsyncClient:
        """Return the HTTP client, building it on the first call.

        :returns: The client.
        """
        if self.client is None:
            self.client = httpx.AsyncClient(
                base_url=self.base_url,
                headers=self.headers,
                timeout=self.timeout,
            )
        return self.client

    async def request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        what: str = "a forge call",
    ) -> dict[str, Any]:
        """Make one JSON call.

        :param method: The HTTP method, such as ``GET`` or ``POST``.
        :param path: The path, relative to :attr:`base_url`.
        :param payload: The JSON body, when the method takes one.
        :param what: What the call was doing. The error message names it.
        :raises ForgeError: The forge refused the call, or the body held no JSON object.
        :returns: The decoded JSON object.
        """
        client = self.ensure_client()
        response = await client.request(method, path, json=payload)
        raise_for_status(response.status_code, response.text, what=what)
        return self.decode(response, what=what)

    @staticmethod
    def decode(response: httpx.Response, *, what: str) -> dict[str, Any]:
        """Read one response body as a JSON object.

        A forge that answers 200 with HTML is a misrouted call or a login page. Either
        way the caller needs a clear message rather than a ``TypeError`` three frames
        later.

        :param response: The response to read.
        :param what: What the call was doing.
        :raises ForgeError: The body is not a JSON object.
        :returns: The decoded object.
        """
        try:
            body = response.json()
        except ValueError as exc:
            raise ForgeError(f"{what} returned a body that is not JSON") from exc
        if not isinstance(body, dict):
            raise ForgeError(f"{what} returned {type(body).__name__}, not a JSON object")
        return body

    async def close(self) -> None:
        """Release the connections, if any were opened."""
        if self.client is not None:
            await self.client.aclose()
            self.client = None
