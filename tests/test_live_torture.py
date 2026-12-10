"""HTTP edge-case and pathology tests for the single-range download engine."""

from __future__ import annotations

import gzip
import hashlib
import socket
from typing import TYPE_CHECKING

import pytest

from pyhaul._types import (
    CompleteHaul,
    HashBuilder,
    HaulError,
    HaulState,
    PartialHaulError,
    ServerMisconfiguredError,
    parse_url,
)
from pyhaul.checkpoint import LATEST_VERSION, Checkpoint, registry
from pyhaul.persist import write_atomic
from pyhaul.transport.errors import TransportUnsupportedError
from tests.conftest import Request, ServerState, deterministic
from tests.live_backends import impit_raw_body

if TYPE_CHECKING:
    from tests.conftest import HttpTest


def _get_expected_hash(payload: bytes, block_size: int = 8 * 1024 * 1024) -> str:
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        tmp.write(payload)
        tmp_path = Path(tmp.name)
    try:
        return HashBuilder.hash_file(tmp_path, block_size=block_size)
    finally:
        tmp_path.unlink()


# ---------------------------------------------------------------------------
# Pathology 1: Mid-body connection reset on 206
# ---------------------------------------------------------------------------


def test_short_read_on_206_raises_partial(http: HttpTest) -> None:
    """Server sends headers claiming full range, then closes the socket
    halfway through.  Must raise PartialHaulError (not a raw transport exception)."""
    data = deterministic(4 * 1024, seed=3)
    http.serve(data).truncate_206_body_after(len(data) // 2)

    with pytest.raises(PartialHaulError):
        http.haul()

    assert not http.dest.exists(), "dest must not exist after truncated 206"


# ---------------------------------------------------------------------------
# Pathology 2: 200 fallback that dies mid-stream
# ---------------------------------------------------------------------------


def test_200_truncated_mid_stream_raises_partial(http: HttpTest) -> None:
    """Server returns 200 (Range ignored) then closes mid-body.
    Must raise PartialHaulError (not a raw transport exception)."""
    data = deterministic(8 * 1024, seed=5)
    http.serve(data).force_200().truncate_200_body_after(len(data) // 2)

    with pytest.raises(PartialHaulError):
        http.haul()

    assert not http.dest.exists()


# ---------------------------------------------------------------------------
# Pathology 2b: Truncate-then-resume round trip (206)
# ---------------------------------------------------------------------------


def test_206_truncation_then_resume_completes(http: HttpTest) -> None:
    """Server truncates the first request mid-body.  Second call resumes
    from the checkpoint and completes.  This is the core retry contract:
    callers only need ``except PartialHaulError``."""
    data = deterministic(16 * 1024, seed=42)
    http.serve(data).truncate_206_body_after(len(data) // 2)

    with pytest.raises(PartialHaulError):
        http.haul()

    assert not http.dest.exists()
    assert http.part_path.exists(), ".part file should survive for resume"

    # Remove truncation; second call should resume and complete.
    http._state.truncate_206_body_at = None
    http.serve(data)
    result = http.haul()
    assert isinstance(result, CompleteHaul)
    assert result.sha256 == _get_expected_hash(data)
    assert http.output == data


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br", "zstd"])
def test_content_encoded_body_is_saved_as_served_across_resume(http: HttpTest, encoding: str) -> None:
    """A server that ignores ``Accept-Encoding: identity`` and labels its bytes
    with a ``Content-Encoding`` gets them saved verbatim: ranges and lengths
    refer to the encoded bytes, so a client that decoded them would corrupt the
    resume and the hash. Only the gzip body is valid compressed data; the
    others are bytes no decoder accepts, so any decoding attempt fails loudly."""
    raw = deterministic(64 * 1024, seed=7)
    data = gzip.compress(raw, mtime=0) if encoding == "gzip" else raw
    http.serve(data).send_content_encoding(encoding).truncate_206_body_after(len(data) // 3)

    if http.backend.startswith("impit") and not impit_raw_body():
        with pytest.raises(TransportUnsupportedError, match=encoding):
            http.haul()
        return

    with pytest.raises(PartialHaulError):
        http.haul()

    http._state.truncate_206_body_at = None
    result = http.haul()
    assert isinstance(result, CompleteHaul)
    assert http.output == data
    assert result.sha256 == _get_expected_hash(data)


def test_206_repeated_truncation_then_resume(http: HttpTest) -> None:
    """Server truncates the first *two* requests.  Third call succeeds.
    Validates that the checkpoint advances across multiple partial hauls."""
    data = deterministic(16 * 1024, seed=99)
    http.serve(data).truncate_206_body_after(len(data) // 4)

    for _ in range(2):
        with pytest.raises(PartialHaulError):
            http.haul()
        assert not http.dest.exists()
        assert http.part_path.exists()

    http._state.truncate_206_body_at = None
    http.serve(data)
    result = http.haul()
    assert isinstance(result, CompleteHaul)
    assert result.sha256 == _get_expected_hash(data)
    assert http.output == data


def test_200_truncation_restarts_from_zero(http: HttpTest) -> None:
    """When the server ignores Range (200 fallback) and truncates, no
    checkpoint can be reused — the retry must restart from zero and still
    complete."""
    data = deterministic(8 * 1024, seed=77)
    http.serve(data).force_200().truncate_200_body_after(len(data) // 2)

    with pytest.raises(PartialHaulError):
        http.haul()
    assert not http.dest.exists()

    http._state.truncate_200_body_at = None
    result = http.haul()
    assert isinstance(result, CompleteHaul)
    assert result.sha256 == _get_expected_hash(data)
    assert http.output == data


# ---------------------------------------------------------------------------
# Pathology 2c: ETag length that leaves no padding in the checkpoint
# ---------------------------------------------------------------------------


def test_resume_with_nginx_etag_continues_from_cursor(http: HttpTest) -> None:
    """nginx ETags for files from 256 MiB to 4 GiB are 19 characters, quotes
    included, so the checkpoint needs no alignment padding.  Resume must
    request the remaining bytes, not start over."""
    data = deterministic(4 * 1024, seed=7)
    half = len(data) // 2
    etag = '"6b0ef1f0-4f754000"'

    http.serve(data).set_etag(etag)
    http.part_path.parent.mkdir(parents=True, exist_ok=True)
    http.part_path.write_bytes(data[:half])
    _write_synthetic_ctrl(
        http, valid_length=half, extent=len(data), etag=etag, tail_hash=hashlib.sha256(data[:half]).digest()
    )

    ranges: list[tuple[int, int] | None] = []

    def record_range(req: Request, _state: ServerState) -> None:
        ranges.append(req.range)

    http.before_each(record_range)

    result = http.haul()
    assert isinstance(result, CompleteHaul)
    assert ranges == [(half, len(data) - 1)]
    assert result.sha256 == _get_expected_hash(data)
    assert http.output == data


# ---------------------------------------------------------------------------
# Pathology 3: Resume after server file shrank → 416
# ---------------------------------------------------------------------------


def _write_synthetic_ctrl(
    http: HttpTest,
    *,
    valid_length: int,
    extent: int,
    etag: str = "test-etag",
    tail_hash: bytes | None = None,
) -> None:
    """Stage a .ctrl as if a prior haul wrote ``valid_length`` bytes."""
    from pyhaul.etag import parse_etag

    cp = Checkpoint(
        version=LATEST_VERSION,
        start=0,
        extent=extent,
        valid_length=valid_length,
        etag=parse_etag(etag),
        block_size=8 * 1024 * 1024,
        hashes=[],
        tail_hash=tail_hash or hashlib.sha256(http.part_path.read_bytes()).digest(),
        reported_length=extent,
    )
    http.ctrl_path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(http.ctrl_path, registry.dump(cp))


def test_416_after_shrink_resets_and_recovers(http: HttpTest) -> None:
    """File shrinks between haul() calls.  First resume gets 416 (range
    past EOF), engine resets checkpoint (PartialHaulError).  Second call
    starts fresh and succeeds."""
    original = deterministic(8 * 1024, seed=6)
    shrunk = deterministic(2 * 1024, seed=7)

    # Stage a partial download of the "original" content.
    http.serve(original)
    http.part_path.parent.mkdir(parents=True, exist_ok=True)
    http.part_path.write_bytes(original)
    _write_synthetic_ctrl(http, valid_length=len(original), extent=len(original))

    # Server now has the smaller file.
    http.serve(shrunk)

    with pytest.raises(PartialHaulError):
        http.haul()

    # Second call starts fresh (checkpoint was reset).
    r2 = http.haul()
    assert isinstance(r2, CompleteHaul)
    assert r2.sha256 == _get_expected_hash(shrunk)
    assert http.output == shrunk


# ---------------------------------------------------------------------------
# Pathology 4: Resume after ETag change → 200 restart
# ---------------------------------------------------------------------------


def test_resume_after_etag_change_restarts_from_zero(http: HttpTest) -> None:
    """First haul partially completes.  Server changes content + ETag.
    Resume sends If-Range with the old ETag; server ignores Range and
    returns 200 with the new content.  Engine restarts from byte 0."""
    v1 = deterministic(4 * 1024, seed=10)
    v2 = deterministic(4 * 1024, seed=11)
    half = len(v1) // 2

    http.serve(v1).set_etag('"v1"')
    http.part_path.parent.mkdir(parents=True, exist_ok=True)
    http.part_path.write_bytes(v1[:half])
    _write_synthetic_ctrl(http, valid_length=half, extent=len(v1), etag='"v1"')

    # Server swaps to v2.  With force_200 set, the stdlib handler returns
    # 200 (Range not honored) whenever If-Range doesn't match.
    def swap_to_v2(_req: Request, state: ServerState) -> None:
        state.content = v2
        state.etag = '"v2"'
        state.force_200_enabled = True

    http.before_each(swap_to_v2)

    result = http.haul()
    assert isinstance(result, CompleteHaul)
    assert result.sha256 == _get_expected_hash(v2)
    assert http.output == v2


# ---------------------------------------------------------------------------
# Pathology 4b: Resource changed, server ignores If-Range
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("v2_size", "v1_etag", "v2_etag"),
    [
        pytest.param(6 * 1024, "", "", id="size-no-etag"),
        pytest.param(6 * 1024, 'W/"v1"', 'W/"v1"', id="size-weak-etag"),
        pytest.param(6 * 1024, '"v1"', '"v1"', id="size-strong-etag"),
        pytest.param(2 * 1024, "", "", id="size-equals-cursor-416"),
        pytest.param(4 * 1024, '"v1"', '"v2"', id="strong-etag-changed"),
        pytest.param(4 * 1024, "v1", "v2", id="unquoted-etag-changed"),
        pytest.param(4 * 1024, '"v1"', "", id="strong-etag-gone"),
        pytest.param(4 * 1024, 'W/"v1"', 'W/"v2"', id="weak-etag-changed"),
        pytest.param(4 * 1024, 'W/"v1"', '"v2"', id="weak-etag-became-strong"),
        pytest.param(4 * 1024, 'W/"v1"', "", id="weak-etag-gone"),
    ],
)
def test_changed_resource_resets_and_recovers(http: HttpTest, v2_size: int, v1_etag: str, v2_etag: str) -> None:
    """Content changes between haul() calls and the server still honors
    Range.  The resume must discard the old bytes (PartialHaulError), and
    the next call must download the new content from byte 0."""
    v1 = deterministic(4 * 1024, seed=12)
    v2 = deterministic(v2_size, seed=13)
    half = len(v1) // 2

    http.part_path.parent.mkdir(parents=True, exist_ok=True)
    http.part_path.write_bytes(v1[:half])
    _write_synthetic_ctrl(http, valid_length=half, extent=len(v1), etag=v1_etag)
    http.serve(v2).set_etag(v2_etag)

    with pytest.raises(PartialHaulError):
        http.haul()
    assert not http.dest.exists()
    assert http.read_ctrl().valid_length == 0

    result = http.haul()
    assert isinstance(result, CompleteHaul)
    assert result.sha256 == _get_expected_hash(v2)
    assert http.output == v2


def test_resume_continues_when_weak_etag_becomes_strong(http: HttpTest) -> None:
    """``W/"v1"`` and ``"v1"`` name the same content, so resume keeps the
    bytes already on disk."""
    data = deterministic(4 * 1024, seed=14)
    half = len(data) // 2

    http.serve(data).set_etag('"v1"')
    http.part_path.parent.mkdir(parents=True, exist_ok=True)
    http.part_path.write_bytes(data[:half])
    _write_synthetic_ctrl(http, valid_length=half, extent=len(data), etag='W/"v1"')

    result = http.haul()
    assert isinstance(result, CompleteHaul)
    assert http.output == data


# ---------------------------------------------------------------------------
# Pathology 4c: Unusual and invalid ETags, server compares If-Range exactly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("etag", "expected_if_range"),
    [
        # Valid (RFC 9110 section 8.8.3): etagc is %x21 / %x23-7E / %x80-FF.
        pytest.param('"a\\b"', '"a\\b"', id="backslash"),
        pytest.param('"a\\\\b"', '"a\\\\b"', id="two-backslashes"),
        pytest.param('"!#,~"', '"!#,~"', id="punctuation"),
        pytest.param('""', '""', id="empty"),
        pytest.param('"\xe9"', None, id="latin-1-byte"),
        pytest.param('"\xe2\x98\x83"', None, id="utf-8-bytes"),
        # Invalid, so it can't be sent back (section 2.2).
        pytest.param("abc", None, id="unquoted"),
        pytest.param('"a b"', None, id="space"),
    ],
)
def test_resume_with_unusual_etag(http: HttpTest, etag: str, expected_if_range: str | None) -> None:
    """Resume must fetch only the missing bytes. ``If-Range`` carries a valid
    ASCII tag exactly as received; HTTP clients disagree on how to decode and
    encode other bytes, so those tags are only compared with the response."""
    data = deterministic(3 * 1024 * 1024, seed=15)
    http.serve(data).set_etag(etag).exact_if_range().truncate_206_body_after(2 * 1024 * 1024)

    with pytest.raises(PartialHaulError):
        http.haul()
    saved = http.read_ctrl().valid_length
    assert saved > 0

    http._state.truncate_206_body_at = None
    state = HaulState()
    result = http.haul(state=state)
    assert isinstance(result, CompleteHaul)
    assert http.output == data
    assert state.bytes_read == len(data) - saved
    assert http._state.if_range_headers == [None, expected_if_range]


# ---------------------------------------------------------------------------
# Pathology 5: Resume without ETag → no If-Range sent
# ---------------------------------------------------------------------------


def test_resume_without_etag_still_works(http: HttpTest) -> None:
    """When the original download had no ETag, resume sends Range but
    omits If-Range.  The server honors the Range and returns 206."""
    data = deterministic(8 * 1024, seed=20)
    half = len(data) // 2

    # The ctrl records an empty ETag so the engine skips If-Range; the
    # server's own ETag is irrelevant to that decision.
    http.serve(data).set_etag('"test-etag"')

    http.part_path.parent.mkdir(parents=True, exist_ok=True)
    http.part_path.write_bytes(data[:half])
    _write_synthetic_ctrl(http, valid_length=half, extent=len(data), etag="")

    result = http.haul()
    assert isinstance(result, CompleteHaul)
    assert result.sha256 == _get_expected_hash(data)
    assert http.output == data


# ---------------------------------------------------------------------------
# Pathology 6: Clean fresh download via 206 (baseline / sanity)
# ---------------------------------------------------------------------------


def test_fresh_download_206(http: HttpTest) -> None:
    """Happy path: server supports Range, returns 206 for the full
    range, download completes in one call."""
    data = deterministic(16 * 1024, seed=30)
    http.serve(data)

    result = http.haul()
    assert isinstance(result, CompleteHaul)
    assert result.sha256 == _get_expected_hash(data)
    assert http.output == data
    assert not http.part_path.exists(), ".part should be renamed to dest"
    assert not http.ctrl_path.exists(), ".ctrl should be cleaned up"


# ---------------------------------------------------------------------------
# Pathology 7: 206 with lie about total length
# ---------------------------------------------------------------------------


def test_on_progress_reports_length_and_position_before_the_body(http: HttpTest) -> None:
    """The first call carries the total and the resume position, with no bytes read yet."""
    data = deterministic(4 * 1024, seed=43)
    half = len(data) // 2
    http.serve(data).set_etag('"v1"')
    http.part_path.parent.mkdir(parents=True, exist_ok=True)
    http.part_path.write_bytes(data[:half])
    _write_synthetic_ctrl(http, valid_length=half, extent=len(data), etag='"v1"')

    seen: list[tuple[int, int, int | None]] = []
    http.haul(on_progress=lambda s: seen.append((s.bytes_read, s.valid_length, s.reported_length)))

    assert seen[0] == (0, half, len(data))
    assert seen[-1] == (half, len(data), len(data))
    assert http.output == data


@pytest.mark.parametrize("leftover", [None, b"junk"])
def test_empty_file_answered_with_416(http: HttpTest, leftover: bytes | None) -> None:
    """The server answers ``Range: bytes=0-`` on an empty file with 416 and ``bytes */0``."""
    http.serve(b"")
    if leftover is not None:
        http.part_path.parent.mkdir(parents=True, exist_ok=True)
        http.part_path.write_bytes(leftover)

    http.haul()
    assert http.output == b""
    assert not http.part_path.exists()


def test_file_that_became_empty_is_replaced(http: HttpTest) -> None:
    """The file shrank to nothing between two attempts."""
    http.serve(b"")
    http.part_path.parent.mkdir(parents=True, exist_ok=True)
    http.part_path.write_bytes(b"old")
    _write_synthetic_ctrl(http, valid_length=3, extent=6, etag='"v1"')

    with pytest.raises(PartialHaulError):
        http.haul()
    http.haul()
    assert http.output == b""


@pytest.mark.parametrize("saved", [0, 3])
def test_bare_416_is_retried_without_range(http: HttpTest, saved: int) -> None:
    """S3 answers a range of an empty file with a 416 that has no ``Content-Range``.

    The caller's own ``Range`` must not be sent in place of pyhaul's.
    """
    ranges: list[tuple[int, int] | None] = []
    http.serve(b"").before_each(lambda req, _state: ranges.append(req.range))
    http._state.omit_416_content_range = True
    if saved:
        http.part_path.parent.mkdir(parents=True, exist_ok=True)
        http.part_path.write_bytes(b"old")
        _write_synthetic_ctrl(http, valid_length=saved, extent=6, etag='"v1"')

    with pytest.raises(PartialHaulError):
        http.haul(headers={"range": "bytes=1-"})
    assert not http.dest.exists()
    http.haul(headers={"range": "bytes=1-"})

    assert ranges == [(saved, -1), None]
    assert http.output == b""
    assert not http.part_path.exists()


def test_bare_416_for_nonempty_file_downloads_it_on_retry(http: HttpTest) -> None:
    """The saved bytes run past the end of a file that shrank but isn't empty."""
    http.serve(b"ab")
    http._state.omit_416_content_range = True
    http.part_path.parent.mkdir(parents=True, exist_ok=True)
    http.part_path.write_bytes(b"old")
    _write_synthetic_ctrl(http, valid_length=3, extent=6, etag='"v1"')

    with pytest.raises(PartialHaulError):
        http.haul()
    http.haul()
    assert http.output == b"ab"


def test_body_longer_than_total_length_is_rejected(http: HttpTest) -> None:
    """The server sends more bytes than ``/TOTAL`` announced. The file must not
    be delivered, and the next haul must start over."""
    data = deterministic(3 * 1024 * 1024, seed=41)
    http.serve(data).lie_about_total_length_on_206(2 * 1024 * 1024)

    with pytest.raises(ServerMisconfiguredError, match="more than"):
        http.haul(flush_every=64 * 1024)
    assert not http.dest.exists()
    assert http.read_ctrl().valid_length == 0

    http._state.lie_206_total_length = None
    http.haul()
    assert http.output == data


def test_probe_does_not_download_body_when_range_is_ignored(http: HttpTest) -> None:
    """The server answers ``Range: bytes=0-0`` with the whole file, but stalls after one byte."""
    http.serve(b"data").force_200()
    http._state.stall_200_body = True

    assert http.probe().total_length == 4
    assert not http._state.client_waited_for_body


def test_probe_works_when_server_drops_head(http: HttpTest) -> None:
    def drop_head(req: Request, _state: ServerState) -> None:
        if req.method == "HEAD":
            raise ConnectionAbortedError

    http.serve(b"data").before_each(drop_head)
    result = http.probe()
    assert result.total_length == 4
    assert result.head_status_code is None


def test_probe_raises_the_clients_own_error(http: HttpTest) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        http.url = parse_url(f"http://127.0.0.1:{s.getsockname()[1]}/")
    with pytest.raises(Exception) as ei:
        http.probe()
    assert not isinstance(ei.value, HaulError)


def test_206_total_length_lie_detected_on_resume(http: HttpTest) -> None:
    """Server lies about /TOTAL in Content-Range on a resume attempt.

    A /TOTAL that differs from the checkpoint means the resource changed,
    so the engine resets the checkpoint → PartialHaulError.  A second haul
    without the lie recovers cleanly.
    """
    data = deterministic(4 * 1024, seed=40)
    half = len(data) // 2
    fake_total = len(data) * 2

    http.serve(data).set_etag('"v1"')

    http.part_path.parent.mkdir(parents=True, exist_ok=True)
    http.part_path.write_bytes(data[:half])
    _write_synthetic_ctrl(http, valid_length=half, extent=len(data), etag='"v1"')

    http.lie_about_total_length_on_206(fake_total)

    r1: PartialHaulError | None = None
    with pytest.raises(PartialHaulError) as exc_info:
        http.haul()
    r1 = exc_info.value
    assert r1 is not None, "lying /TOTAL should cause PartialHaulError"

    # Remove the lie; second haul should complete cleanly.
    http._state.lie_206_total_length = None
    r2 = http.haul()
    assert isinstance(r2, CompleteHaul)
    assert r2.sha256 == _get_expected_hash(data)
