"""Shared helpers for HTTP transport adapters (header strings, request kwargs, TLS errors)."""

from __future__ import annotations

import ssl
from collections.abc import Iterable, Iterator
from typing import Any, TypedDict

from pyhaul.transport.types import TransportRequestOptions


def header_value_to_str(value: object, default: str = "") -> str:
    """Coerce a header value to ``str``, returning *default* for ``None``."""
    if value is None:
        return default
    if isinstance(value, bytes):
        return value.decode("latin-1")
    return str(value)


def transport_header_pairs(
    items: Iterable[tuple[object, object]],
) -> list[tuple[str, str]]:
    """Convert raw header pairs to ``(str, str)`` tuples."""
    return [(str(k), header_value_to_str(v).strip()) for k, v in items]


def find_ssl_error(exc: object) -> ssl.SSLError | None:
    """Return the :class:`ssl.SSLError` that an HTTP library wrapped in *exc*, if any.

    :class:`ssl.SSLEOFError` means that the connection closed during the handshake.
    """
    while isinstance(exc, BaseException):
        if isinstance(exc, ssl.SSLError):
            return exc
        # httpx sets the cause, urllib3's MaxRetryError has a reason, and
        # requests and urllib3's SSLError hold the original in args.
        exc = exc.__cause__ or getattr(exc, "reason", None) or next(iter(exc.args), None)
    return None


def iter_urllib3_body(resp: Any, chunk_size: int) -> Iterator[bytes]:
    """Yield the raw body of a urllib3 response, at most *chunk_size* bytes at a time.

    ``stream()`` is faster than ``read1()``, but it loses a partial chunk if the connection
    fails. Reading the first *chunk_size* bytes with ``read1()`` means that every connection
    makes progress. urllib3 before 2.2 has no ``read1()``.
    """
    if hasattr(resp, "read1"):
        received = 0
        # The two methods track chunked encoding separately, so they can't be mixed there.
        while resp.chunked or received < chunk_size:
            if resp.closed:
                return
            if data := resp.read1(chunk_size, decode_content=False):
                received += len(data)
                yield data
    yield from resp.stream(chunk_size, decode_content=False)


class _RequestsLikeRequestKwargs(TypedDict, total=False):
    timeout: float | tuple[float, float]
    verify: bool
    allow_redirects: bool


def request_options_to_requests_like_kwargs(
    options: TransportRequestOptions | None,
) -> _RequestsLikeRequestKwargs:
    """Translate :class:`TransportRequestOptions` to requests/niquests kwargs."""
    if options is None:
        return {}
    kw: _RequestsLikeRequestKwargs = {}
    if options.timeout is not None:
        kw["timeout"] = options.timeout
    if options.verify is not None:
        kw["verify"] = options.verify
    if options.allow_redirects is not None:
        kw["allow_redirects"] = options.allow_redirects
    return kw
