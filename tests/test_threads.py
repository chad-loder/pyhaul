"""Downloads in many threads at once, with and without the GIL."""

from __future__ import annotations

import http.server
import importlib.util
import random
import re
import sys
import sysconfig
import threading
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from pyhaul._types import PartialHaulError
from pyhaul.engine import haul
from tests.live_backends import ALL_ASYNC_BACKENDS, ALL_SYNC_BACKENDS, close_native, make_native

_THREADS = 16
_ROUNDS = 5
_PER_CONNECTION = 50_000
_FILES = [random.Random(n).randbytes(120_000) for n in range(_THREADS)]  # noqa: S311


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


class _DroppingHandler(http.server.BaseHTTPRequestHandler):
    """Serve ``_FILES``, and close every connection after ``_PER_CONNECTION`` bytes."""

    def do_GET(self) -> None:
        n = int(self.path[1:])
        content = _FILES[n]
        match = re.fullmatch(r"bytes=(\d+)-", self.headers["Range"])
        assert match
        start = int(match[1])
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{len(content) - 1}/{len(content)}")
        self.send_header("Content-Length", str(len(content) - start))
        self.send_header("ETag", f'"{n}"')
        self.end_headers()
        self.wfile.write(content[start : start + _PER_CONNECTION])

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Generator[str]:
    with _Server(("127.0.0.1", 0), _DroppingHandler) as server:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


@pytest.mark.parametrize("backend", ALL_SYNC_BACKENDS)
def test_threads_with_dropped_connections(backend: str, base_url: str, tmp_path: Path) -> None:
    pytest.importorskip(backend)
    start = threading.Barrier(_THREADS)

    def download(n: int) -> None:
        client = make_native(backend)
        try:
            start.wait(timeout=30)
            for i in range(_ROUNDS):
                dest = tmp_path / f"{n}-{i}"
                for _ in range(20):
                    try:
                        haul(f"{base_url}/{n}", client, dest=dest, chunk_size=8192)
                        break
                    except PartialHaulError:
                        pass
                assert dest.read_bytes() == _FILES[n]
        finally:
            close_native(client)

    with ThreadPoolExecutor(_THREADS) as pool:
        list(pool.map(download, range(_THREADS)))


@pytest.mark.skipif(not sysconfig.get_config_var("Py_GIL_DISABLED"), reason="needs a free-threaded Python")
def test_http_clients_leave_the_gil_off() -> None:
    """Importing an extension that doesn't support free threading turns the GIL back on."""
    for name in {*ALL_SYNC_BACKENDS, *ALL_ASYNC_BACKENDS}:
        if importlib.util.find_spec(name):
            importlib.import_module(name)
    is_gil_enabled = getattr(sys, "_is_gil_enabled", lambda: True)
    assert not is_gil_enabled()
