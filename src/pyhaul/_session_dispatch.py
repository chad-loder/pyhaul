"""Auto-coerce HTTP client objects into pyhaul transport sessions.

Built-in adapters handle requests, niquests, httpx, urllib3, wreq, and impit
(sync) and niquests, httpx, aiohttp, wreq, and impit (async).  Third-party
packages can register additional adapters via :func:`register_sync_adapter`
and :func:`register_async_adapter` — no monkeypatching required.

Each adapter factory is a callable ``(object) -> T | None``.  The dispatch
walks the factory tuple in registration order; the first non-``None`` result
wins.  Built-in factories use lazy imports so no backend is pulled until a
matching client object actually arrives.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from pyhaul.transport.protocols import AsyncTransportSession, TransportSession

type SyncAdapterFactory = Callable[[object], TransportSession | None]
"""Callable that wraps a raw sync HTTP client, or returns ``None``."""

type AsyncAdapterFactory = Callable[[object], AsyncTransportSession | None]
"""Callable that wraps a raw async HTTP client, or returns ``None``."""


# ---------------------------------------------------------------------------
# Built-in factories (lazy imports — no backend pulled until needed)
# ---------------------------------------------------------------------------


def _try_requests(obj: object) -> TransportSession | None:
    try:
        import requests
    except ImportError:
        return None
    if isinstance(obj, requests.Session):
        from pyhaul.transport.requests_adapter import RequestsAdapter

        return RequestsAdapter(obj)
    return None


def _try_niquests(obj: object) -> TransportSession | None:
    try:
        import niquests
    except ImportError:
        return None
    if isinstance(obj, niquests.Session):
        from pyhaul.transport.niquests_adapter import NiquestsAdapter

        return NiquestsAdapter(obj)
    return None


def _try_httpx(obj: object) -> TransportSession | None:
    try:
        import httpx
    except ImportError:
        return None
    if isinstance(obj, httpx.Client):
        from pyhaul.transport.httpx_adapter import HttpxAdapter

        return HttpxAdapter(obj)
    return None


def _try_urllib3(obj: object) -> TransportSession | None:
    try:
        import urllib3
    except ImportError:
        return None
    if isinstance(obj, urllib3.PoolManager):
        from pyhaul.transport.urllib3_adapter import Urllib3Adapter

        return Urllib3Adapter(obj)
    return None


def _try_async_niquests(obj: object) -> AsyncTransportSession | None:
    try:
        import niquests
    except ImportError:
        return None
    if isinstance(obj, niquests.AsyncSession):
        from pyhaul.transport.niquests_adapter import AsyncNiquestsAdapter

        return AsyncNiquestsAdapter(obj)
    return None


def _try_async_httpx(obj: object) -> AsyncTransportSession | None:
    try:
        import httpx
    except ImportError:
        return None
    if isinstance(obj, httpx.AsyncClient):
        from pyhaul.transport.httpx_adapter import AsyncHttpxAdapter

        return AsyncHttpxAdapter(obj)
    return None


def _try_async_aiohttp(obj: object) -> AsyncTransportSession | None:
    try:
        import aiohttp
    except ImportError:
        return None
    if isinstance(obj, aiohttp.ClientSession):
        from pyhaul.transport.aiohttp_adapter import AsyncAiohttpAdapter

        return AsyncAiohttpAdapter(obj)
    return None


def _try_wreq(obj: object) -> TransportSession | None:
    try:
        import wreq.blocking
    except ImportError:
        return None
    if isinstance(obj, wreq.blocking.Client):
        from pyhaul.transport.wreq_adapter import SyncWreqAdapter

        return SyncWreqAdapter(obj)
    return None


def _try_async_wreq(obj: object) -> AsyncTransportSession | None:
    try:
        import wreq
    except ImportError:
        return None
    if isinstance(obj, wreq.Client):
        from pyhaul.transport.wreq_adapter import AsyncWreqAdapter

        return AsyncWreqAdapter(obj)
    return None


def _try_impit(obj: object) -> TransportSession | None:
    try:
        import impit
    except ImportError:
        return None
    if isinstance(obj, impit.Client):
        from pyhaul.transport.impit_adapter import SyncImpitAdapter

        return SyncImpitAdapter(obj)
    return None


def _try_async_impit(obj: object) -> AsyncTransportSession | None:
    try:
        import impit
    except ImportError:
        return None
    if isinstance(obj, impit.AsyncClient):
        from pyhaul.transport.impit_adapter import AsyncImpitAdapter

        return AsyncImpitAdapter(obj)
    return None


# ---------------------------------------------------------------------------
# Registries (immutable tuples; registration uses copy-on-write under lock)
# ---------------------------------------------------------------------------

_registry_lock = threading.Lock()

_sync_factories: tuple[SyncAdapterFactory, ...] = (
    _try_requests,
    _try_niquests,
    _try_httpx,
    _try_urllib3,
    _try_wreq,
    _try_impit,
)

_async_factories: tuple[AsyncAdapterFactory, ...] = (
    _try_async_niquests,
    _try_async_httpx,
    _try_async_aiohttp,
    _try_async_wreq,
    _try_async_impit,
)


def register_sync_adapter(factory: SyncAdapterFactory) -> None:
    """Append a sync adapter factory.

    *factory* is called with a raw client object and must return a
    :class:`~pyhaul.transport.protocols.TransportSession` or ``None``.
    Factories are tried in registration order; the first non-``None``
    result wins.
    """
    global _sync_factories  # noqa: PLW0603
    with _registry_lock:
        _sync_factories = (*_sync_factories, factory)


def register_async_adapter(factory: AsyncAdapterFactory) -> None:
    """Append an async adapter factory.

    *factory* is called with a raw client object and must return an
    :class:`~pyhaul.transport.protocols.AsyncTransportSession` or ``None``.
    """
    global _async_factories  # noqa: PLW0603
    with _registry_lock:
        _async_factories = (*_async_factories, factory)


# ---------------------------------------------------------------------------
# Public coercion API
# ---------------------------------------------------------------------------


def coerce_sync_session(obj: object) -> TransportSession:
    """Wrap a raw HTTP client as a ``TransportSession``, or pass through."""
    if isinstance(obj, TransportSession):
        return obj
    for factory in _sync_factories:
        result = factory(obj)
        if result is not None:
            return result
    raise TypeError(
        f"No sync adapter for {type(obj).__module__}.{type(obj).__qualname__}. "
        f"Install a pyhaul extra (pyhaul[niquests], pyhaul[requests], "
        f"pyhaul[httpx], pyhaul[urllib3], pyhaul[wreq], pyhaul[impit]) or call register_sync_adapter()."
    )


def coerce_async_session(obj: object) -> AsyncTransportSession:
    """Wrap a raw async HTTP client as an ``AsyncTransportSession``, or pass through."""
    if isinstance(obj, AsyncTransportSession):
        return obj
    for factory in _async_factories:
        result = factory(obj)
        if result is not None:
            return result
    raise TypeError(
        f"No async adapter for {type(obj).__module__}.{type(obj).__qualname__}. "
        f"Install a pyhaul extra (pyhaul[niquests], pyhaul[httpx], pyhaul[aiohttp], pyhaul[wreq], pyhaul[impit]) "
        f"or call register_async_adapter()."
    )
