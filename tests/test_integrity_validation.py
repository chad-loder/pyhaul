import hashlib
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

import pytest

from pyhaul._types import (
    ControlFileError,
    ETag,
    HaulState,
    Url,
)
from pyhaul.checkpoint import LATEST_VERSION, Checkpoint, registry
from pyhaul.engine import haul
from pyhaul.persist import ctrl_path_for, write_atomic
from pyhaul.transport.protocols import TransportResponse
from pyhaul.transport.types import TransportHeaders, TransportRequestOptions

_TEST_URL = Url("http://example.com/file.bin")


class MockResponse:
    def __init__(self, status_code: int, headers: dict[str, str], body: bytes):
        self.status_code = status_code
        self.headers = TransportHeaders.from_mapping(headers)
        self._body = body

    def raise_for_status(self) -> None:
        pass

    def iter_raw_bytes(self, *, chunk_size: int) -> Iterator[bytes]:
        yield self._body


class MockSession:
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
        self.requests.append({"url": url, "headers": dict(headers), "options": options})
        idx = self._call_index
        self._call_index += 1
        yield self.responses[idx]

    @contextmanager
    def stream_head(
        self,
        url: Url,
        *,
        headers: Mapping[str, str],
        options: TransportRequestOptions | None = None,
    ) -> Generator[TransportResponse]:
        raise RuntimeError("MockSession.stream_head is not used by integrity tests")


def _make_206_response(body: bytes, start: int, total: int | None, etag: str = '"test"') -> MockResponse:
    end = start + len(body) - 1
    total_str = str(total) if total is not None else "*"
    hdrs: dict[str, str] = {
        "Content-Range": f"bytes {start}-{end}/{total_str}",
        "Content-Length": str(len(body)),
        "ETag": etag,
    }
    return MockResponse(206, hdrs, body)


def _get_hash(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def test_resume_tail_corruption_detected(tmp_path: Path) -> None:
    """
    CONFIRMATION: If the tail of the .part file is corrupted, the engine
    now detects it via the tail_hash and raises ControlFileError.
    """
    dest = tmp_path / "out.bin"
    part_path = dest.with_suffix(dest.suffix + ".part")
    ctrl_path = ctrl_path_for(part_path)

    # 1. Simulate a download with 1 full block (10 bytes) and a partial tail (5 bytes)
    block1 = b"0123456789"
    tail_good = b"ABCDE"
    tail_bad = b"AXCXE"  # Corrupted on disk
    to_arrive = b"FGHIJ"

    part_path.write_bytes(block1 + tail_bad)

    cp = Checkpoint(
        version=LATEST_VERSION,
        start=0,
        extent=20,
        valid_length=15,
        etag=ETag.from_canonical("v1"),
        block_size=10,
        hashes=[_get_hash(block1)],
        tail_hash=_get_hash(tail_good),  # ctrl records the good tail hash
        reported_length=20,
    )
    write_atomic(ctrl_path, registry.dump(cp))

    # 2. Resume
    full_body = block1 + tail_good + to_arrive
    session = RangeSession(full_body)
    state = HaulState(valid_length=15)

    with pytest.raises(ControlFileError, match="integrity error: local tail corruption detected"):
        haul(_TEST_URL, session, dest=str(dest), state=state)
    assert state.valid_length == 0

    # 3. The checkpoint was reset, so a retry starts over
    haul(_TEST_URL, session, dest=str(dest))
    assert dest.read_bytes() == full_body


@pytest.mark.parametrize(
    ("valid_length", "damaged_byte"),
    [
        pytest.param(10, 3, id="resume-at-block-boundary"),
        pytest.param(20, 3, id="complete-first-block"),
        pytest.param(20, 13, id="complete-last-block"),
        pytest.param(18, 3, id="complete-with-partial-block"),
    ],
)
def test_damaged_full_block_is_detected(tmp_path: Path, valid_length: int, damaged_byte: int) -> None:
    """A resume checks the last block, and a 416 for a complete file checks all of them."""
    body = b"0123456789ABCDEFGHIJ"[: max(valid_length, 18)]
    dest = tmp_path / "out.bin"
    part_path = dest.with_suffix(dest.suffix + ".part")
    saved = bytearray(body[:valid_length])
    saved[damaged_byte] ^= 1
    part_path.write_bytes(saved)
    full_blocks, tail_length = divmod(valid_length, 10)
    cp = Checkpoint(
        version=LATEST_VERSION,
        start=0,
        extent=len(body),
        valid_length=valid_length,
        etag=ETag.from_canonical('"v1"'),
        block_size=10,
        hashes=[_get_hash(body[i * 10 : (i + 1) * 10]) for i in range(full_blocks)],
        tail_hash=_get_hash(body[full_blocks * 10 : valid_length]) if tail_length else None,
        reported_length=len(body),
    )
    write_atomic(ctrl_path_for(part_path), registry.dump(cp))
    session = RangeSession(body)

    with pytest.raises(ControlFileError, match="integrity error"):
        haul(_TEST_URL, session, dest=dest)
    assert not dest.exists()

    haul(_TEST_URL, session, dest=dest)
    assert dest.read_bytes() == body


class RangeSession(MockSession):
    """Serves *content* according to the request's ``Range`` header."""

    def __init__(self, content: bytes) -> None:
        super().__init__()
        self.content = content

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
        if start >= total:
            yield MockResponse(416, {"Content-Range": f"bytes */{total}"}, b"")
        else:
            yield _make_206_response(self.content[start:], start=start, total=total, etag='"v1"')


@pytest.mark.parametrize("valid_length", [15, 10, 20], ids=["mid-block", "block-boundary", "already-complete"])
@pytest.mark.parametrize("part_size", [None, 8], ids=["missing", "short"])
def test_missing_or_short_part_file_starts_over(tmp_path: Path, valid_length: int, part_size: int | None) -> None:
    """If .part holds fewer bytes than the checkpoint records, the download
    starts from byte 0 instead of failing or leaving a gap."""
    body = b"0123456789ABCDEFGHIJ"
    dest = tmp_path / "out.bin"
    part_path = dest.with_suffix(dest.suffix + ".part")
    ctrl_path = ctrl_path_for(part_path)

    if part_size is not None:
        part_path.write_bytes(body[:part_size])

    full_blocks = valid_length // 10
    cp = Checkpoint(
        version=LATEST_VERSION,
        start=0,
        extent=len(body),
        valid_length=valid_length,
        etag=ETag.from_canonical("v1"),
        block_size=10,
        hashes=[_get_hash(body[i * 10 : (i + 1) * 10]) for i in range(full_blocks)],
        reported_length=len(body),
    )
    write_atomic(ctrl_path, registry.dump(cp))

    haul(_TEST_URL, RangeSession(body), dest=str(dest))
    assert dest.read_bytes() == body
