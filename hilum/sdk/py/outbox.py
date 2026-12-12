"""HTTP transport for the standalone Hilum v1.2 tumor-board outbox."""
from pathlib import Path
from typing import Any

import httpx

from hilum_core.jcs import canonicalize, loads_strict
from hilum_core.outbox import OpaqueOutbox, RelayTransportError

from .client import HilumClient


class HilumOutboxTransport:
    """Use the supplied client's relay connection and authentication."""

    def __init__(self, client: HilumClient | httpx.AsyncClient):
        # HilumClient owns the authenticated HTTP session. The outbox supplies
        # the complete v1.2 wire bytes and manages its own sequences.
        self._http = client._http if isinstance(client, HilumClient) else client

    async def request(
        self, method: str, path: str, *, payload: dict[str, Any] | None = None
    ) -> Any:
        options = {} if payload is None else {
            "content": canonicalize(payload),
            "headers": {"Content-Type": "application/json"},
        }
        try:
            response = await self._http.request(method, path, follow_redirects=False, **options)
        except httpx.RequestError as exc:
            raise RelayTransportError() from exc
        if response.is_success:
            try:
                return loads_strict(response.content)
            except (ValueError, RecursionError) as exc:
                raise RelayTransportError() from exc

        code = None
        if response.status_code == 409:
            try:
                code = response.json()["error"]["code"]
            except (ValueError, KeyError, TypeError):
                code = None
        raise RelayTransportError(response.status_code, code)


class HilumOutboxClient(OpaqueOutbox):
    """An opaque outbox backed by a caller-owned async relay session."""

    def __init__(
        self, db_path: str | Path, *, client: HilumClient | httpx.AsyncClient,
        participant_id: str, private_jwk: dict, authn: dict,
        max_auth_retries: int = 5,
    ):
        super().__init__(
            db_path, participant_id=participant_id, private_jwk=private_jwk,
            authn=authn, transport=HilumOutboxTransport(client),
            max_auth_retries=max_auth_retries,
        )
