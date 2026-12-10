"""impit-backed transport adapters, sync and async.

Wraps :class:`impit.Client` and :class:`impit.AsyncClient` (Python bindings
around Apify's Rust ``impit`` library: reqwest with browser TLS and HTTP/2
fingerprint impersonation, optional HTTP/3).

:class:`SyncImpitAdapter` implements
:class:`pyhaul.transport.protocols.TransportSession` and
:class:`AsyncImpitAdapter` implements
:class:`pyhaul.transport.protocols.AsyncTransportSession`.

**Raw bytes.** impit clients decompress gzip, brotli, deflate, and zstd
bodies but keep the original ``Content-Encoding`` and ``Content-Length``
headers, and impit releases up to 0.15 cannot turn that off. A decoded
body does not match its headers or ``Range`` offsets, so by default these
adapters' ``stream_get`` raises
:exc:`~pyhaul.transport.errors.TransportUnsupportedError` for any 2xx
response whose ``Content-Encoding`` is not ``identity``.
pyhaul sends ``Accept-Encoding: identity``, so only servers that ignore it
hit this. Pass ``decompress=False`` to the adapter only when the impit
client was also built with ``decompress=False``; the adapter cannot read
that setting back from the client.

**Timeouts.** impit timeouts cover the whole request, body included, and
the client default is 30 seconds. Build the client with ``timeout=None``
for large downloads. A scalar request timeout passes through as impit's
whole-request timeout; a ``(connect, read)`` tuple has no impit
equivalent and is not passed.

**Settings on the client.** TLS verification, proxies, and impersonation
are set when the impit client is built; ``TransportRequestOptions.verify``
is not passed per request.
"""

from __future__ import annotations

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

_HTTP_ERROR_MIN = 400
_HTTP_ERROR_MAX = 600

# DecodingError is a failed Content-Encoding decode of a corrupt or truncated body.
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
    ``bytes`` pairs; names and values decode as ``latin-1``.
    """
    pairs = [(name.decode("latin-1"), value.decode("latin-1")) for name, value in resp.headers.raw]
    return TransportHeaders.from_pairs(transport_header_pairs(pairs))


def _translate_error(exc: Exception) -> TransportError:
    """Map an ``impit`` exception to the corresponding pyhaul transport error.

    ``LocalProtocolError`` is checked before its ``ProtocolError`` parent:
    it is a malformed request, not a connection failure. ``HTTPStatusError``
    carries no status attribute in 0.15; the ``getattr`` lookups pick one up
    if a later release adds it.
    """
    if isinstance(exc, impit.HTTPStatusError):
        status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
        return TransportHTTPError(str(exc), status_code=status_code)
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


def _request_options_to_impit_kwargs(options: TransportRequestOptions | None) -> _ImpitRequestKwargs:
    """Translate pyhaul's ``TransportRequestOptions`` to ``impit``-shaped kwargs."""
    kw: _ImpitRequestKwargs = {}
    if options is None:
        return kw
    if options.timeout is not None and not isinstance(options.timeout, tuple):
        kw["timeout"] = options.timeout
    if options.allow_redirects is not None:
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
        """Raise if a decompressing client got an encoded 2xx response.

        ``stream_get`` calls this before yielding: the engine turns any
        transport error raised while reading the body into a resumable
        ``PartialHaulError``, and retrying cannot fix this one. Error
        responses pass so the engine still sees their status.
        """
        if not 200 <= self.status_code < 300:  # noqa: PLR2004
            return
        encoding = self._resp.headers.get("content-encoding", "").strip().lower()
        if encoding not in {"", "identity"}:
            raise TransportUnsupportedError(
                f"server sent Content-Encoding: {encoding} despite Accept-Encoding: identity, and this "
                f"impit client decodes it, so the body would not match its headers: {self._resp.url}"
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
    """Wrap an :class:`impit.Client` as a :class:`TransportSession`.

    Pass ``decompress=False`` only for a client built with
    ``impit.Client(decompress=False)``.
    """

    __slots__ = ("_client", "_decompress")

    def __init__(self, client: impit.Client, *, decompress: bool = True) -> None:
        self._client = client
        self._decompress = decompress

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
        kwargs = _request_options_to_impit_kwargs(options)
        with (
            map_impit_transport_errors(),
            self._client.stream("GET", str(url), headers=dict(headers), **kwargs) as resp,
        ):
            view = ImpitSyncTransportResponse(resp)
            if self._decompress:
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
        kwargs = _request_options_to_impit_kwargs(options)
        with (
            map_impit_transport_errors(),
            self._client.stream("HEAD", str(url), headers=dict(headers), **kwargs) as resp,
        ):
            yield ImpitSyncTransportResponse(resp)


class AsyncImpitAdapter:
    """Wrap an :class:`impit.AsyncClient` as an :class:`AsyncTransportSession`.

    Pass ``decompress=False`` only for a client built with
    ``impit.AsyncClient(decompress=False)``.
    """

    __slots__ = ("_client", "_decompress")

    def __init__(self, client: impit.AsyncClient, *, decompress: bool = True) -> None:
        self._client = client
        self._decompress = decompress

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
        kwargs = _request_options_to_impit_kwargs(options)
        async with (
            map_impit_transport_errors_async(),
            self._client.stream("GET", str(url), headers=dict(headers), **kwargs) as resp,
        ):
            view = ImpitTransportResponse(resp)
            if self._decompress:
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
        kwargs = _request_options_to_impit_kwargs(options)
        async with (
            map_impit_transport_errors_async(),
            self._client.stream("HEAD", str(url), headers=dict(headers), **kwargs) as resp,
        ):
            yield ImpitTransportResponse(resp)
