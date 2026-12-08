# Writing a Custom Adapter

If your application uses an HTTP library that pyhaul doesn't ship an adapter
for, you can write your own. The adapter protocol is intentionally minimal:
[`prepare_headers()`][pyhaul.transport.protocols.TransportSession.prepare_headers]
(opt-in policy hook), [`stream_get()`][pyhaul.transport.protocols.TransportSession.stream_get]
(streaming download), and [`stream_head()`][pyhaul.transport.protocols.TransportSession.stream_head]
(used only by [`probe()`][pyhaul.probe.probe]).

## Why the protocol is structured this way

pyhaul needs very little from an HTTP client: a streaming GET for downloads,
a HEAD request for metadata probes, and an optional header hook. No connection
management, no cookie handling, no retry logic. pyhaul delegates everything
else (auth, proxies, TLS, pooling) to your session.

## The TransportSession protocol

A sync adapter implements [`TransportSession`][pyhaul.transport.protocols.TransportSession]:

```python
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager

from pyhaul._types import Url
from pyhaul.transport.protocols import TransportResponse
from pyhaul.transport.types import TransportHeaders, TransportRequestOptions


class ExampleSyncTransport:
    """Structural sketch — your adapter must satisfy TransportSession."""

    def prepare_headers(self, headers: TransportHeaders) -> TransportHeaders: ...

    def stream_get(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> AbstractContextManager[TransportResponse]: ...

    def stream_head(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> AbstractContextManager[TransportResponse]: ...
```

[`prepare_headers()`][pyhaul.transport.protocols.TransportSession.prepare_headers]
runs after pyhaul merges caller headers with structural defaults. Return the
same instance unchanged if you have nothing to adjust.

The returned `TransportResponse` needs four things:

```python
class TransportResponse:
    @property
    def status_code(self) -> int: ...

    @property
    def headers(self) -> TransportHeaders: ...

    def raise_for_status(self) -> None: ...

    def iter_raw_bytes(self, *, chunk_size: int) -> Iterator[bytes]: ...
```

!!! important
    `iter_raw_bytes` must yield **raw bytes** — post-transfer-encoding,
    pre-content-encoding. This means the bytes as the server framed them,
    without decompression. If your library auto-decompresses, you need to
    bypass that layer (e.g. `decode_content=False` in requests/urllib3,
    `iter_raw()` instead of `iter_bytes()` in httpx, `gzip=False` and its
    siblings per request in wreq).

    Yield data as it arrives. `chunk_size` is only a hint: waiting for a full chunk
    can lose the data received so far when the connection fails.

## Minimal working example

Here's a complete sync adapter for the `urllib3` library, simplified for
clarity:

```python
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

import urllib3

from pyhaul._types import Url
from pyhaul.transport.protocols import TransportResponse, TransportSession
from pyhaul.transport.types import TransportHeaders, TransportRequestOptions


class MyResponse(TransportResponse):
    def __init__(self, resp: urllib3.HTTPResponse) -> None:
        self._resp = resp
        self._headers: TransportHeaders | None = None

    @property
    def status_code(self) -> int:
        return self._resp.status

    @property
    def headers(self) -> TransportHeaders:
        if self._headers is None:
            self._headers = TransportHeaders.from_pairs(list(self._resp.headers.items()))
        return self._headers

    def raise_for_status(self) -> None:
        if self._resp.status >= 400:
            raise RuntimeError(f"HTTP {self._resp.status}")

    def iter_raw_bytes(self, *, chunk_size: int) -> Iterator[bytes]:
        while not self._resp.closed:
            yield self._resp.read1(chunk_size, decode_content=False)


class MyAdapter:
    def __init__(self, pool: urllib3.PoolManager) -> None:
        self._pool = pool

    def prepare_headers(self, headers: TransportHeaders) -> TransportHeaders:
        return headers

    @contextmanager
    def stream_get(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> Iterator[TransportResponse]:
        resp = self._pool.request("GET", str(url), headers=dict(headers), preload_content=False)
        try:
            yield MyResponse(resp)
        finally:
            resp.release_conn()

    @contextmanager
    def stream_head(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> Iterator[TransportResponse]:
        resp = self._pool.request("HEAD", str(url), headers=dict(headers), preload_content=False)
        try:
            yield MyResponse(resp)
        finally:
            resp.release_conn()
```

## Registering your adapter

Once you have an adapter class, register it so `haul()` can auto-detect your
client type with [`register_sync_adapter()`][pyhaul._session_dispatch.register_sync_adapter]:

```python
from pyhaul import register_sync_adapter


def my_factory(obj):
    if isinstance(obj, urllib3.PoolManager):
        return MyAdapter(obj)
    return None


register_sync_adapter(my_factory)
```

Now `haul(url, my_pool_manager, dest=...)` works without the caller needing
to wrap manually.

### Async adapters

The async protocol mirrors the sync one:

- [`AsyncTransportSession`][pyhaul.transport.protocols.AsyncTransportSession] implements
  `prepare_headers`, `.stream_get()`, and `.stream_head()`, each returning an
  `AbstractAsyncContextManager[AsyncTransportResponse]`
- `AsyncTransportResponse.aiter_raw_bytes()` returns an `AsyncIterator[bytes]`

Register with [`register_async_adapter()`][pyhaul._session_dispatch.register_async_adapter].

## Layering headers with a session proxy {#layering-headers-with-a-session-proxy}

If you only need to wrap header preparation — logging, test doubles, or policy —
without copying an entire adapter, use the fluent builders [`transport_session_proxy()`][pyhaul.transport.proxy_transport_session.transport_session_proxy]
and [`async_transport_session_proxy()`][pyhaul.transport.proxy_transport_session.async_transport_session_proxy].
They produce a [`TransportSession`][pyhaul.transport.protocols.TransportSession] /
[`AsyncTransportSession`][pyhaul.transport.protocols.AsyncTransportSession] that forwards
`stream_get` / `stream_head` to an inner adapter and runs your function **after**
`inner.prepare_headers`:

```python
from pyhaul.transport import transport_session_proxy
from pyhaul.transport.types import TransportHeaders


def tag(headers: TransportHeaders) -> TransportHeaders:
    return headers.with_added("X-Observed", "1")


inner = MyAdapter(pool)
wrapped = transport_session_proxy().around(inner).preparing_headers_with(tag).build()

result = haul(url, wrapped, dest="file.bin")
```

See also the [TransportHeaders](../reference/headers.md) reference page and the [API summary](../reference/api.md#transport-headers-type).

## TransportHeaders

The `TransportHeaders` class normalizes response headers for pyhaul's
internal use. Build one from the response's header pairs:

```python
from pyhaul.transport.types import TransportHeaders

headers = TransportHeaders.from_pairs(
    [
        ("Content-Type", "application/octet-stream"),
        ("Content-Length", "1048576"),
        ("ETag", '"abc123"'),
    ]
)
```

This handles case-insensitive lookups and multi-value headers. The same type is
used on the request path after merging (see [TransportHeaders](../reference/headers.md)).

## Error mapping (optional but recommended)

pyhaul's built-in adapters map library-specific exceptions to a common
`TransportError` hierarchy. This enables the engine to distinguish
connection errors from HTTP errors from TLS errors. If you want the same
behavior, catch your library's exceptions and re-raise as:

- `TransportConnectionError` — network-level failures (timeouts, DNS, connection refused)
- `TransportHTTPError` — HTTP-level errors (4xx, 5xx)
- `TransportTLSError` — certificate or TLS handshake failures
- `TransportUnsupportedError` — unsupported protocol/scheme

`haul()` turns `TransportConnectionError`, and any `TransportError` during the
download, into `PartialHaulError`. For the others it raises your library's
exception, so use `raise ... from exc`. If you don't map errors, a lost
connection raises your library's exception instead of `PartialHaulError`, and
retry loops need to catch that too.

## Testing your adapter

The simplest test: download a small file and check its size:

```python
from pathlib import Path
from pyhaul import haul

pool = urllib3.PoolManager()
haul("https://httpbin.org/bytes/1024", pool, dest="test.bin")
assert Path("test.bin").stat().st_size == 1024
```

For more thorough testing, verify resume behavior: start a download, interrupt
it (e.g. by mocking a network error after N bytes), then call `haul()` again
and confirm it resumes from the checkpoint.
