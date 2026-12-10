"""impit-backed transport adapters, sync and async.

Wraps :class:`impit.Client` and :class:`impit.AsyncClient` (Python bindings
around Apify's Rust ``impit`` library: reqwest with browser TLS and HTTP/2
fingerprint impersonation, optional HTTP/3).

:class:`SyncImpitAdapter` implements
:class:`pyhaul.transport.protocols.TransportSession` and
:class:`AsyncImpitAdapter` implements
:class:`pyhaul.transport.protocols.AsyncTransportSession`.

**Raw bytes.** impit clients always decompress gzip, brotli, deflate, and
zstd bodies and keep the original ``Content-Encoding`` and
``Content-Length`` headers. A decoded body does not match its headers or
``Range`` offsets, so ``stream_get`` raises
:exc:`~pyhaul.transport.errors.TransportUnsupportedError` for any 2xx
response whose ``Content-Encoding`` is not ``identity``. pyhaul sends
``Accept-Encoding: identity``, so only servers that ignore it hit this.

**Timeouts.** impit timeouts cover the whole request, body included, and
the client default is 30 seconds. Build the client with ``timeout=None``
for large downloads. A scalar request timeout passes through as impit's
whole-request timeout; a ``(connect, read)`` tuple has no impit
equivalent and is not passed, so the client timeout applies.

**Settings on the client.** TLS verification, proxies, and impersonation
are set when the impit client is built; ``TransportRequestOptions.verify``
is not passed per request.

**Older impit releases.** The adapters inspect the client rather than the
version number:

- ``stream()`` without a ``follow_redirects`` parameter (impit < 0.15.3):
  ``allow_redirects`` is not passed and the client's redirect setting
  applies; a redirect to an unsupported scheme raises a generic
  ``impit.HTTPError``.
- ``Response.headers`` without ``raw`` (impit < 0.13.2) is a plain dict,
  so a repeated header keeps one value.
- impit < 0.13 ends a body iterator silently when the connection drops.
  The engine still detects the short body when the length is known; a
  ``200`` without ``Content-Length`` cannot be checked.

impit < 0.12 drops ``Content-Encoding`` from a body it decoded, which hides
the decoding from the raw-bytes check; 0.12 is the minimum.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import AsyncGenerator, AsyncIterator, Generator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from typing import TypedDict

import impit

from pyhaul._types import Url
from pyhaul.transport._http_common import transport_header_pairs
from pyhaul.transport.errors import (
    TransportConnectionError,
    TransportError,
    TransportHTTPError,
    TransportTLSError,
    TransportUnsupportedError,
)
from pyhaul.transport.protocols import AsyncTransportResponse, TransportResponse
from pyhaul.transport.types import TransportHeaders, TransportRequestOptions

_HTTP_OK_MIN = 200
_HTTP_OK_MAX = 300
_HTTP_ERROR_MIN = 400
_HTTP_ERROR_MAX = 600

_CONN_ERRORS = (
    impit.RemoteProtocolError,
    impit.NetworkError,
    impit.ProxyError,
    impit.TimeoutException,
    impit.ProtocolError,
    impit.DecodingError,
)
_UNSUPPORTED_ERRORS = (impit.UnsupportedProtocol, impit.InvalidURL)
# impit has no TLS exception class: handshake and certificate failures arrive
# as ConnectError whose message is the Debug dump of the rustls error.
_TLS_MESSAGE = re.compile(
    r"InvalidCertificate|NoCertificatesPresented|UnsupportedNameType|AlertReceived"
    r"|PeerIncompatible|PeerMisbehaved|HandshakeFailure|InvalidEncryptedClientHello"
    r"|InvalidMessage|InappropriateMessage|InappropriateHandshakeMessage|DecryptError"
)


def headers_from_impit_response(resp: impit.Response) -> TransportHeaders:
    """Build :class:`TransportHeaders` from an impit response (multi-value safe).

    ``Headers.raw`` keeps wire order and repeated headers as separate
    ``bytes`` pairs; names and values decode as ``latin-1``. Without
    ``raw``, ``headers`` is a ``dict`` of ``latin-1`` strings.
    """
    raw = getattr(resp.headers, "raw", None)
    if raw is None:
        pairs = list(resp.headers.items())
    else:
        pairs = [(name.decode("latin-1"), value.decode("latin-1")) for name, value in raw]
    return TransportHeaders.from_pairs(transport_header_pairs(pairs))


def _stream_accepts_follow_redirects(client: impit.Client | impit.AsyncClient) -> bool:
    """Whether ``client.stream`` takes a per-request ``follow_redirects`` argument."""
    try:
        params = inspect.signature(client.stream).parameters
    except (TypeError, ValueError):
        return False
    return "follow_redirects" in params or any(p.kind is p.VAR_KEYWORD for p in params.values())


def _translate_error(exc: Exception) -> TransportError:
    """Map an ``impit`` exception to the corresponding pyhaul transport error.

    ``LocalProtocolError`` is checked before its ``ProtocolError`` parent:
    it is a malformed request, not a connection failure.
    """
    if isinstance(exc, impit.ConnectError) and _TLS_MESSAGE.search(str(exc)):
        return TransportTLSError(str(exc))
    if isinstance(exc, impit.LocalProtocolError):
        return TransportError(f"local HTTP protocol error: {exc}")
    if isinstance(exc, _UNSUPPORTED_ERRORS):
        return TransportUnsupportedError(str(exc))
    if isinstance(exc, _CONN_ERRORS):
        return TransportConnectionError(str(exc))
    return TransportError(str(exc))


_MAPPED_ERRORS = (impit.HTTPError, impit.InvalidURL)


@contextmanager
def map_impit_transport_errors() -> Generator[None]:
    """Map :mod:`impit` failures to :mod:`pyhaul.transport.errors`."""
    try:
        yield
    except TransportError:
        raise
    except _MAPPED_ERRORS as e:
        raise _translate_error(e) from e


@asynccontextmanager
async def map_impit_transport_errors_async() -> AsyncGenerator[None]:
    """Async variant of :func:`map_impit_transport_errors`."""
    try:
        yield
    except TransportError:
        raise
    except _MAPPED_ERRORS as e:
        raise _translate_error(e) from e


class _ImpitRequestKwargs(TypedDict, total=False):
    timeout: float
    follow_redirects: bool


def _request_options_to_impit_kwargs(
    options: TransportRequestOptions | None, *, follow_redirects_ok: bool
) -> _ImpitRequestKwargs:
    """Translate pyhaul's ``TransportRequestOptions`` to ``impit``-shaped kwargs."""
    kw: _ImpitRequestKwargs = {}
    if options is None:
        return kw
    if options.timeout is not None and not isinstance(options.timeout, tuple):
        kw["timeout"] = options.timeout
    if options.allow_redirects is not None and follow_redirects_ok:
        kw["follow_redirects"] = options.allow_redirects
    return kw


class _ImpitResponseView:
    """Status, headers, status check, and encoding guard shared by both responses."""

    __slots__ = ("_headers", "_resp")

    def __init__(self, resp: impit.Response) -> None:
        self._resp = resp
        self._headers: TransportHeaders | None = None

    @property
    def status_code(self) -> int:
        """HTTP status code of the response."""
        return self._resp.status_code

    @property
    def headers(self) -> TransportHeaders:
        """Response headers, lazily parsed on first access."""
        if self._headers is None:
            self._headers = headers_from_impit_response(self._resp)
        return self._headers

    def raise_for_status(self) -> None:
        """Raise :exc:`~pyhaul.transport.errors.TransportHTTPError` for 4xx/5xx responses."""
        code = self.status_code
        if _HTTP_ERROR_MIN <= code < _HTTP_ERROR_MAX:
            raise TransportHTTPError(f"HTTP {code}: {self._resp.url}", status_code=code)

    def check_raw_body(self) -> None:
        """Raise :exc:`~pyhaul.transport.errors.TransportUnsupportedError` for an encoded 2xx response.

        ``stream_get`` calls this before yielding: the engine turns any
        transport error raised while reading the body into a resumable
        ``PartialHaulError``, and retrying cannot fix this one. Error
        responses pass so the engine still sees their status.
        """
        if not _HTTP_OK_MIN <= self.status_code < _HTTP_OK_MAX:
            return
        encoding = (self.headers.get("content-encoding") or "").strip().lower()
        if encoding not in {"", "identity"}:
            raise TransportUnsupportedError(
                f"server sent Content-Encoding: {encoding} despite Accept-Encoding: identity, and "
                f"impit decodes it, so the body would not match its headers: {self._resp.url}"
            )


class ImpitSyncTransportResponse(_ImpitResponseView, TransportResponse):
    """Sync transport view over an :class:`impit.Response`."""

    __slots__ = ()

    def iter_raw_bytes(self, *, chunk_size: int) -> Iterator[bytes]:
        """Yield response body chunks; sizes follow impit's framing, not ``chunk_size``."""
        del chunk_size
        with map_impit_transport_errors():
            yield from self._resp.iter_bytes()


class ImpitTransportResponse(_ImpitResponseView, AsyncTransportResponse):
    """Async transport view over an :class:`impit.Response`."""

    __slots__ = ()

    async def aiter_raw_bytes(self, *, chunk_size: int) -> AsyncIterator[bytes]:
        """Async version of :meth:`ImpitSyncTransportResponse.iter_raw_bytes`."""
        del chunk_size
        async with map_impit_transport_errors_async():
            async for chunk in self._resp.aiter_bytes():
                yield chunk


class SyncImpitAdapter:
    """Wrap an :class:`impit.Client` as a :class:`TransportSession`."""

    __slots__ = ("_client", "_follow_redirects_ok")

    def __init__(self, client: impit.Client) -> None:
        self._client = client
        self._follow_redirects_ok = _stream_accepts_follow_redirects(client)

    def prepare_headers(self, headers: TransportHeaders) -> TransportHeaders:
        """Return *headers* unchanged; impersonation settings live on the client."""
        return headers

    @contextmanager
    def stream_get(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> Generator[TransportResponse]:
        """Open a streaming GET request and yield the response."""
        kwargs = _request_options_to_impit_kwargs(options, follow_redirects_ok=self._follow_redirects_ok)
        with (
            map_impit_transport_errors(),
            self._client.stream("GET", str(url), headers=dict(headers), **kwargs) as resp,
        ):
            view = ImpitSyncTransportResponse(resp)
            view.check_raw_body()
            yield view

    @contextmanager
    def stream_head(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> Generator[TransportResponse]:
        """Open a HEAD request and yield the response."""
        kwargs = _request_options_to_impit_kwargs(options, follow_redirects_ok=self._follow_redirects_ok)
        with (
            map_impit_transport_errors(),
            self._client.stream("HEAD", str(url), headers=dict(headers), **kwargs) as resp,
        ):
            yield ImpitSyncTransportResponse(resp)


class AsyncImpitAdapter:
    """Wrap an :class:`impit.AsyncClient` as an :class:`AsyncTransportSession`."""

    __slots__ = ("_client", "_follow_redirects_ok")

    def __init__(self, client: impit.AsyncClient) -> None:
        self._client = client
        self._follow_redirects_ok = _stream_accepts_follow_redirects(client)

    def prepare_headers(self, headers: TransportHeaders) -> TransportHeaders:
        """Return *headers* unchanged; impersonation settings live on the client."""
        return headers

    @asynccontextmanager
    async def stream_get(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> AsyncGenerator[AsyncTransportResponse]:
        """Open a streaming GET request and yield the response."""
        kwargs = _request_options_to_impit_kwargs(options, follow_redirects_ok=self._follow_redirects_ok)
        async with (
            map_impit_transport_errors_async(),
            self._client.stream("GET", str(url), headers=dict(headers), **kwargs) as resp,
        ):
            view = ImpitTransportResponse(resp)
            view.check_raw_body()
            yield view

    @asynccontextmanager
    async def stream_head(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> AsyncGenerator[AsyncTransportResponse]:
        """Open a HEAD request and yield the response."""
        kwargs = _request_options_to_impit_kwargs(options, follow_redirects_ok=self._follow_redirects_ok)
        async with (
            map_impit_transport_errors_async(),
            self._client.stream("HEAD", str(url), headers=dict(headers), **kwargs) as resp,
        ):
            yield ImpitTransportResponse(resp)
