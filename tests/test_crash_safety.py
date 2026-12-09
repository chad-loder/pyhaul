"""Kill pyhaul at every line and check that the next run recovers.

A tracer captures the files on disk before each line that pyhaul executes.
Each distinct capture is what a killed process would leave behind. The test
restores it, lets a server offer the original content again, and requires the
download to end with exactly that content.
"""

from __future__ import annotations

import errno
import functools
import hashlib
import itertools
import sys
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any
from unittest.mock import Mock

import pytest

import pyhaul
from pyhaul import _engine_common, persist
from pyhaul._types import ControlFileError, ETag, HaulState, PartialHaulError, Url
from pyhaul.checkpoint import LATEST_VERSION, Checkpoint, registry
from pyhaul.engine import haul
from pyhaul.persist import ctrl_path_for, write_atomic
from pyhaul.transport.protocols import TransportResponse
from pyhaul.transport.types import TransportHeaders, TransportRequestOptions

_URL = Url("http://example.com/file.bin")
_PACKAGE_DIR = str(Path(pyhaul.__file__).parent)
_BLOCK = 10

_V1 = bytes(range(1, 41))
_V2 = bytes(range(101, 141))

Files = frozenset[tuple[str, bytes]]


@dataclass
class _Response:
    status_code: int
    headers: TransportHeaders
    body: bytes

    def raise_for_status(self) -> None:
        pass

    def iter_raw_bytes(self, *, chunk_size: int) -> Generator[bytes]:
        for i in range(0, len(self.body), chunk_size):
            yield self.body[i : i + chunk_size]


@dataclass
class _Server:
    """Serves *content*, ignoring ``If-Range``, and ``Range`` too if *ignore_range*."""

    content: bytes
    etag: str
    ignore_range: bool = False

    def prepare_headers(self, headers: TransportHeaders) -> TransportHeaders:
        return headers

    @contextmanager
    def stream_get(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> Generator[TransportResponse]:
        start = int(headers["Range"].removeprefix("bytes=").removesuffix("-"))
        total = len(self.content)
        status, body, extra = 206, self.content[start:], {"Content-Range": f"bytes {start}-{total - 1}/{total}"}
        if self.ignore_range:
            status, body, extra = 200, self.content, {}
        elif start >= total:
            status, body, extra = 416, b"", {"Content-Range": f"bytes */{total}"}
        response_headers = {"ETag": self.etag, "Content-Length": str(len(body)), **extra}
        yield _Response(status, TransportHeaders.from_mapping(response_headers), body)

    @contextmanager
    def stream_head(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> Generator[TransportResponse]:
        raise RuntimeError("haul() does not send HEAD")


def _haul_until_done(server: _Server, dest: Path) -> None:
    for _ in range(3):
        try:
            haul(_URL, server, dest=dest, chunk_size=4, flush_every=8)
        except (PartialHaulError, ControlFileError):
            continue
        return
    pytest.fail("download did not recover after 3 attempts")


def _stage(directory: Path, part: bytes | None, valid_length: int) -> Path:
    """Write a checkpoint for ``_V1`` at *valid_length*, and *part* as its ``.part`` file."""
    dest = directory / "out.bin"
    part_path = directory / "out.bin.part"
    if part is not None:
        part_path.write_bytes(part)
    full_blocks = valid_length // _BLOCK
    tail = _V1[full_blocks * _BLOCK : valid_length]
    cp = Checkpoint(
        version=LATEST_VERSION,
        start=0,
        extent=len(_V1),
        valid_length=valid_length,
        etag=ETag.from_canonical('"v1"'),
        block_size=_BLOCK,
        hashes=[hashlib.sha256(_V1[i * _BLOCK : (i + 1) * _BLOCK]).digest() for i in range(full_blocks)],
        tail_hash=hashlib.sha256(tail).digest() if tail else None,
        reported_length=len(_V1),
    )
    write_atomic(ctrl_path_for(part_path), registry.dump(cp))
    return dest


def _capture_every_line(directory: Path, run: Callable[[], None]) -> set[Files]:
    captures: set[Files] = set()

    def trace(frame: FrameType, event: str, _arg: object) -> Any:
        if not frame.f_code.co_filename.startswith(_PACKAGE_DIR):
            return None
        if event == "line":
            captures.add(frozenset((p.name, p.read_bytes()) for p in directory.iterdir()))
        return trace

    previous = sys.gettrace()
    sys.settrace(trace)
    try:
        run()
    finally:
        sys.settrace(previous)
    return captures


@pytest.mark.parametrize(
    ("part", "valid_length", "server"),
    [
        pytest.param(_V1[:20], 20, _Server(_V1, '"v1"'), id="resume"),
        pytest.param(_V1, 40, _Server(_V1, '"v1"'), id="already-complete"),
        pytest.param(_V1 + b"junk", 40, _Server(_V1, '"v1"'), id="already-complete-with-junk"),
        pytest.param(None, 20, _Server(_V1, '"v1"'), id="part-missing"),
        pytest.param(_V1[:8], 20, _Server(_V1, '"v1"'), id="part-short"),
        pytest.param(_V1[:20] + b"XXXXX", 25, _Server(_V1, '"v1"'), id="part-tail-damaged"),
        pytest.param(_V1[:20], 20, _Server(_V2, '"v2"'), id="changed-206"),
        pytest.param(_V1[:20], 20, _Server(_V2, '"v2"', ignore_range=True), id="changed-200"),
        pytest.param(_V1[:20], 20, _Server(_V2[:15], '"v2"', ignore_range=True), id="changed-200-shorter"),
        pytest.param(_V1[:20], 20, _Server(_V2 * 2, '"v2"', ignore_range=True), id="changed-200-longer"),
    ],
)
def test_killed_at_any_line_recovers(tmp_path: Path, part: bytes | None, valid_length: int, server: _Server) -> None:
    """The content changes back to ``_V1`` after the crash, so a stale
    checkpoint looks valid to the server and only pyhaul can reject it."""
    first = tmp_path / "first"
    first.mkdir()
    dest = _stage(first, part, valid_length)

    captures = _capture_every_line(first, lambda: _haul_until_done(server, dest))
    assert dest.read_bytes() == server.content
    assert len(captures) > 1

    for i, files in enumerate(captures):
        crashed = tmp_path / str(i)
        crashed.mkdir()
        for name, data in files:
            (crashed / name).write_bytes(data)
        recovered = crashed / "out.bin"
        if recovered.exists():
            assert recovered.read_bytes() == server.content, "dest must only ever hold a complete file"
            recovered.unlink()  # Windows can't rename .part over an existing file

        _haul_until_done(_Server(_V1, '"v1"'), recovered)
        assert recovered.read_bytes() == _V1, sorted(files)


def _interrupt_at_line(number: int, run: Callable[[], object]) -> bool:
    """Press Ctrl-C before the given line that pyhaul executes; False if it finished first."""
    left = number

    def trace(frame: FrameType, event: str, _arg: object) -> Any:
        nonlocal left
        if not frame.f_code.co_filename.startswith(_PACKAGE_DIR):
            return None
        if event == "line":
            left -= 1
            if left == 0:
                raise KeyboardInterrupt
        return trace

    previous = sys.gettrace()
    sys.settrace(trace)
    try:
        run()
    except KeyboardInterrupt:
        return True
    finally:
        sys.settrace(previous)
    return False


@pytest.mark.skipif(
    sys.platform == "win32", reason="an interrupt can leave .part open, and Windows can't rename it then"
)
@pytest.mark.filterwarnings("ignore:unclosed file:ResourceWarning")
def test_interrupted_at_any_line_keeps_progress(tmp_path: Path) -> None:
    """Saving on the way out must not replace a good checkpoint with a wrong one."""
    server = _Server(_V1, '"v1"')
    interrupted = 0
    for number in itertools.count(1):
        directory = tmp_path / str(number)
        directory.mkdir()
        dest = _stage(directory, _V1[:20], 20)
        download = functools.partial(haul, _URL, server, dest=dest, chunk_size=4, flush_every=8)
        if not _interrupt_at_line(number, download):
            break
        interrupted += 1
        if not dest.exists():
            saved = registry.load(ctrl_path_for(directory / "out.bin.part").read_bytes())
            assert saved.valid_length >= 20
        download()
        assert dest.read_bytes() == _V1
    assert interrupted > 100


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
def test_callback_error_keeps_every_byte(tmp_path: Path, error: type[BaseException]) -> None:
    def stop(state: HaulState) -> None:
        if state.valid_length == 12:
            raise error

    dest = tmp_path / "out.bin"
    with pytest.raises(error):
        haul(_URL, _Server(_V1, '"v1"'), dest=dest, chunk_size=4, on_progress=stop)

    assert registry.load((tmp_path / "out.bin.part.ctrl").read_bytes()).valid_length == 12


def test_failed_sync_is_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second sync of a file can succeed although the first one lost its data."""
    results = [OSError(errno.EIO, "disk error"), None]
    monkeypatch.setattr(_engine_common, "datasync", Mock(side_effect=results))

    with pytest.raises(OSError, match="disk error"):
        haul(_URL, _Server(_V1, '"v1"'), dest=tmp_path / "out.bin", chunk_size=4, flush_every=8)

    assert not (tmp_path / "out.bin.part.ctrl").exists()


@pytest.mark.parametrize("valid_length", [0, 20, 25], ids=["nothing-saved", "full-blocks", "partial-block"])
def test_damaged_checkpoint_never_gives_a_wrong_file(tmp_path: Path, valid_length: int) -> None:
    """``.part`` already has its full size, so its length can't expose a wrong cursor."""
    part = _V1[:valid_length].ljust(len(_V1), b"\0")
    dest = _stage(tmp_path, part, valid_length)
    part_path = tmp_path / "out.bin.part"
    ctrl_path = ctrl_path_for(part_path)
    intact = ctrl_path.read_bytes()

    for i in range(len(intact)):
        for flip in (*(1 << bit for bit in range(8)), intact[i]):
            if not flip:
                continue
            damaged = bytearray(intact)
            damaged[i] ^= flip
            ctrl_path.write_bytes(damaged)
            part_path.write_bytes(part)
            dest.unlink(missing_ok=True)
            _haul_until_done(_Server(_V1, '"v1"'), dest)
            assert dest.read_bytes() == _V1, f"byte {i}: {intact[i]:#x} changed to {damaged[i]:#x}"


@pytest.mark.parametrize("part", [None, _V1[:8], _V1[:20]], ids=["missing", "short", "intact"])
def test_starting_over_syncs_checkpoint_removal_before_part_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, part: bytes | None
) -> None:
    """Without the directory sync, a power cut could bring the old checkpoint
    back after ``.part`` was overwritten."""
    dest = _stage(tmp_path, part, 20)
    part_path = tmp_path / "out.bin.part"
    ctrl_path = ctrl_path_for(part_path)
    at_sync: list[tuple[bool, bytes | None]] = []

    def record(_directory: Path) -> None:
        at_sync.append((ctrl_path.exists(), part_path.read_bytes() if part_path.exists() else None))

    monkeypatch.setattr(persist, "fsync_dir", record)
    haul(_URL, _Server(_V2, '"v2"', ignore_range=True), dest=dest)

    assert at_sync[0] == (False, part)


def test_directory_is_synced_after_a_download_without_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the sync, a power cut could undo the rename to dest."""
    dest = tmp_path / "out.bin"
    at_sync: list[tuple[Path, bool]] = []
    monkeypatch.setattr(_engine_common, "fsync_dir", lambda directory: at_sync.append((directory, dest.exists())))
    haul(_URL, _Server(_V1, '"v1"'), dest=dest)

    assert at_sync == [(tmp_path, True)]


def test_trimmed_file_is_synced_before_it_reaches_dest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the sync, a power cut could leave junk at the end of dest."""
    dest = _stage(tmp_path, _V1 + b"junk", 40)
    synced_sizes: list[int] = []
    part_path = tmp_path / "out.bin.part"

    def record(_fd: int) -> None:
        synced_sizes.append(part_path.stat().st_size)

    monkeypatch.setattr(_engine_common, "datasync", record)
    haul(_URL, _Server(_V1, '"v1"'), dest=dest)

    assert synced_sizes[-1:] == [len(_V1)]
    assert dest.read_bytes() == _V1
