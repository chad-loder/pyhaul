"""Sync remote metadata probe (HEAD + optional ranged GET)."""

from __future__ import annotations

from collections.abc import Mapping

from pyhaul._probe_common import run_probe_sync
from pyhaul._session_dispatch import coerce_sync_session
from pyhaul._types import ProbeResult
from pyhaul.transport.types import TransportRequestOptions


def probe(
    url: str,
    client: object,
    *,
    headers: Mapping[str, str] | None = None,
    options: TransportRequestOptions | None = None,
) -> ProbeResult:
    """Look up the size, name and type of a remote file without downloading it.

    You don't need this before :func:`~pyhaul.engine.haul`, which never
    probes and gets the size from its own response.

    Sends ``HEAD``, then usually ``GET`` with ``Range: bytes=0-0``, because
    servers often answer ``HEAD`` incompletely or not at all.  The body is
    never downloaded, even if the server ignores ``Range``.

    *client* and *headers* work as in :func:`~pyhaul.engine.haul`.  *options*
    can override the client's timeout and redirect settings for these
    requests.  ``verify`` works with requests and niquests; aiohttp supports
    only ``False``, and httpx, urllib3, wreq and impit ignore it.

    Raises :class:`~pyhaul.UnexpectedStatusError` if the server doesn't
    offer the file, including for a redirect that the client doesn't follow.
    All errors from the HTTP library propagate unwrapped, including
    connection errors.
    """
    transport = coerce_sync_session(client)
    return run_probe_sync(transport, url, headers=headers, options=options)


__all__ = ["probe"]
