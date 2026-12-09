"""Shared non-I/O logic for the sync and async download engines.

Both ``engine.haul`` and ``async_engine.haul_async`` delegate all
pure-logic work here: checkpoint reading, header building, response
interpretation, file allocation, chunk writing, flush, and
finalization.  The only thing each engine owns is the I/O boundary
(``with`` vs ``async with``, ``for`` vs ``async for``).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import time
from collections.abc import Buffer, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import NoReturn

from pyhaul._types import (
    EMPTY_ETAG,
    CompleteHaul,
    ControlFileError,
    DestinationError,
    ETag,
    HashBuilder,
    HaulState,
    PartialHaulError,
    ServerMisconfiguredError,
    UnexpectedStatusError,
    Url,
    format_entity_tag_for_http_header,
    parse_etag,
    require_url,
)
from pyhaul.alloc import allocate_file
from pyhaul.checkpoint import LATEST_VERSION, Checkpoint, registry
from pyhaul.content_range import parse_content_length, parse_content_range
from pyhaul.fs import path_fits, safe_open_path
from pyhaul.headers import DEFAULT_HEADERS, merge_headers
from pyhaul.persist import (
    ctrl_path_for,
    fsync_dir,
    remove_durably,
    write_atomic,
)
from pyhaul.transport._headers import TransportHeaders

DEFAULT_CHUNK = 1 << 16  # 64 KiB
DEFAULT_FLUSH = 1 << 20  # 1 MiB
# macOS has no fdatasync, and its fsync leaves data in the drive's cache. F_FULLFSYNC
# would empty it, but is slow at one sync per DEFAULT_FLUSH.
datasync = getattr(os, "fdatasync", os.fsync)

logger = logging.getLogger(__name__)

# Final responses when the underlying client chose not to follow (library default or explicit).
_REDIRECT_STATUSES: frozenset[int] = frozenset(
    {
        HTTPStatus.MOVED_PERMANENTLY,
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.TEMPORARY_REDIRECT,
        HTTPStatus.PERMANENT_REDIRECT,
    },
)


# ─── Dataclasses ──────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PrepareHaul:
    """Immutable context computed once before the HTTP request."""

    dest_path: Path
    parsed_url: Url
    part_path: Path
    ctrl_path: Path
    start: int
    cursor: int
    stored_etag: ETag
    stored_length: int | None
    hashes: list[bytes]
    tail_hash: bytes | None
    block_size: int
    request_byte: int
    merged_headers: TransportHeaders
    t0: float


@dataclass(slots=True)
class StreamPlan:
    """Mutable write-loop state initialized from the HTTP response."""

    start: int
    cursor: int
    extent: int | None
    etag: ETag
    reported_length: int | None
    content_type: str
    hb: HashBuilder
    bytes_since_flush: int = field(default=0, init=False)
    consistent: bool = field(default=True, init=False)
    """False while ``cursor`` and ``hb`` may disagree: a checkpoint saved then would be rejected."""


# ─── Preparation ──────────────────────────────────────────────────


def _load_checkpoint(ctrl_path: Path, part_path: Path) -> Checkpoint | None:
    """Return the saved checkpoint, or ``None`` if it's missing, damaged or doesn't fit ``.part``."""
    if not ctrl_path.exists():
        return None
    try:
        cp = registry.load(ctrl_path.read_bytes())
    except ControlFileError:
        return None
    if cp.start != 0:  # every download starts at byte 0, so the file is damaged
        return None

    part_size = part_path.stat().st_size if part_path.exists() else 0
    if part_size < cp.valid_length:
        logger.warning(
            "%s has %s bytes but its checkpoint records %s; starting over",
            part_path,
            part_size,
            cp.valid_length,
        )
        return None
    return cp


def prepare_haul(
    url: str,
    dest: str | Path,
    *,
    user_headers: Mapping[str, str] | None = None,
) -> PrepareHaul:
    """Read checkpoint, build request headers, return immutable context."""
    t0 = time.monotonic()
    dest_path = Path(dest)

    if not dest_path.name:
        raise DestinationError(f"destination has no file name: {str(dest)!r}")
    if not path_fits(dest_path):
        raise DestinationError(f"destination path is too long for sidecar files: {dest_path}")
    dest_path = Path(safe_open_path(dest_path))

    parsed_url = require_url(url)
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    ctrl_path = ctrl_path_for(part_path)

    cp = _load_checkpoint(ctrl_path, part_path)

    start = cp.start if cp else 0
    cursor = cp.valid_length if cp else 0
    stored_etag = cp.etag if cp else EMPTY_ETAG
    hashes = cp.hashes if cp else []
    tail_hash = cp.tail_hash if cp else None
    block_size = cp.block_size if cp else 8 * 1024 * 1024

    request_byte = start + cursor
    req_hdrs: dict[str, str] = {"Range": f"bytes={request_byte}-"}
    if stored_etag:
        if stored_etag.usable_for_byte_range_precondition:
            req_hdrs["If-Range"] = format_entity_tag_for_http_header(stored_etag)
        elif stored_etag.is_weak:
            logger.warning(
                "checkpoint stores weak ETag %r — cannot use it for If-Range resume "
                "validation (weak validators are not defined for byte-identical range "
                "preconditions per RFC 9110); sending Range without If-Range",
                str(stored_etag),
                extra={
                    "pyhaul_stored_etag": str(stored_etag),
                    "pyhaul_weak_etag_skip_if_range": True,
                },
            )
        elif stored_etag.is_wildcard:
            logger.warning(
                "checkpoint stores wildcard ETag %r — cannot use If-Range for byte-range "
                "preconditioning; sending Range without If-Range",
                str(stored_etag),
                extra={
                    "pyhaul_stored_etag": str(stored_etag),
                    "pyhaul_wildcard_etag_skip_if_range": True,
                },
            )
        else:
            logger.debug(
                "checkpoint stores ETag %a, which can't be sent back exactly as received; sending Range without If-Range",
                str(stored_etag),
            )

    merged = merge_headers(dict(user_headers or {}), {**DEFAULT_HEADERS, **req_hdrs})
    if cp and request_byte == 0 and cp.reported_length == 0:
        # The last answer was a 416 without a length, which is what S3 sends for an
        # empty file. Removed after merging, so that a caller's Range can't replace it.
        del merged["Range"]
    th = TransportHeaders.from_mapping(merged)

    logger.debug(
        "Prepared download request",
        extra={
            "pyhaul_url": str(parsed_url),
            "pyhaul_dest": str(dest_path),
            "pyhaul_resume_valid_length": cursor,
            "pyhaul_request_byte": request_byte,
        },
    )

    return PrepareHaul(
        dest_path=dest_path,
        parsed_url=parsed_url,
        part_path=part_path,
        ctrl_path=ctrl_path,
        start=start,
        cursor=cursor,
        stored_etag=stored_etag,
        stored_length=cp.reported_length if cp else None,
        hashes=hashes,
        tail_hash=tail_hash,
        block_size=block_size,
        request_byte=request_byte,
        merged_headers=th,
        t0=t0,
    )


# ─── Response interpretation ──────────────────────────────────────


def handle_response(
    status: int,
    headers: TransportHeaders,
    prep: PrepareHaul,
    state: HaulState,
) -> CompleteHaul | StreamPlan:
    """Branch on status code; return a finished result or a streaming plan.

    Raises :class:`PartialHaulError` after resetting the checkpoint when a
    206 or 416 shows that the saved bytes can't be continued.
    """
    resp_etag = parse_etag(headers.get("ETag", ""))
    resp_ct = headers.get("Content-Type", "")

    logger.debug(
        "HTTP response",
        extra={
            "pyhaul_status": status,
            "pyhaul_etag": str(resp_etag) if resp_etag else "",
        },
    )

    if status == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE:
        return _on_416(headers, prep, state, resp_etag=resp_etag, content_type=resp_ct)

    if status == HTTPStatus.PARTIAL_CONTENT:
        return _plan_206(headers, prep, state, resp_etag=resp_etag, content_type=resp_ct)

    if status == HTTPStatus.OK:
        return _plan_200(headers, prep, state, resp_etag=resp_etag, content_type=resp_ct)

    raise unexpected_status(status, headers)


def unexpected_status(status: int, headers: TransportHeaders) -> UnexpectedStatusError:
    """Build the error for a *status* that can't be downloaded, explaining unfollowed redirects."""
    if status in _REDIRECT_STATUSES:
        loc = (headers.get("Location") or "").strip()
        if loc:
            reason = (
                f"The server responded with HTTP {status} and redirected to {loc!r}, "
                "but redirects were not followed, so the download never reached the final resource."
            )
        else:
            reason = (
                f"The server responded with HTTP {status} with a redirect to another URL, "
                "but redirects were not followed, so the download never reached the final resource."
            )
        return UnexpectedStatusError(status, headers, reason=reason)

    return UnexpectedStatusError(status, headers)


def _resource_change(prep: PrepareHaul, *, length: int | None, etag: ETag) -> str:
    """Describe how the resource differs from the one in the checkpoint, or return ``""``.

    Servers may ignore ``If-Range``, so a 206 alone doesn't prove that the
    resource is unchanged. A weak stored tag uses weak comparison.

    Without a stored ETag only the length is compared, so a replacement of
    the same size goes unnoticed.
    """
    if length is not None and prep.stored_length is not None and length != prep.stored_length:
        return f"length was {prep.stored_length}, now {length}"
    stored = prep.stored_etag
    if not stored or stored.is_wildcard:
        return ""
    same = stored.weak_equals(etag) if stored.is_weak else stored == etag
    return "" if same else f"ETag was {stored}, now {etag or 'missing'}"


def _restart(prep: PrepareHaul, state: HaulState, reason: str, *, maybe_empty: bool = False) -> NoReturn:
    """Reset the checkpoint so that the next call starts at byte 0.

    *maybe_empty* makes that call leave out ``Range``.
    """
    _reset_checkpoint(prep.ctrl_path, prep.start, prep.block_size, reported_length=0 if maybe_empty else None)
    state.valid_length = 0
    state.hashes = []
    raise PartialHaulError(f"{reason} — checkpoint reset")


def _discard_damaged_part(prep: PrepareHaul, state: HaulState, problem: str) -> NoReturn:
    """Reset the checkpoint so that the next call starts at byte 0."""
    _reset_checkpoint(prep.ctrl_path, prep.start, prep.block_size)
    state.valid_length = 0
    state.hashes = []
    raise ControlFileError(f"integrity error: {problem}")


def _read_part(part_path: Path, offset: int, length: int) -> bytes:
    with part_path.open("rb") as f:
        f.seek(offset)
        data = f.read(length)
    if len(data) != length:
        raise ControlFileError(f"could not re-read {length} bytes of {part_path.name} for hashing")
    return data


def _on_416(
    headers: TransportHeaders,
    prep: PrepareHaul,
    state: HaulState,
    *,
    resp_etag: ETag,
    content_type: str,
) -> CompleteHaul:
    """Handle 416 Range Not Satisfiable.

    If the server confirms the local cursor matches the resource length, the
    file is already complete — finalize and return.  Otherwise reset
    the checkpoint and raise :class:`PartialHaulError`.  Without a
    ``Content-Range`` the file may be empty, but only a 200 can prove it, so
    the next call leaves out ``Range``.
    """
    cr_raw = headers.get("Content-Range")
    if cr_raw:
        cr = parse_content_range(cr_raw)
        if cr.is_unsatisfied and cr.instance_length is not None and cr.instance_length == prep.cursor:
            # A 416 often carries no ETag, so a missing one says nothing about the resource.
            if change := _resource_change(prep, length=cr.instance_length, etag=resp_etag or prep.stored_etag):
                _restart(prep, state, f"resource changed: {change}")

            if prep.cursor == 0:  # an empty file, so no earlier call had to create .part
                prep.part_path.parent.mkdir(parents=True, exist_ok=True)
                prep.part_path.touch()
            _trim_part_file(prep.part_path, prep.cursor)

            hb = HashBuilder.of_file(prep.part_path, block_size=prep.block_size)
            if hb.completed_hashes != prep.hashes or hb.current_digest != prep.tail_hash:
                _discard_damaged_part(prep, state, "saved bytes don't match their hashes")

            return finalize(
                prep.dest_path,
                prep.part_path,
                prep.ctrl_path,
                state,
                valid_length=prep.cursor,
                sha256=hb.finalize(),
                etag=resp_etag or prep.stored_etag,
                content_type=content_type,
                t0=prep.t0,
            )

    _restart(prep, state, "416 Range Not Satisfiable", maybe_empty=not cr_raw)


def _plan_206(
    headers: TransportHeaders,
    prep: PrepareHaul,
    state: HaulState,
    *,
    resp_etag: ETag,
    content_type: str,
) -> StreamPlan:
    cr_raw = headers.get("Content-Range")
    if not cr_raw:
        raise ServerMisconfiguredError("206 without Content-Range")
    cr = parse_content_range(cr_raw)
    if cr.is_unsatisfied:
        raise ServerMisconfiguredError("206 with unsatisfied Content-Range")
    assert cr.start is not None  # noqa: S101 — type narrowing after is_unsatisfied guard
    if cr.start != prep.request_byte:
        # Some origins respond with 206 but a satisfied Content-Range of the whole
        # representation starting at 0 while ignoring Range — equivalent to sending
        # 200 for the full body. Recover via _plan_200 only when the range spans the
        # entire instance (start 0 .. instance_length-1).
        if (
            prep.request_byte > 0
            and cr.start == 0
            and cr.end is not None
            and cr.instance_length is not None
            and cr.instance_length > 0
            and cr.end == cr.instance_length - 1
        ):
            logger.info(
                "206 with satisfied Content-Range bytes 0-%s/%s while Range requested "
                "byte offset %s — treating as full representation (mislabeled 206 / graceful "
                "200 recovery)",
                cr.end,
                cr.instance_length,
                prep.request_byte,
                extra={
                    "pyhaul_resume_cursor": prep.cursor,
                    "pyhaul_request_byte": prep.request_byte,
                },
            )
            return _plan_200(headers, prep, state, resp_etag=resp_etag, content_type=content_type)

        raise ServerMisconfiguredError(f"Content-Range start {cr.start} != requested {prep.request_byte}")

    if prep.cursor > 0 and (change := _resource_change(prep, length=cr.instance_length, etag=resp_etag)):
        _restart(prep, state, f"resource changed: {change}")

    new_rl = cr.instance_length
    # Without a total, the end of the range is taken as the end of the file. A
    # server that also sends less than was asked for can't be told apart.
    total = cr.instance_length if cr.instance_length is not None else cr.start + cr.content_length
    new_extent = total - prep.start

    # Resume hash state
    hb = HashBuilder(block_size=prep.block_size, initial_hashes=prep.hashes)

    # Every resume checks the block that was written last: the partial one,
    # which the hasher also needs, or else the last full one. Earlier blocks
    # are not re-read: each retry would then read the whole file.
    tail_start = len(prep.hashes) * prep.block_size
    if prep.cursor > tail_start:
        tail = _read_part(prep.part_path, tail_start, prep.cursor - tail_start)
        if hashlib.sha256(tail).digest() != prep.tail_hash:
            _discard_damaged_part(prep, state, "local tail corruption detected")
        hb.update(tail)
    elif prep.hashes:
        block = _read_part(prep.part_path, tail_start - prep.block_size, prep.block_size)
        if hashlib.sha256(block).digest() != prep.hashes[-1]:
            _discard_damaged_part(prep, state, "the last saved block doesn't match its hash")

    state.block_size = prep.block_size
    state.valid_length = prep.cursor
    state.hashes = hb.completed_hashes.copy()
    state.reported_length = new_rl

    logger.debug(
        "Using 206 Partial Content (range response)",
        extra={
            "pyhaul_range_start": cr.start,
            "pyhaul_reported_length": new_rl,
            "pyhaul_extent": new_extent,
        },
    )

    return StreamPlan(
        start=prep.start,
        cursor=prep.cursor,
        extent=new_extent,
        etag=resp_etag,
        reported_length=new_rl,
        content_type=content_type,
        hb=hb,
    )


def _plan_200(
    headers: TransportHeaders,
    prep: PrepareHaul,
    state: HaulState,
    *,
    resp_etag: ETag,
    content_type: str,
) -> StreamPlan:
    resp_cl = parse_content_length(headers.get("Content-Length"))

    if resp_cl == 0 and prep.cursor > 0:
        logger.info(
            "200 OK with Content-Length 0 while resuming had partial progress "
            "(cursor=%s, request_byte=%s); treating as empty full representation "
            "and discarding prior bytes — often CDN/misconfiguration vs Range",
            prep.cursor,
            prep.request_byte,
            extra={
                "pyhaul_resume_cursor": prep.cursor,
                "pyhaul_request_byte": prep.request_byte,
                "pyhaul_content_length": resp_cl,
            },
        )

    state.valid_length = 0
    state.hashes = []
    state.reported_length = resp_cl

    logger.debug(
        "Using 200 full representation (ignoring range)",
        extra={"pyhaul_content_length": resp_cl},
    )

    return StreamPlan(
        start=0,
        cursor=0,
        extent=resp_cl,
        etag=resp_etag,
        reported_length=resp_cl,
        content_type=content_type,
        hb=HashBuilder(block_size=state.block_size),
    )


# ─── File + write helpers ─────────────────────────────────────────


def open_part_file(plan: StreamPlan, part_path: Path) -> int:
    """Open (or create) the ``.part`` file, allocate, and seek to cursor.

    Returns an ``os``-level file descriptor.  The caller MUST close it.

    Takes no lock.  Two downloads to one destination at the same time write
    over each other, and the slower one can change the faster one's finished
    file; callers must run one download per destination.
    """
    part_path.parent.mkdir(parents=True, exist_ok=True)
    if plan.cursor == 0:
        # Must happen before .part changes: a crash would otherwise leave a
        # checkpoint that vouches for overwritten or preallocated bytes.
        remove_durably(ctrl_path_for(part_path))
    open_flags = os.O_RDWR | os.O_CREAT
    # Windows: default is text mode; O_BINARY turns off CRLF translation for raw bytes
    # (os.write would otherwise corrupt network chunk bytes and file hashes / lengths).
    open_flags |= getattr(os, "O_BINARY", 0)
    fd = os.open(str(part_path), open_flags, 0o644)
    try:
        if plan.extent is not None and plan.extent > 0:
            allocate_file(fd, total_length=plan.extent)
        os.lseek(fd, plan.cursor, os.SEEK_SET)
    except BaseException:
        os.close(fd)
        raise
    return fd


def reject_excess(chunk: Buffer, plan: StreamPlan, prep: PrepareHaul, state: HaulState) -> None:
    """Raise if *chunk* would take the file past the length the server announced.

    Resets the checkpoint first: the length or the bytes are wrong, and
    nothing tells which.
    """
    if plan.extent is None or plan.cursor + memoryview(chunk).nbytes <= plan.extent:
        return
    _reset_checkpoint(prep.ctrl_path, prep.start, prep.block_size)
    plan.bytes_since_flush = 0  # keeps the error path from saving a new checkpoint
    state.valid_length = 0
    state.hashes = []
    raise ServerMisconfiguredError(f"server sent more than the {plan.extent} bytes it announced")


def write_all(fd: int, chunk: Buffer) -> None:
    """Write all of *chunk* to *fd*: a single ``os.write`` may write only part of it."""
    rest = memoryview(chunk).cast("B")
    while rest:
        rest = rest[os.write(fd, rest) :]


def write_chunk(
    fd: int,
    chunk: Buffer,
    plan: StreamPlan,
    prep: PrepareHaul,
    state: HaulState,
    *,
    flush_every: int,
) -> None:
    """Write *chunk* to *fd*, advance counters, and flush ctrl if threshold hit."""
    store_chunk(fd, chunk, plan, prep, state)
    if plan.bytes_since_flush >= flush_every:
        flush_dirty(fd, plan, prep)


def store_chunk(fd: int, chunk: Buffer, plan: StreamPlan, prep: PrepareHaul, state: HaulState) -> None:
    """Write *chunk* to *fd* and advance the counters and hashes."""
    reject_excess(chunk, plan, prep, state)
    write_all(fd, chunk)
    n = memoryview(chunk).nbytes
    plan.consistent = False  # Ctrl-C can interrupt between any two of these lines
    plan.cursor += n
    plan.bytes_since_flush += n
    state.bytes_read += n
    state.valid_length = plan.cursor

    plan.hb.update(chunk)
    state.hashes = plan.hb.completed_hashes.copy()
    plan.consistent = True


def after_stream(plan: StreamPlan, prep: PrepareHaul, state: HaulState) -> CompleteHaul:
    """Post-loop: compare ``cursor`` to ``extent`` when known, trim junk tail, finalize.

    ``plan.extent`` is ``None`` for a **200** without ``Content-Length``. Only
    the HTTP client can then detect a truncated body.
    """
    if plan.extent is not None and plan.cursor < plan.extent:
        save_checkpoint(prep.ctrl_path, plan, prep)
        raise PartialHaulError("stream ended before extent reached")

    _trim_part_file(prep.part_path, plan.cursor)

    return finalize(
        prep.dest_path,
        prep.part_path,
        prep.ctrl_path,
        state,
        valid_length=plan.cursor,
        sha256=plan.hb.finalize(),
        etag=plan.etag,
        content_type=plan.content_type,
        t0=prep.t0,
    )


# ─── Finalization ─────────────────────────────────────────────────


def _trim_part_file(part_path: Path, length: int) -> None:
    """Cut junk past *length*, and sync so that it can't reappear in dest after a power cut."""
    if part_path.stat().st_size > length:
        with part_path.open("r+b") as f:
            f.truncate(length)
            datasync(f.fileno())


def finalize(
    dest_path: Path,
    part_path: Path,
    ctrl_path: Path,
    state: HaulState,
    *,
    valid_length: int,
    sha256: str,
    etag: ETag,
    content_type: str,
    t0: float,
) -> CompleteHaul:
    """Rename ``.part`` -> dest, delete ``.ctrl``, hash the result."""
    part_path.replace(dest_path)
    ctrl_path.unlink(missing_ok=True)
    fsync_dir(dest_path.parent)
    state.is_complete = True
    state.valid_length = valid_length
    return CompleteHaul(
        elapsed=time.monotonic() - t0,
        sha256=sha256,
        etag=etag,
        content_type=content_type,
    )


def _reset_checkpoint(ctrl_path: Path, start: int, block_size: int, *, reported_length: int | None = None) -> None:
    ctrl_path.parent.mkdir(parents=True, exist_ok=True)
    cp = Checkpoint(
        version=LATEST_VERSION,
        start=start,
        extent=None,
        valid_length=0,
        etag=EMPTY_ETAG,
        block_size=block_size,
        hashes=[],
        tail_hash=None,
        reported_length=reported_length,
    )
    write_atomic(ctrl_path, registry.dump(cp))


def save_checkpoint(path: Path, plan: StreamPlan, _prep: PrepareHaul) -> None:
    """Atomically persist the current download checkpoint to *path*."""
    cp = Checkpoint(
        version=LATEST_VERSION,
        start=plan.start,
        extent=plan.extent,
        valid_length=plan.cursor,
        etag=plan.etag,
        block_size=plan.hb.block_size,
        hashes=plan.hb.completed_hashes.copy(),
        tail_hash=plan.hb.current_digest,
        reported_length=plan.reported_length,
    )
    write_atomic(path, registry.dump(cp))


def flush_dirty(fd: int, plan: StreamPlan, prep: PrepareHaul) -> None:
    """If any bytes were written since the last periodic flush, persist now.

    Called periodically, and when a download stops early so the on-disk
    checkpoint is accurate before an exception propagates.
    """
    if plan.bytes_since_flush > 0 and plan.consistent:
        try:
            datasync(fd)
        except OSError:
            # A second sync can succeed although the bytes are lost, so there must not be one.
            plan.bytes_since_flush = 0
            raise
        save_checkpoint(prep.ctrl_path, plan, prep)
        plan.bytes_since_flush = 0


def datasync_and_close(fd: int) -> None:
    """Sync and close *fd* once the stream has ended normally."""
    try:
        datasync(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def flush_dirty_and_close(fd: int, plan: StreamPlan, prep: PrepareHaul) -> None:
    """Save the bytes written so far if the disk allows it, then close *fd*."""
    try:
        with contextlib.suppress(OSError):
            flush_dirty(fd, plan, prep)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
