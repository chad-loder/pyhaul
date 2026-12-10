"""Transport-layer value types (headers, per-request options).

Adapters normalize client-specific representations into these types for the
download engine.
"""

from __future__ import annotations

from dataclasses import dataclass

from pyhaul.transport._headers import TransportHeaders

__all__ = ["TransportHeaders", "TransportRequestOptions"]


@dataclass(frozen=True, slots=True, kw_only=True)
class TransportRequestOptions:
    """Per-request settings that adapters pass to the HTTP client.

    ``None`` means "use the client's default".  ``verify`` works with requests
    and niquests; aiohttp supports only ``False``, and httpx, urllib3, wreq and
    impit ignore it.
    """

    timeout: float | tuple[float, float] | None = None
    verify: bool | None = None
    allow_redirects: bool | None = None
