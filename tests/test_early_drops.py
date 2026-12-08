"""A connection that fails before it has delivered ``chunk_size`` bytes still makes progress."""

from __future__ import annotations

import http.server
import threading
from collections.abc import Generator
from pathlib import Path

import pytest

from pyhaul._types import HaulState, PartialHaulError
from pyhaul.async_engine import haul_async
from pyhaul.engine import haul
from tests.live_backends import ALL_ASYNC_BACKENDS, ALL_SYNC_BACKENDS, close_native, make_native
from tests.test_live_async import _make_async_client

_SIZE = 200_000
_DELIVERED = 5_000

_PATHS = pytest.mark.parametrize("path", ["/close", "/close-chunked", "/wait", "/wait-chunked"])


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.received = threading.Event()

    def on_progress(self, state: HaulState) -> None:
        if state.valid_length:
            self.received.set()


class _Handler(http.server.BaseHTTPRequestHandler):
    """Send ``_DELIVERED`` bytes and close, for ``/wait`` only once the client has reported progress."""

    protocol_version = "HTTP/1.1"
    wbufsize = -1

    def do_GET(self) -> None:
        assert isinstance(self.server, _Server)
        self.close_connection = True
        self.send_response(206)
        self.send_header("Content-Range", f"bytes 0-{_SIZE - 1}/{_SIZE}")
        self.send_header("ETag", '"x"')
        if self.path.endswith("chunked"):
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"%x\r\n" % _SIZE)
        else:
            self.send_header("Content-Length", str(_SIZE))
            self.end_headers()
        self.wfile.write(b"x" * _DELIVERED)
        self.wfile.flush()
        if self.path.startswith("/wait"):
            self.server.received.wait(timeout=5)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server(backend: str) -> Generator[_Server]:
    pytest.importorskip(backend)
    with _Server() as srv:
        threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
        yield srv
        srv.shutdown()


@_PATHS
@pytest.mark.parametrize("backend", ALL_SYNC_BACKENDS)
def test_early_drop_makes_progress(backend: str, path: str, server: _Server, tmp_path: Path) -> None:
    if backend in ("requests", "urllib3"):
        urllib3_response = pytest.importorskip("urllib3.response")
        if not hasattr(urllib3_response.HTTPResponse, "read1"):
            pytest.skip("needs urllib3 2.2 or later")
    state = HaulState()
    client = make_native(backend)
    try:
        with pytest.raises(PartialHaulError):
            haul(
                f"http://127.0.0.1:{server.server_port}{path}",
                client,
                dest=tmp_path / "f",
                state=state,
                on_progress=server.on_progress,
            )
    finally:
        close_native(client)
    assert state.valid_length == _DELIVERED
    assert server.received.is_set()


@pytest.mark.anyio
@_PATHS
@pytest.mark.parametrize("backend", ALL_ASYNC_BACKENDS)
async def test_early_drop_makes_progress_async(backend: str, path: str, server: _Server, tmp_path: Path) -> None:
    state = HaulState()
    async with _make_async_client(backend) as client:
        with pytest.raises(PartialHaulError):
            await haul_async(
                f"http://127.0.0.1:{server.server_port}{path}",
                client,
                dest=tmp_path / "f",
                state=state,
                on_progress=server.on_progress,
            )
    assert state.valid_length == _DELIVERED
    assert server.received.is_set()
