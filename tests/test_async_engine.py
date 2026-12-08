"""Tests for pyhaul.async_engine (haul_async)."""

from __future__ import annotations

import asyncio
import errno
import gc
import hashlib
import os
import threading
import time
import weakref
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from pyhaul import _engine_common, async_engine
from pyhaul._types import CompleteHaul, ETag, HashBuilder, HaulState, PartialHaulError, ServerMisconfiguredError, Url
from pyhaul.checkpoint import LATEST_VERSION, Checkpoint, registry
from pyhaul.persist import ctrl_path_for, write_atomic
from pyhaul.transport.errors import TransportConnectionError
from pyhaul.transport.protocols import AsyncTransportResponse
from pyhaul.transport.types import TransportHeaders, TransportRequestOptions

_TEST_URL = Url("http://example.com/file.bin")

# ---------------------------------------------------------------------------
# Async mock transport
# ---------------------------------------------------------------------------


class AsyncMockResponse:
    """Canned async HTTP response for testing."""

    def __init__(
        self,
        status_code: int,
        headers: dict[str, str],
        body: bytes = b"",
        *,
        chunk_size: int = 0,
    ) -> None:
        self._status_code = status_code
        self._headers = TransportHeaders.from_mapping(headers)
        self._body = body
        self._chunk_hint = chunk_size or len(body) or 8192

    @property
    def status_code(self) -> int:
        return self._status_code

    @property
    def headers(self) -> TransportHeaders:
        return self._headers

    def raise_for_status(self) -> None:
        pass

    async def aiter_raw_bytes(self, *, chunk_size: int) -> AsyncIterator[bytes]:
        cs = chunk_size or self._chunk_hint
        for i in range(0, len(self._body), cs):
            yield self._body[i : i + cs]


class AsyncMockSession:
    """Async mock AsyncTransportSession."""

    def __init__(self) -> None:
        self.responses: list[AsyncMockResponse] = []
        self.requests: list[dict[str, object]] = []
        self._call_index = 0

    def prepare_headers(self, headers: TransportHeaders) -> TransportHeaders:
        return headers

    def add_response(self, resp: AsyncMockResponse) -> None:
        self.responses.append(resp)

    @asynccontextmanager
    async def stream_get(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> AsyncGenerator[AsyncTransportResponse]:
        self.requests.append({"url": url, "headers": headers, "options": options})
        idx = self._call_index
        self._call_index += 1
        if idx >= len(self.responses):
            msg = f"AsyncMockSession: no response configured for request {idx}"
            raise RuntimeError(msg)
        yield self.responses[idx]

    @asynccontextmanager
    async def stream_head(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> AsyncGenerator[AsyncTransportResponse]:
        raise RuntimeError("AsyncMockSession.stream_head is not used by haul_async tests")
        yield self.responses[0]


def _make_206(body: bytes, start: int, total: int | None, etag: str = '"test"') -> AsyncMockResponse:
    end = start + len(body) - 1
    total_str = str(total) if total is not None else "*"
    return AsyncMockResponse(
        206,
        {
            "Content-Range": f"bytes {start}-{end}/{total_str}",
            "Content-Length": str(len(body)),
            "ETag": etag,
        },
        body,
    )


def _make_200(body: bytes, etag: str = '"test"') -> AsyncMockResponse:
    return AsyncMockResponse(
        200,
        {"Content-Length": str(len(body)), "ETag": etag},
        body,
    )


def _make_416(total: int, etag: str = '"test"') -> AsyncMockResponse:
    return AsyncMockResponse(
        416,
        {"Content-Range": f"bytes */{total}", "ETag": etag},
        b"",
    )


# ---------------------------------------------------------------------------
# Fresh downloads
# ---------------------------------------------------------------------------


class TestAsyncFresh206KnownTotal:
    @pytest.mark.anyio
    async def test_complete_download(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        body = b"Hello, async world!"
        session = AsyncMockSession()
        session.add_response(_make_206(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"
        state = HaulState()
        result = await haul_async(_TEST_URL, session, dest=str(dest), state=state)

        assert isinstance(result, CompleteHaul)
        assert state.bytes_read == len(body)
        assert state.is_complete is True
        assert dest.read_bytes() == body
        assert not ctrl_path_for(dest.with_suffix(dest.suffix + ".part")).exists()

    @pytest.mark.anyio
    async def test_on_progress_per_chunk(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        body = b"Hello, async world!"
        session = AsyncMockSession()
        session.add_response(_make_206(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"
        state = HaulState()
        seen: list[int] = []

        def on_progress(s: HaulState) -> None:
            seen.append(s.valid_length)

        await haul_async(
            _TEST_URL,
            session,
            dest=str(dest),
            state=state,
            chunk_size=4,
            on_progress=on_progress,
        )
        assert len(seen) >= 2
        assert seen[-1] == len(body)
        assert state.reported_length == len(body)

    @pytest.mark.anyio
    async def test_on_progress_async_callback(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        body = b"Hello, async world!"
        session = AsyncMockSession()
        session.add_response(_make_206(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"
        state = HaulState()
        seen: list[int] = []

        async def on_progress(s: HaulState) -> None:
            await asyncio.sleep(0)
            seen.append(s.valid_length)

        await haul_async(
            _TEST_URL,
            session,
            dest=str(dest),
            state=state,
            chunk_size=4,
            on_progress=on_progress,
        )
        assert len(seen) >= 2
        assert seen[-1] == len(body)

    @pytest.mark.anyio
    async def test_sends_range_header(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        body = b"data"
        session = AsyncMockSession()
        session.add_response(_make_206(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"
        await haul_async(_TEST_URL, session, dest=str(dest))

        req_headers = session.requests[0]["headers"]
        assert isinstance(req_headers, TransportHeaders)
        assert req_headers["Range"] == "bytes=0-"


class TestAsyncFresh206UnknownTotal:
    @pytest.mark.anyio
    async def test_streams_to_eof(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        body = b"chunked data without known total"
        session = AsyncMockSession()
        session.add_response(_make_206(body, start=0, total=None))

        dest = tmp_path / "out.bin"
        result = await haul_async(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == body


class TestAsyncFresh200Fallback:
    @pytest.mark.anyio
    async def test_server_ignores_range(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        body = b"full body from 200"
        session = AsyncMockSession()
        session.add_response(_make_200(body))

        dest = tmp_path / "out.bin"
        result = await haul_async(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == body


# ---------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------


class TestAsyncResume206:
    @pytest.mark.anyio
    async def test_resumes_from_cursor(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        full_body = b"AAAAABBBBB"
        first_half = full_body[:5]
        second_half = full_body[5:]

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(first_half)
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=10,
                    valid_length=5,
                    etag=ETag.from_canonical('"test"'),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=10,
                )
            ),
        )

        session = AsyncMockSession()
        session.add_response(_make_206(second_half, start=5, total=10))

        result = await haul_async(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == full_body

        req_headers = session.requests[0]["headers"]
        assert isinstance(req_headers, TransportHeaders)
        assert req_headers["Range"] == "bytes=5-"
        assert req_headers["If-Range"] == '"test"'

    @pytest.mark.anyio
    async def test_mislabeled_206_full_body_restores_like_graceful_200(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        full_body = b"AAAAABBBBB"
        first_half = full_body[:5]

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(first_half)
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=10,
                    valid_length=5,
                    etag=ETag.from_canonical("test"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=10,
                )
            ),
        )

        session = AsyncMockSession()
        session.add_response(_make_206(full_body, start=0, total=len(full_body)))

        result = await haul_async(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == full_body

    @pytest.mark.anyio
    async def test_206_partial_from_zero_when_resume_still_misconfigured(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        full_body = b"AAAAABBBBB"
        first_half = full_body[:5]

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(first_half)
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=10,
                    valid_length=5,
                    etag=ETag.from_canonical("test"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=10,
                )
            ),
        )

        session = AsyncMockSession()
        session.add_response(_make_206(full_body[:5], start=0, total=len(full_body)))

        with pytest.raises(ServerMisconfiguredError, match=r"Content-Range start 0 != requested 5"):
            await haul_async(_TEST_URL, session, dest=str(dest))


class TestAsyncResumeEtagChanged:
    @pytest.mark.anyio
    async def test_restarts_from_zero_on_200(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        old_body = b"XXXXX"
        new_body = b"YYYYYYYYY"

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(old_body)
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=5,
                    valid_length=5,
                    etag=ETag.from_canonical("old-etag"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=5,
                )
            ),
        )

        session = AsyncMockSession()
        session.add_response(_make_200(new_body, etag='"new-etag"'))

        result = await haul_async(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == new_body


class TestAsyncResume416AlreadyComplete:
    @pytest.mark.anyio
    async def test_416_means_done(self, tmp_path: Path) -> None:
        from pyhaul.async_engine import haul_async

        body = b"complete"
        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(body)
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=len(body),
                    valid_length=len(body),
                    etag=ETag.from_canonical("test"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=len(body),
                )
            ),
        )

        session = AsyncMockSession()
        session.add_response(_make_416(total=len(body)))

        result = await haul_async(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == body


# ---------------------------------------------------------------------------
# Crash recovery
# ---------------------------------------------------------------------------


class TestAsyncCrashRecovery:
    @pytest.mark.anyio
    async def test_part_longer_than_ctrl(self, tmp_path: Path) -> None:
        """Part file has junk past valid_length from a prior interrupted write."""
        from pyhaul.async_engine import haul_async

        valid_data = b"AAAA"
        junk = b"XX"
        remaining = b"BBBB"
        full_body = valid_data + remaining

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(valid_data + junk)
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=len(full_body),
                    valid_length=len(valid_data),
                    etag=ETag.from_canonical("test"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(valid_data).digest(),
                    reported_length=len(full_body),
                )
            ),
        )

        session = AsyncMockSession()
        session.add_response(_make_206(remaining, start=4, total=8))

        result = await haul_async(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == full_body


# ---------------------------------------------------------------------------
# Executor offloading
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_short_writes_are_continued(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = bytes(range(100))
    session = AsyncMockSession()
    session.add_response(_make_206(body, start=0, total=len(body)))
    real_write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real_write(fd, bytes(data)[:7]))

    dest = tmp_path / "out.bin"
    await async_engine.haul_async(_TEST_URL, session, dest=dest)

    assert dest.read_bytes() == body


@pytest.mark.anyio
async def test_error_between_write_and_hash_keeps_the_checkpoint_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C under ``loop.run_until_complete()`` is raised inside the coroutine like this error."""
    body = bytes(range(40))
    session = AsyncMockSession()
    session.add_response(_make_206(body, start=0, total=len(body)))
    real_update = HashBuilder.update
    calls = 0

    def failing_update(self: HashBuilder, data: bytes) -> list[bytes]:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("interrupted")
        return real_update(self, data)

    monkeypatch.setattr(HashBuilder, "update", failing_update)
    dest = tmp_path / "out.bin"
    with pytest.raises(RuntimeError, match="interrupted"):
        await async_engine.haul_async(_TEST_URL, session, dest=dest, chunk_size=10, flush_every=10)
    monkeypatch.undo()

    saved = registry.load(ctrl_path_for(tmp_path / "out.bin.part").read_bytes()).valid_length
    assert saved == 20
    session.add_response(_make_206(body[saved:], start=saved, total=len(body)))
    await async_engine.haul_async(_TEST_URL, session, dest=dest)
    assert dest.read_bytes() == body


@pytest.mark.anyio
async def test_no_checkpoint_if_sync_fails_after_connection_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkpoint may only vouch for bytes that are safely on disk."""

    class DroppedResponse(AsyncMockResponse):
        async def aiter_raw_bytes(self, *, chunk_size: int) -> AsyncIterator[bytes]:
            yield b"data"
            raise TransportConnectionError("dropped")

    def failing_datasync(fd: int) -> None:
        raise OSError(errno.EIO, "disk error")

    session = AsyncMockSession()
    session.add_response(DroppedResponse(206, {"Content-Range": "bytes 0-9/10", "Content-Length": "10"}))
    monkeypatch.setattr(_engine_common, "datasync", failing_datasync)
    with pytest.raises(PartialHaulError):
        await async_engine.haul_async(_TEST_URL, session, dest=tmp_path / "out.bin")

    assert not ctrl_path_for(tmp_path / "out.bin.part").exists()


class _SlowStep:
    """Slows down one disk step of the engine and records how its calls ran."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        self._real = getattr(_engine_common, name)
        self._busy = threading.Lock()
        self.started = threading.Event()
        self.overlapped = False
        self.results: list[Any] = []
        for module in (_engine_common, async_engine):
            monkeypatch.setattr(module, name, self, raising=False)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if not self._busy.acquire(blocking=False):
            self.overlapped = True
            return self._real(*args, **kwargs)
        try:
            self.started.set()
            time.sleep(0.2)
            result = self._real(*args, **kwargs)
            self.results.append(result)
            return result
        finally:
            self._busy.release()

    async def cancel_during(
        self, session: AsyncMockSession, dest: Path, *, times: int, flush_every: int = 50, **options: Any
    ) -> None:
        """Start a download and cancel it *times* times while the step runs."""
        task = asyncio.create_task(
            async_engine.haul_async(_TEST_URL, session, dest=dest, flush_every=flush_every, chunk_size=60, **options),
        )
        assert await asyncio.to_thread(self.started.wait, 10)
        for _ in range(times):
            task.cancel()
            await asyncio.sleep(0.01)
        await asyncio.wait([task])
        assert task.cancelled()


class _TrackedResponse(AsyncMockResponse):
    """Records when its body iterator is closed, which fails with a transport error."""

    body_closed = False

    async def aiter_raw_bytes(self, *, chunk_size: int) -> AsyncIterator[bytes]:
        try:
            async for chunk in super().aiter_raw_bytes(chunk_size=chunk_size):
                yield chunk
        finally:
            self.body_closed = True
            raise TransportConnectionError("close failed")


@pytest.mark.parametrize("times", [1, 3])
class TestCancelDuringDiskWork:
    """A canceled download returns only once its disk work has ended."""

    body = bytes(range(200))

    def _session(self) -> AsyncMockSession:
        session = AsyncMockSession()
        session.add_response(_make_206(self.body, start=0, total=len(self.body)))
        return session

    @pytest.mark.parametrize("during_cleanup", [False, True])
    @pytest.mark.anyio
    async def test_body_iterator_is_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, times: int, during_cleanup: bool
    ) -> None:
        """An error while closing it doesn't replace the cancellation."""

        def failing_progress(state: HaulState) -> None:
            if state.bytes_read:
                raise ValueError("starts the cleanup")

        options: dict[str, Any] = {"flush_every": 1000, "on_progress": failing_progress} if during_cleanup else {}
        response = _TrackedResponse(206, {"Content-Range": "bytes 0-199/200", "Content-Length": "200"}, self.body)
        session = AsyncMockSession()
        session.add_response(response)
        step = _SlowStep(monkeypatch, "save_checkpoint")
        await step.cancel_during(session, tmp_path / "out.bin", times=times, **options)

        assert response.body_closed

    @pytest.mark.anyio
    async def test_response_is_freed_without_gc(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, times: int
    ) -> None:
        session = self._session()
        response = weakref.ref(session.responses[0])
        step = _SlowStep(monkeypatch, "save_checkpoint")
        gc.disable()
        try:
            await step.cancel_during(session, tmp_path / "out.bin", times=times)
            session.responses.clear()
            assert response() is None
        finally:
            gc.enable()

    @pytest.mark.anyio
    async def test_saves_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, times: int) -> None:
        step = _SlowStep(monkeypatch, "save_checkpoint")
        await step.cancel_during(self._session(), tmp_path / "out.bin", times=times)

        assert not step.overlapped
        assert len(step.results) == 1
        part_path = tmp_path / "out.bin.part"
        cp = registry.load(ctrl_path_for(part_path).read_bytes())
        assert cp.valid_length == 60
        assert part_path.read_bytes()[:60] == self.body[:60]

    @pytest.mark.anyio
    async def test_part_file_is_closed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, times: int) -> None:
        closed: list[int] = []
        real_close = os.close

        def spy_close(fd: int) -> None:
            closed.append(fd)
            real_close(fd)

        step = _SlowStep(monkeypatch, "open_part_file")
        monkeypatch.setattr(os, "close", spy_close)
        await step.cancel_during(self._session(), tmp_path / "out.bin", times=times)

        assert len(step.results) == 1
        assert closed[-1:] == step.results

    @pytest.mark.anyio
    async def test_finished_file_is_in_place(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, times: int) -> None:
        step = _SlowStep(monkeypatch, "after_stream")
        dest = tmp_path / "out.bin"
        await step.cancel_during(self._session(), dest, times=times)

        assert dest.read_bytes() == self.body
        assert not (tmp_path / "out.bin.part").exists()


class TestAsyncExecutorOffload:
    """Verify periodic flushes and final datasync are offloaded off the event loop."""

    @pytest.mark.anyio
    async def test_periodic_flush_uses_executor(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """When bytes_since_flush >= flush_every, flush_dirty runs via run_in_executor."""
        import asyncio
        from collections.abc import Callable

        from pyhaul.async_engine import haul_async

        body = b"A" * 200
        session = AsyncMockSession()
        session.add_response(_make_206(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"

        offloaded_fns: list[Callable[..., Any]] = []
        real_run_in_executor = asyncio.get_running_loop().run_in_executor

        def tracking_run_in_executor(executor: Any, fn: Callable[..., Any], /, *args: Any) -> Any:
            offloaded_fns.append(fn)
            return real_run_in_executor(executor, fn, *args)

        monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", tracking_run_in_executor)

        await haul_async(
            _TEST_URL,
            session,
            dest=str(dest),
            flush_every=50,
            chunk_size=60,
        )

        assert dest.read_bytes() == body
        assert len(offloaded_fns) >= 2, f"expected >=2 executor calls, got {len(offloaded_fns)}"
        assert _engine_common.flush_dirty in offloaded_fns, "periodic flush should be offloaded"
        assert _engine_common.datasync_and_close in offloaded_fns, "final fdatasync+close should be offloaded"

    @pytest.mark.anyio
    async def test_resume_hashes_saved_bytes_off_the_event_loop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        body = bytes(range(10))
        session = AsyncMockSession()
        session.add_response(_make_206(body[:5], start=0, total=10))
        session.add_response(_make_206(body[5:], start=5, total=10))
        dest = tmp_path / "out.bin"
        with pytest.raises(PartialHaulError):
            await async_engine.haul_async(_TEST_URL, session, dest=dest)

        threads: list[int] = []

        def spy(*args: Any) -> Any:
            threads.append(threading.get_ident())
            return _engine_common.handle_response(*args)

        monkeypatch.setattr(async_engine, "handle_response", spy)
        await async_engine.haul_async(_TEST_URL, session, dest=dest)

        assert dest.read_bytes() == body
        assert threads
        assert threading.get_ident() not in threads

    @pytest.mark.anyio
    async def test_correctness_with_aggressive_flushing(self, tmp_path: Path) -> None:
        """Small flush_every + small chunk_size still produces correct output."""
        from pyhaul.async_engine import haul_async

        body = b"The quick brown fox jumps over the lazy dog."
        session = AsyncMockSession()
        session.add_response(_make_206(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"
        state = HaulState()
        result = await haul_async(
            _TEST_URL,
            session,
            dest=str(dest),
            state=state,
            flush_every=8,
            chunk_size=5,
        )

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == body
        assert state.bytes_read == len(body)
        assert state.valid_length == len(body)
        assert state.is_complete is True

    @pytest.mark.anyio
    async def test_checkpoint_written_during_flush(self, tmp_path: Path) -> None:
        """Periodic executor flush actually persists a checkpoint file."""
        from pyhaul.async_engine import haul_async

        body = b"X" * 300
        session = AsyncMockSession()
        session.add_response(_make_206(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl = ctrl_path_for(part_path)

        checkpoints_seen: list[bool] = []

        def spy_progress(st: HaulState) -> None:
            checkpoints_seen.append(ctrl.exists())

        await haul_async(
            _TEST_URL,
            session,
            dest=str(dest),
            flush_every=50,
            chunk_size=60,
            on_progress=spy_progress,
        )

        assert dest.read_bytes() == body
        assert any(checkpoints_seen), "checkpoint should have been written at least once during download"
