"""A connection lost during the TLS handshake can be retried; a failed handshake can't."""

from __future__ import annotations

import socketserver
import threading
from collections.abc import Generator
from pathlib import Path

import pytest

from pyhaul._session_dispatch import coerce_async_session, coerce_sync_session
from pyhaul._types import PartialHaulError, Url
from pyhaul.async_engine import haul_async
from pyhaul.engine import haul
from pyhaul.transport.errors import TransportTLSError
from tests.live_backends import LIVE_ASYNC_BACKENDS, LIVE_BACKENDS, close_native, make_native
from tests.test_live_async import _make_async_client

_HANDSHAKE_FAILURE_ALERT = b"\x15\x03\x03\x00\x02\x02\x28"
_NOT_TLS = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n"


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    reply = b""


class _Handler(socketserver.BaseRequestHandler):
    """Answer the ClientHello with ``server.reply`` and close the connection."""

    def handle(self) -> None:
        assert isinstance(self.server, _Server)
        try:
            self.request.recv(65536)
            self.request.sendall(self.server.reply)
        except ConnectionError:
            pass


@pytest.fixture
def server(request: pytest.FixtureRequest) -> Generator[_Server]:
    if "backend" in request.fixturenames:
        pytest.importorskip(request.getfixturevalue("backend"))
    with _Server(("127.0.0.1", 0), _Handler) as srv:
        threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
        yield srv
        srv.shutdown()


def _url(server: _Server) -> str:
    return f"https://127.0.0.1:{server.server_address[1]}/f"


@pytest.mark.parametrize("backend", LIVE_BACKENDS)
def test_lost_connection_allows_a_retry(backend: str, server: _Server, tmp_path: Path) -> None:
    client = make_native(backend)
    try:
        with pytest.raises(PartialHaulError):
            haul(_url(server), client, dest=tmp_path / "f")
    finally:
        close_native(client)


@pytest.mark.anyio
@pytest.mark.parametrize("backend", LIVE_ASYNC_BACKENDS)
async def test_lost_connection_allows_a_retry_async(backend: str, server: _Server, tmp_path: Path) -> None:
    async with _make_async_client(backend) as client:
        with pytest.raises(PartialHaulError):
            await haul_async(_url(server), client, dest=tmp_path / "f")


@pytest.mark.parametrize("retries", [None, False])
def test_urllib3_retry_setting_does_not_matter(retries: bool | None, server: _Server, tmp_path: Path) -> None:
    urllib3 = pytest.importorskip("urllib3")
    with urllib3.PoolManager(retries=retries) as pool:
        with pytest.raises(PartialHaulError):
            haul(_url(server), pool, dest=tmp_path / "f")
        server.reply = _HANDSHAKE_FAILURE_ALERT
        with pytest.raises(urllib3.exceptions.HTTPError):
            haul(_url(server), pool, dest=tmp_path / "f")


@pytest.mark.parametrize("reply", [_HANDSHAKE_FAILURE_ALERT, _NOT_TLS], ids=["alert", "not-tls"])
@pytest.mark.parametrize("backend", LIVE_BACKENDS)
def test_failed_handshake_is_a_tls_error(backend: str, reply: bytes, server: _Server) -> None:
    server.reply = reply
    client = make_native(backend)
    try:
        with (
            pytest.raises(TransportTLSError),
            coerce_sync_session(client).stream_get(Url(_url(server)), headers={}),
        ):
            pass
    finally:
        close_native(client)


@pytest.mark.anyio
@pytest.mark.parametrize("reply", [_HANDSHAKE_FAILURE_ALERT, _NOT_TLS], ids=["alert", "not-tls"])
@pytest.mark.parametrize("backend", LIVE_ASYNC_BACKENDS)
async def test_failed_handshake_is_a_tls_error_async(backend: str, reply: bytes, server: _Server) -> None:
    server.reply = reply
    async with _make_async_client(backend) as client:
        with pytest.raises(TransportTLSError):
            async with coerce_async_session(client).stream_get(Url(_url(server)), headers={}):
                pass
