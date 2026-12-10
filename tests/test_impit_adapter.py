"""impit adapter behavior the shared live suites don't reach: encoding guard, error mapping, dispatch."""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import http.server
import socket
import threading
from collections.abc import AsyncGenerator, Generator
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

import pytest
from packaging.version import Version

pytest.importorskip("impit")

import impit

from pyhaul._session_dispatch import coerce_async_session, coerce_sync_session
from pyhaul._types import CompleteHaul, PartialHaulError, UnexpectedStatusError, Url
from pyhaul.async_engine import haul_async
from pyhaul.engine import haul
from pyhaul.transport.errors import (
    TransportConnectionError,
    TransportHTTPError,
    TransportTLSError,
    TransportUnsupportedError,
)
from pyhaul.transport.impit_adapter import (
    AsyncImpitAdapter,
    ImpitSyncTransportResponse,
    SyncImpitAdapter,
    map_impit_transport_errors,
)
from pyhaul.transport.types import TransportRequestOptions

IMPIT_RELEASE = Version(version("impit")).release
needs_truncation_errors = pytest.mark.skipif(
    IMPIT_RELEASE < (0, 13), reason="impit < 0.13 ends a truncated body iterator silently"
)
needs_scheme_redirect_errors = pytest.mark.skipif(
    IMPIT_RELEASE < (0, 15, 3), reason="impit < 0.15.3 reports a redirect to another scheme as HTTPError"
)

BODY = bytes(range(256)) * 256
GZ_BODY = gzip.compress(BODY, mtime=0)


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_HEAD(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", str(4 * 1024 * 1024))
        self.end_headers()

    def do_GET(self) -> None:
        if self.path == "/gzip":
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(GZ_BODY)))
            self.end_headers()
            self.wfile.write(GZ_BODY)
            return
        if self.path == "/gzip-404":
            self.send_response(404)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(GZ_BODY)))
            self.end_headers()
            self.wfile.write(GZ_BODY)
            return
        if self.path == "/truncated":
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"x" * 500)
            self.wfile.flush()
            self.connection.close()
            self.close_connection = True
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Generator[str]:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


class _RedirectHandler(http.server.BaseHTTPRequestHandler):
    """``/redirect`` 302s to ``/final``, which serves BODY with ranges and truncates the first full response."""

    final_ranges: list[str | None]
    truncate_next: bool

    def do_GET(self) -> None:
        handler = type(self)
        location = {"/redirect": "/final", "/loop": "/loop", "/to-ftp": "ftp://127.0.0.1/file"}.get(self.path)
        if location is not None:
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        range_header = self.headers.get("Range")
        handler.final_ranges.append(range_header)
        start = int(range_header.removeprefix("bytes=").split("-")[0]) if range_header else 0
        chunk = BODY[start:]
        self.send_response(206 if range_header else 200)
        if range_header:
            self.send_header("Content-Range", f"bytes {start}-{len(BODY) - 1}/{len(BODY)}")
        self.send_header("Content-Length", str(len(chunk)))
        self.send_header("ETag", '"redirect-body"')
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        if handler.truncate_next:
            handler.truncate_next = False
            self.wfile.write(chunk[: len(chunk) // 3])
            self.wfile.flush()
            self.close_connection = True
            return
        self.wfile.write(chunk)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def redirect_server() -> Generator[tuple[str, type[_RedirectHandler]]]:
    handler = type("_Handler", (_RedirectHandler,), {"final_ranges": [], "truncate_next": False})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", handler
    finally:
        srv.shutdown()
        srv.server_close()


def _read_sync(adapter: SyncImpitAdapter, url: str) -> bytes:
    with adapter.stream_get(Url(url), headers={}) as resp:
        return b"".join(resp.iter_raw_bytes(chunk_size=8192))


async def _read_async(adapter: AsyncImpitAdapter, url: str) -> bytes:
    async with adapter.stream_get(Url(url), headers={}) as resp:
        return b"".join([c async for c in resp.aiter_raw_bytes(chunk_size=8192)])


def test_dispatch_wraps_impit_clients() -> None:
    assert isinstance(coerce_sync_session(impit.Client()), SyncImpitAdapter)
    assert isinstance(coerce_async_session(impit.AsyncClient()), AsyncImpitAdapter)


def test_sync_encoded_body_is_unsupported(base_url: str) -> None:
    with pytest.raises(TransportUnsupportedError, match="gzip"):
        _read_sync(SyncImpitAdapter(impit.Client()), f"{base_url}/gzip")


def test_async_encoded_body_is_unsupported(base_url: str) -> None:
    with pytest.raises(TransportUnsupportedError, match="gzip"):
        asyncio.run(_read_async(AsyncImpitAdapter(impit.AsyncClient()), f"{base_url}/gzip"))


def test_encoded_error_response_still_reports_status(base_url: str) -> None:
    adapter = SyncImpitAdapter(impit.Client())
    with adapter.stream_get(Url(f"{base_url}/gzip-404"), headers={}) as resp:
        assert resp.status_code == 404
        assert resp.headers.get("content-encoding") == "gzip"


@needs_truncation_errors
def test_sync_truncated_body_is_a_connection_error(base_url: str) -> None:
    with pytest.raises(TransportConnectionError):
        _read_sync(SyncImpitAdapter(impit.Client()), f"{base_url}/truncated")


@needs_truncation_errors
def test_async_truncated_body_is_a_connection_error(base_url: str) -> None:
    with pytest.raises(TransportConnectionError):
        asyncio.run(_read_async(AsyncImpitAdapter(impit.AsyncClient()), f"{base_url}/truncated"))


def test_connection_refused_is_a_connection_error() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(TransportConnectionError):
        _read_sync(SyncImpitAdapter(impit.Client()), f"http://127.0.0.1:{port}/")
    with pytest.raises(TransportConnectionError):
        asyncio.run(_read_async(AsyncImpitAdapter(impit.AsyncClient()), f"http://127.0.0.1:{port}/"))


def test_certificate_failure_is_a_tls_error() -> None:
    # Shape of impit 0.15's ConnectError for a self-signed server certificate.
    message = (
        "Failed to connect to the server.\nReason: hyper_util::client::legacy::Error(\n    Connect,\n"
        "    Custom {\n        kind: Other,\n        error: Custom {\n            kind: InvalidData,\n"
        "            error: InvalidCertificate(\n                UnknownIssuer,\n            ),\n        },\n    },\n)"
    )
    with pytest.raises(TransportTLSError), map_impit_transport_errors():
        raise impit.ConnectError(message)


def test_plain_connect_failure_is_not_a_tls_error() -> None:
    with pytest.raises(TransportConnectionError) as e, map_impit_transport_errors():
        raise impit.ConnectError("Failed to connect to the server.\nReason: Connection refused (os error 61)")
    assert not isinstance(e.value, TransportTLSError)


def test_raise_for_status_is_an_http_error(base_url: str) -> None:
    adapter = SyncImpitAdapter(impit.Client())
    with adapter.stream_get(Url(f"{base_url}/gzip-404"), headers={}) as resp, pytest.raises(TransportHTTPError) as e:
        resp.raise_for_status()
    assert e.value.status_code == 404


def test_unsupported_scheme_is_unsupported() -> None:
    with pytest.raises(TransportUnsupportedError):
        _read_sync(SyncImpitAdapter(impit.Client()), "ftp://127.0.0.1/file")


def test_head_with_large_content_length_reads_no_body(base_url: str) -> None:
    adapter = SyncImpitAdapter(impit.Client())
    with adapter.stream_head(Url(f"{base_url}/file"), headers={}) as resp:
        assert resp.status_code == 200
        assert resp.headers.get("content-length") == str(4 * 1024 * 1024)
        assert list(resp.iter_raw_bytes(chunk_size=8192)) == []


def test_one_sync_client_shared_across_threads(base_url: str, tmp_path: Path) -> None:
    client = impit.Client()

    def fetch(i: int) -> bytes:
        dest = tmp_path / f"out-{i}.bin"
        haul(f"{base_url}/file", client, dest=dest)
        return dest.read_bytes()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fetch, range(16)))
    assert all(r == BODY for r in results)


def test_request_options_reach_impit() -> None:
    calls: list[dict[str, object]] = []

    class _Client:
        @contextlib.contextmanager
        def stream(self, method: str, url: str, **kwargs: object) -> Generator[impit.Response]:
            calls.append({"method": method, "url": url, **kwargs})
            yield impit.Response(200, url=url)

    adapter = SyncImpitAdapter(_Client())  # type: ignore[arg-type]
    options = TransportRequestOptions(timeout=12.5, verify=False, allow_redirects=True)
    with adapter.stream_get(Url("http://example.invalid/f"), headers={"Range": "bytes=1-"}, options=options):
        pass
    with adapter.stream_head(
        Url("http://example.invalid/f"),
        headers={},
        options=TransportRequestOptions(timeout=(3.0, 9.0), allow_redirects=False),
    ):
        pass

    assert calls == [
        {
            "method": "GET",
            "url": "http://example.invalid/f",
            "headers": {"Range": "bytes=1-"},
            "timeout": 12.5,
            "follow_redirects": True,
        },
        {"method": "HEAD", "url": "http://example.invalid/f", "headers": {}, "follow_redirects": False},
    ]


def test_stream_without_follow_redirects_parameter_gets_none() -> None:
    calls: list[dict[str, object]] = []

    class _Client:
        @contextlib.contextmanager
        def stream(
            self, method: str, url: str, headers: dict[str, str], timeout: float | None = None
        ) -> Generator[impit.Response]:
            calls.append({"method": method, "headers": headers, "timeout": timeout})
            yield impit.Response(200, url=url)

    adapter = SyncImpitAdapter(_Client())  # type: ignore[arg-type]
    options = TransportRequestOptions(timeout=5.0, allow_redirects=True)
    with adapter.stream_get(Url("http://example.invalid/f"), headers={}, options=options):
        pass
    assert calls == [{"method": "GET", "headers": {}, "timeout": 5.0}]


def test_dict_headers_are_read() -> None:
    response = SimpleNamespace(
        status_code=200, url="http://example.invalid/f", headers={"content-encoding": "gzip", "etag": '"a"'}
    )
    view = ImpitSyncTransportResponse(response)  # type: ignore[arg-type]
    assert view.headers.get("ETag") == '"a"'
    with pytest.raises(TransportUnsupportedError, match="gzip"):
        view.check_raw_body()


def test_async_request_options_reach_impit() -> None:
    calls: list[dict[str, object]] = []

    class _AsyncClient:
        @contextlib.asynccontextmanager
        async def stream(self, method: str, url: str, **kwargs: object) -> AsyncGenerator[impit.Response]:
            calls.append({"method": method, "url": url, **kwargs})
            yield impit.Response(200, url=url)

    adapter = AsyncImpitAdapter(_AsyncClient())  # type: ignore[arg-type]

    async def run() -> None:
        options = TransportRequestOptions(timeout=12.5, allow_redirects=True)
        async with adapter.stream_get(Url("http://example.invalid/f"), headers={}, options=options):
            pass
        async with adapter.stream_head(
            Url("http://example.invalid/f"), headers={}, options=TransportRequestOptions(timeout=(3.0, 9.0))
        ):
            pass

    asyncio.run(run())
    assert calls == [
        {"method": "GET", "url": "http://example.invalid/f", "headers": {}, "timeout": 12.5, "follow_redirects": True},
        {"method": "HEAD", "url": "http://example.invalid/f", "headers": {}},
    ]


def test_default_client_does_not_follow_redirects(
    redirect_server: tuple[str, type[_RedirectHandler]], tmp_path: Path
) -> None:
    base, _ = redirect_server
    with pytest.raises(UnexpectedStatusError) as e:
        haul(f"{base}/redirect", impit.Client(), dest=tmp_path / "out.bin")
    assert e.value.status_code == 302
    assert "/final" in e.value.reason


def test_resume_through_redirect_keeps_range(
    redirect_server: tuple[str, type[_RedirectHandler]], tmp_path: Path
) -> None:
    base, handler = redirect_server
    handler.truncate_next = True
    client = impit.Client(follow_redirects=True)
    dest = tmp_path / "out.bin"

    with pytest.raises(PartialHaulError):
        haul(f"{base}/redirect", client, dest=dest)
    result = haul(f"{base}/redirect", client, dest=dest)

    assert isinstance(result, CompleteHaul)
    assert dest.read_bytes() == BODY
    assert handler.final_ranges == ["bytes=0-", f"bytes={len(BODY) // 3}-"]


def test_async_resume_through_redirect_keeps_range(
    redirect_server: tuple[str, type[_RedirectHandler]], tmp_path: Path
) -> None:
    base, handler = redirect_server
    handler.truncate_next = True
    dest = tmp_path / "out.bin"

    async def run() -> CompleteHaul:
        async with impit.AsyncClient(follow_redirects=True) as client:
            with pytest.raises(PartialHaulError):
                await haul_async(f"{base}/redirect", client, dest=dest)
            return await haul_async(f"{base}/redirect", client, dest=dest)

    assert isinstance(asyncio.run(run()), CompleteHaul)
    assert dest.read_bytes() == BODY
    assert handler.final_ranges == ["bytes=0-", f"bytes={len(BODY) // 3}-"]


def test_redirect_loop_raises_too_many_redirects(
    redirect_server: tuple[str, type[_RedirectHandler]], tmp_path: Path
) -> None:
    base, _ = redirect_server
    with pytest.raises(impit.TooManyRedirects):
        haul(f"{base}/loop", impit.Client(follow_redirects=True, max_redirects=3), dest=tmp_path / "out.bin")


@needs_scheme_redirect_errors
def test_redirect_to_other_scheme_is_unsupported(redirect_server: tuple[str, type[_RedirectHandler]]) -> None:
    base, _ = redirect_server
    with pytest.raises(TransportUnsupportedError):
        _read_sync(SyncImpitAdapter(impit.Client(follow_redirects=True)), f"{base}/to-ftp")


def test_haul_with_impersonating_client(base_url: str, tmp_path: Path) -> None:
    dest = tmp_path / "out.bin"
    haul(f"{base_url}/file", impit.Client(browser="chrome"), dest=dest)
    assert dest.read_bytes() == BODY
