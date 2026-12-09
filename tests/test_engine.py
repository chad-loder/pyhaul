"""Tests for pyhaul.engine (sync haul)."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from unittest.mock import patch

import pytest

from pyhaul import _engine_common, engine
from pyhaul._types import (
    EMPTY_ETAG,
    CompleteHaul,
    DestinationError,
    ETag,
    HaulState,
    PartialHaulError,
    ServerMisconfiguredError,
    Url,
)
from pyhaul.checkpoint import LATEST_VERSION, Checkpoint, registry
from pyhaul.fs import safe_open_path
from pyhaul.persist import ctrl_path_for, write_atomic
from pyhaul.transport.errors import TransportConnectionError
from pyhaul.transport.protocols import TransportResponse
from pyhaul.transport.types import TransportHeaders, TransportRequestOptions

_TEST_URL = Url("http://example.com/file.bin")

# ---------------------------------------------------------------------------
# Mock transport
# ---------------------------------------------------------------------------


class MockResponse:
    """Canned HTTP response for testing."""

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

    def iter_raw_bytes(self, *, chunk_size: int) -> Iterator[bytes]:
        cs = chunk_size or self._chunk_hint
        for i in range(0, len(self._body), cs):
            yield self._body[i : i + cs]


class MockSession:
    """Mock TransportSession that returns pre-configured responses."""

    def __init__(self) -> None:
        self.responses: list[MockResponse] = []
        self.requests: list[dict[str, object]] = []
        self._call_index = 0

    def prepare_headers(self, headers: TransportHeaders) -> TransportHeaders:
        return headers

    def add_response(self, resp: MockResponse) -> None:
        self.responses.append(resp)

    @contextmanager
    def stream_get(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> Generator[TransportResponse]:
        self.requests.append({"url": url, "headers": headers, "options": options})
        idx = self._call_index
        self._call_index += 1
        if idx >= len(self.responses):
            msg = f"MockSession: no response configured for request {idx}"
            raise RuntimeError(msg)
        yield self.responses[idx]

    @contextmanager
    def stream_head(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> Generator[TransportResponse]:
        raise RuntimeError("MockSession.stream_head is not used by haul tests")


def _make_206_response(body: bytes, start: int, total: int | None, etag: str = '"test"') -> MockResponse:
    end = start + len(body) - 1
    total_str = str(total) if total is not None else "*"
    hdrs: dict[str, str] = {
        "Content-Range": f"bytes {start}-{end}/{total_str}",
        "Content-Length": str(len(body)),
        "ETag": etag,
    }
    return MockResponse(206, hdrs, body)


def _make_200_response(body: bytes, etag: str = '"test"') -> MockResponse:
    hdrs: dict[str, str] = {
        "Content-Length": str(len(body)),
        "ETag": etag,
    }
    return MockResponse(200, hdrs, body)


def _make_416_response(total: int, etag: str = '"test"') -> MockResponse:
    hdrs: dict[str, str] = {
        "Content-Range": f"bytes */{total}",
        "ETag": etag,
    }
    return MockResponse(416, hdrs, b"")


# ---------------------------------------------------------------------------
# Fresh downloads
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", ["", " "])
def test_empty_url_is_rejected(tmp_path: Path, url: str) -> None:
    from pyhaul import haul, probe

    with pytest.raises(ValueError, match="url is empty"):
        haul(url, MockSession(), dest=tmp_path / "out.bin")
    with pytest.raises(ValueError, match="url is empty"):
        probe(url, MockSession())


class TestDestination:
    def test_longest_accepted_name_can_be_downloaded(self, tmp_path: Path) -> None:
        """On Windows, this path is also too long without the ``\\\\?\\`` prefix."""
        from pyhaul.engine import haul

        body = bytes(range(100))
        session = MockSession()
        session.add_response(_make_206_response(body, start=0, total=len(body)))
        dest = tmp_path / ("n" * (255 - len(".part.ctrl")))
        if os.name == "nt":
            part_path = _engine_common.prepare_haul(_TEST_URL, dest).part_path
            assert str(part_path).startswith("\\\\?\\")

        haul(_TEST_URL, session, dest=dest, chunk_size=10, flush_every=10)

        assert [p.name for p in tmp_path.iterdir()] == [dest.name]
        with open(safe_open_path(dest), "rb") as f:  # noqa: PTH123
            assert f.read() == body

    @pytest.mark.parametrize("dest", ["", ".", "/"])
    def test_no_file_name(self, dest: str) -> None:
        from pyhaul.engine import haul

        with pytest.raises(DestinationError, match="no file name"):
            haul(_TEST_URL, MockSession(), dest=dest)


class TestDiskWrites:
    def test_short_writes_are_continued(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from pyhaul.engine import haul

        body = bytes(range(100))
        session = MockSession()
        session.add_response(_make_206_response(body, start=0, total=len(body)))
        real_write = os.write
        monkeypatch.setattr(os, "write", lambda fd, data: real_write(fd, bytes(data)[:7]))

        dest = tmp_path / "out.bin"
        haul(_TEST_URL, session, dest=dest)

        assert dest.read_bytes() == body

    def test_part_file_is_closed_once_after_connection_loss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A second close could hit a file that another thread has opened meanwhile."""
        from pyhaul.engine import haul

        class DroppedResponse(MockResponse):
            def iter_raw_bytes(self, *, chunk_size: int) -> Iterator[bytes]:
                yield b"data"
                raise TransportConnectionError("dropped")

        session = MockSession()
        session.add_response(DroppedResponse(206, {"Content-Range": "bytes 0-9/10", "Content-Length": "10"}))
        real_open, real_close = _engine_common.open_part_file, os.close
        opened: list[int] = []
        closed: list[int] = []

        def spy_open(plan: _engine_common.StreamPlan, part_path: Path) -> int:
            opened.append(real_open(plan, part_path))
            closed.clear()
            return opened[-1]

        def spy_close(fd: int) -> None:
            closed.append(fd)
            if closed.count(fd) == 1 or fd not in opened:
                real_close(fd)

        monkeypatch.setattr(engine, "open_part_file", spy_open)
        monkeypatch.setattr(_engine_common, "flush_dirty", lambda *_args: None)
        monkeypatch.setattr(os, "close", spy_close)
        with pytest.raises(PartialHaulError):
            haul(_TEST_URL, session, dest=tmp_path / "out.bin")

        assert closed == opened

    def test_existing_destination_is_replaced(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from pyhaul.engine import haul

        real_rename = Path.rename

        def windows_rename(self: Path, target: Path) -> Path:
            if target.exists():
                raise FileExistsError(target)
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", windows_rename)
        body = b"new content"
        session = MockSession()
        session.add_response(_make_206_response(body, start=0, total=len(body)))
        dest = tmp_path / "out.bin"
        dest.write_bytes(b"old content, longer than the new")

        haul(_TEST_URL, session, dest=dest)

        assert dest.read_bytes() == body
        assert list(tmp_path.iterdir()) == [dest]


class TestFreshDownload206KnownTotal:
    def test_complete_download(self, tmp_path: Path) -> None:
        from pyhaul.engine import haul

        body = b"Hello, world! This is test data."
        session = MockSession()
        session.add_response(_make_206_response(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"
        state = HaulState()
        result = haul(_TEST_URL, session, dest=str(dest), state=state)

        assert isinstance(result, CompleteHaul)
        assert state.bytes_read == len(body)
        assert state.is_complete is True
        assert state.valid_length == len(body)
        assert dest.read_bytes() == body
        assert not ctrl_path_for(dest.with_suffix(dest.suffix + ".part")).exists()
        assert state.reported_length == len(body)

    def test_on_progress_per_chunk(self, tmp_path: Path) -> None:
        from pyhaul.engine import haul

        body = b"Hello, world! This is test data."
        session = MockSession()
        session.add_response(_make_206_response(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"
        state = HaulState()
        seen: list[int] = []

        def on_progress(s: HaulState) -> None:
            seen.append(s.valid_length)

        haul(
            _TEST_URL,
            session,
            dest=str(dest),
            state=state,
            chunk_size=8,
            on_progress=on_progress,
        )
        assert len(seen) >= 2
        assert seen[-1] == len(body)
        assert state.reported_length == len(body)

    def test_sends_range_header(self, tmp_path: Path) -> None:
        from pyhaul.engine import haul

        body = b"data"
        session = MockSession()
        session.add_response(_make_206_response(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"
        haul(_TEST_URL, session, dest=str(dest))

        assert len(session.requests) == 1
        req_headers = session.requests[0]["headers"]
        assert isinstance(req_headers, TransportHeaders)
        assert "Range" in req_headers
        assert req_headers["Range"] == "bytes=0-"


class TestFreshDownload206UnknownTotal:
    def test_streams_to_eof(self, tmp_path: Path) -> None:
        from pyhaul.engine import haul

        body = b"chunked data without known total"
        session = MockSession()
        session.add_response(_make_206_response(body, start=0, total=None))

        dest = tmp_path / "out.bin"
        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == body

    def test_truncated_body_is_resumed(self, tmp_path: Path) -> None:
        from pyhaul.engine import haul

        session = MockSession()
        session.add_response(MockResponse(206, {"Content-Range": "bytes 0-9/*", "ETag": '"test"'}, b"01234"))
        session.add_response(MockResponse(206, {"Content-Range": "bytes 5-9/*", "ETag": '"test"'}, b"56789"))

        dest = tmp_path / "out.bin"
        with pytest.raises(PartialHaulError):
            haul(_TEST_URL, session, dest=dest)
        assert not dest.exists()

        haul(_TEST_URL, session, dest=dest)
        assert dest.read_bytes() == b"0123456789"


class TestFreshDownload200Fallback:
    def test_server_ignores_range(self, tmp_path: Path) -> None:
        from pyhaul.engine import haul

        body = b"full body from 200"
        session = MockSession()
        session.add_response(_make_200_response(body))

        dest = tmp_path / "out.bin"
        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == body


# ---------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------


class TestResume206:
    def test_resumes_from_cursor(self, tmp_path: Path) -> None:
        from pyhaul.engine import haul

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

        session = MockSession()
        session.add_response(_make_206_response(second_half, start=5, total=10))

        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == full_body

        req_headers = session.requests[0]["headers"]
        assert isinstance(req_headers, TransportHeaders)
        assert req_headers["Range"] == "bytes=5-"
        assert req_headers["If-Range"] == '"test"'

    @pytest.mark.parametrize(
        "opaque",
        [
            "a\r\nX-Evil: 1",
            "a\r\n\r\nGET /evil HTTP/1.1\r\nHost: example.com\r\n\r\n",
            "a\n",
            "a\x00b",
            "嘍嘊X-Evil:1",  # low bytes are CR and LF
        ],
        ids=ascii,
    )
    @pytest.mark.parametrize("quoted", [True, False])
    def test_tampered_checkpoint_cannot_inject_headers(self, tmp_path: Path, opaque: str, quoted: bool) -> None:
        from pyhaul.engine import haul

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        part_path.write_bytes(b"AAAAA")
        etag = ETag(opaque_tag="", is_weak=False, is_wildcard=False, raw_value="" if quoted else opaque)
        object.__setattr__(etag, "opaque_tag", opaque)  # bypass validation
        raw = registry.dump(
            Checkpoint(
                version=LATEST_VERSION,
                start=0,
                extent=10,
                valid_length=5,
                etag=etag,
                block_size=1024,
                tail_hash=hashlib.sha256(b"AAAAA").digest(),
            )
        )
        assert opaque.encode() in raw
        write_atomic(ctrl_path_for(part_path), raw)

        session = MockSession()
        session.add_response(_make_206_response(b"BBBBB", start=5, total=10))
        with suppress(PartialHaulError):
            haul(_TEST_URL, session, dest=str(dest))

        req_headers = session.requests[0]["headers"]
        assert isinstance(req_headers, TransportHeaders)
        assert req_headers["Range"] == "bytes=5-"
        assert "If-Range" not in req_headers
        assert not any("Evil" in value for _, value in req_headers.items())

    def test_mislabeled_206_full_body_restores_like_graceful_200(self, tmp_path: Path) -> None:
        """206 + Content-Range from byte 0 for entire resource on a resume."""
        from pyhaul.engine import haul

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

        session = MockSession()
        session.add_response(_make_206_response(full_body, start=0, total=len(full_body)))

        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == full_body

    def test_206_partial_from_zero_when_resume_still_misconfigured(self, tmp_path: Path) -> None:
        """206 bytes 0-4/10 does not cover full instance — do not treat like 200."""
        from pyhaul.engine import haul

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

        session = MockSession()
        session.add_response(_make_206_response(full_body[:5], start=0, total=len(full_body)))

        with pytest.raises(ServerMisconfiguredError, match=r"Content-Range start 0 != requested 5"):
            haul(_TEST_URL, session, dest=str(dest))


class TestResumeEtagChanged:
    def test_restarts_from_zero_on_200(self, tmp_path: Path) -> None:
        from pyhaul.engine import haul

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

        session = MockSession()
        session.add_response(_make_200_response(new_body, etag='"new-etag"'))

        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == new_body

    def test_206_etag_mismatch_resets_checkpoint(self, tmp_path: Path) -> None:
        """
        If the server returns 206 but the ETag doesn't match the checkpoint,
        the engine must NOT continue (which would corrupt the file).  It resets
        the checkpoint so that a retry starts over.
        """
        from pyhaul.engine import haul

        old_body = b"AAAAA"
        new_body_part = b"BBBBB"  # Represents bytes 5-9 of a different resource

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
                    extent=10,
                    valid_length=5,
                    etag=ETag.from_canonical("old"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=10,
                )
            ),
        )

        session = MockSession()
        # Server incorrectly sends 206 with a DIFFERENT ETag
        session.add_response(_make_206_response(new_body_part, start=5, total=10, etag='"new"'))

        # Continuing would produce AAAAABBBBB (corruption).
        state = HaulState()
        with pytest.raises(PartialHaulError, match='ETag was "old", now "new"'):
            haul(_TEST_URL, session, dest=str(dest), state=state)

        assert state.valid_length == 0
        assert registry.load(ctrl_path.read_bytes()).valid_length == 0


class TestResume416AlreadyComplete:
    def test_416_means_done(self, tmp_path: Path) -> None:
        from pyhaul.engine import haul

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

        session = MockSession()
        session.add_response(_make_416_response(total=len(body)))

        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == body


# ---------------------------------------------------------------------------
# Crash recovery
# ---------------------------------------------------------------------------


class TestResumeNoEtag:
    def test_resumes_without_if_range(self, tmp_path: Path) -> None:
        """Resume works when no ETag was stored — Range only, no If-Range."""
        from pyhaul.engine import haul

        full_body = b"0123456789"
        first = full_body[:3]
        rest = full_body[3:]

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(first)
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=10,
                    valid_length=3,
                    etag=EMPTY_ETAG,
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=10,
                )
            ),
        )

        session = MockSession()
        session.add_response(_make_206_response(rest, start=3, total=10))

        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == full_body

        req_headers = session.requests[0]["headers"]
        assert isinstance(req_headers, TransportHeaders)
        assert req_headers["Range"] == "bytes=3-"
        assert "If-Range" not in req_headers


class TestResumeWeakEtag:
    def test_omits_if_range_and_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Weak checkpoint ETag: Range only; warning explains missing If-Range precondition."""
        from pyhaul.engine import haul

        caplog.set_level(logging.WARNING)

        full_body = b"0123456789"
        first = full_body[:3]
        rest = full_body[3:]

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(first)
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=10,
                    valid_length=3,
                    etag=ETag.from_canonical("W/weak-token"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=10,
                )
            ),
        )

        session = MockSession()
        session.add_response(_make_206_response(rest, start=3, total=10, etag='W/"weak-token"'))

        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == full_body

        req_headers = session.requests[0]["headers"]
        assert isinstance(req_headers, TransportHeaders)
        assert req_headers["Range"] == "bytes=3-"
        assert "If-Range" not in req_headers
        assert any("weak ETag" in rec.message for rec in caplog.records)


class TestResume416ResourceShrank:
    def test_416_resource_shrank(self, tmp_path: Path) -> None:
        """416 with instance_length < valid_length resets the checkpoint."""
        from pyhaul.engine import haul

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(b"AAAAAAAAAA")
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=10,
                    valid_length=10,
                    etag=ETag.from_canonical("test"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=10,
                )
            ),
        )

        session = MockSession()
        session.add_response(_make_416_response(total=5))

        state = HaulState()
        with pytest.raises(PartialHaulError):
            haul(_TEST_URL, session, dest=str(dest), state=state)

        assert state.valid_length == 0

        cp = registry.load(ctrl_path.read_bytes())
        assert cp.valid_length == 0


class TestRestart200SizeChange:
    def test_200_with_larger_resource(self, tmp_path: Path) -> None:
        """200 on resume where new Content-Length is larger: restart, extend file."""
        from pyhaul.engine import haul

        new_body = b"AABBCCDDEE"

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(b"XXXXX")
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=5,
                    valid_length=5,
                    etag=ETag.from_canonical("old"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=5,
                )
            ),
        )

        session = MockSession()
        session.add_response(_make_200_response(new_body, etag='"new"'))

        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == new_body

    def test_200_with_smaller_resource(self, tmp_path: Path) -> None:
        """200 on resume where new Content-Length is smaller: restart, truncate."""
        from pyhaul.engine import haul

        new_body = b"AB"

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(b"XXXXXXXXXXXX")
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=12,
                    valid_length=12,
                    etag=ETag.from_canonical("old"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=12,
                )
            ),
        )

        session = MockSession()
        session.add_response(_make_200_response(new_body, etag='"new"'))

        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == new_body

    def test_200_chunked_no_truncate_during_stream(self, tmp_path: Path) -> None:
        """200 with no Content-Length: don't truncate during stream, trim at end."""
        from pyhaul.engine import haul

        new_body = b"SHORT"

        dest = tmp_path / "out.bin"
        part_path = dest.with_suffix(dest.suffix + ".part")
        ctrl_path = ctrl_path_for(part_path)

        part_path.write_bytes(b"MUCH_LONGER_OLD_DATA")
        write_atomic(
            ctrl_path,
            registry.dump(
                Checkpoint(
                    version=LATEST_VERSION,
                    start=0,
                    extent=20,
                    valid_length=20,
                    etag=ETag.from_canonical("old"),
                    block_size=8 * 1024 * 1024,
                    hashes=[],
                    tail_hash=hashlib.sha256(part_path.read_bytes()).digest(),
                    reported_length=20,
                )
            ),
        )

        session = MockSession()
        hdrs: dict[str, str] = {"ETag": '"new"'}
        session.add_response(MockResponse(200, hdrs, new_body))

        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == new_body


class TestCrashRecovery:
    def test_part_longer_than_ctrl(self, tmp_path: Path) -> None:
        """Part file has junk past valid_length from a prior interrupted write."""
        from pyhaul.engine import haul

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

        session = MockSession()
        session.add_response(_make_206_response(remaining, start=4, total=8))

        result = haul(_TEST_URL, session, dest=str(dest))

        assert isinstance(result, CompleteHaul)
        assert dest.read_bytes() == full_body


# ---------------------------------------------------------------------------
# Durability ordering
# ---------------------------------------------------------------------------


class TestDurabilityOrdering:
    def test_fdatasync_before_ctrl_write(self, tmp_path: Path) -> None:
        """The engine must fdatasync the .part fd before writing .ctrl."""
        from pyhaul.engine import haul

        body = b"A" * (2 * 1024 * 1024)
        session = MockSession()
        session.add_response(_make_206_response(body, start=0, total=len(body)))

        dest = tmp_path / "out.bin"

        call_log: list[str] = []
        real_datasync = os.fdatasync if hasattr(os, "fdatasync") else os.fsync

        def tracking_datasync(fd: int) -> None:
            call_log.append("datasync")
            real_datasync(fd)

        real_write_atomic = write_atomic

        def tracking_write_atomic(*args: object, **kwargs: object) -> None:
            call_log.append("ctrl_write")
            real_write_atomic(*args, **kwargs)  # type: ignore[arg-type]

        with (
            patch("pyhaul._engine_common.datasync", tracking_datasync),
            patch("pyhaul._engine_common.write_atomic", tracking_write_atomic),
        ):
            result = haul(
                _TEST_URL,
                session,
                dest=str(dest),
                flush_every=1 << 20,
            )

        assert isinstance(result, CompleteHaul)

        datasync_positions = [i for i, x in enumerate(call_log) if x == "datasync"]
        ctrl_positions = [i for i, x in enumerate(call_log) if x == "ctrl_write"]

        assert len(datasync_positions) >= 1, "expected at least one fdatasync call"

        for ctrl_pos in ctrl_positions:
            preceding = [d for d in datasync_positions if d < ctrl_pos]
            assert len(preceding) >= 1, f"ctrl write at position {ctrl_pos} had no preceding fdatasync"
