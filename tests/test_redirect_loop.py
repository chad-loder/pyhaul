"""A redirect loop is not a network error, so it must not look retryable."""

from __future__ import annotations

import http.server
import threading
from collections.abc import Generator
from pathlib import Path

import pytest

from pyhaul._types import HaulError, PartialHaulError
from pyhaul.async_engine import haul_async
from pyhaul.engine import haul
from tests.live_backends import (
    LIVE_ASYNC_BACKENDS,
    LIVE_BACKENDS,
    close_native,
    skip_unless_per_request_redirects,
)
from tests.redirect_support import (
    PinnedRedirectAsyncTransport,
    async_native_session,
    build_sync_pinned_transport,
    make_async_inner_transport,
)


class _Handler(http.server.BaseHTTPRequestHandler):
    """Redirect ``/loop`` to itself and answer 503 to everything else."""

    def do_GET(self) -> None:
        self.send_response(302 if self.path == "/loop" else 503)
        self.send_header("Location", "/loop")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Generator[str]:
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as srv:
        threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
        yield f"http://127.0.0.1:{srv.server_address[1]}"
        srv.shutdown()


@pytest.mark.parametrize("backend", LIVE_BACKENDS)
def test_redirect_loop(backend: str, base_url: str, tmp_path: Path) -> None:
    pytest.importorskip(backend)
    skip_unless_per_request_redirects(backend)
    native, transport = build_sync_pinned_transport(backend, allow_redirects=True)
    try:
        with pytest.raises(Exception, match=r".") as info:
            haul(f"{base_url}/loop", transport, dest=tmp_path / "f")
        assert not isinstance(info.value, HaulError), repr(info.value)
    finally:
        close_native(native)


@pytest.mark.anyio
@pytest.mark.parametrize("backend", LIVE_ASYNC_BACKENDS)
async def test_redirect_loop_async(backend: str, base_url: str, tmp_path: Path) -> None:
    pytest.importorskip(backend)
    skip_unless_per_request_redirects(backend)
    async with async_native_session(backend) as native:
        transport = PinnedRedirectAsyncTransport(make_async_inner_transport(backend, native), allow_redirects=True)
        with pytest.raises(Exception, match=r".") as info:
            await haul_async(f"{base_url}/loop", transport, dest=tmp_path / "f")
        assert not isinstance(info.value, HaulError), repr(info.value)


def test_urllib3_status_retries_exhausted_is_retryable(base_url: str, tmp_path: Path) -> None:
    urllib3 = pytest.importorskip("urllib3")
    with urllib3.PoolManager(retries=urllib3.Retry(1, status_forcelist=[503])) as pool, pytest.raises(PartialHaulError):
        haul(f"{base_url}/busy", pool, dest=tmp_path / "f")
