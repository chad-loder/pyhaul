"""Async download engine: single-range, cursor-based, resumable.

Async mirror of :mod:`pyhaul.engine`.  All non-I/O logic is shared via
:mod:`pyhaul._engine_common`; only the session context manager and the
chunk iterator differ (``async with`` / ``async for``).

Blocking disk preparation (:func:`~pyhaul._engine_common.prepare_haul`),
opening/preallocating the ``.part`` file (:func:`~pyhaul._engine_common.open_part_file`),
HTTP ``416`` completion handling (including tree-hash of large ``.part`` files via
:func:`~pyhaul._engine_common.handle_response`), post-download finalization
(:func:`~pyhaul._engine_common.after_stream` — stat / truncate / rename / unlink),
and ``fdatasync`` / checkpoint writes (including the best-effort dirty flush and
close on ``TransportError``, ``asyncio.CancelledError``, or other abnormal exits in ``_flush_dirty_and_close``)
use :func:`asyncio.loop.run_in_executor`
(the default :class:`~concurrent.futures.ThreadPoolExecutor`) so the event loop
stays responsive under concurrent downloads, slow filesystems, or streaming flushes.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
import os
from collections.abc import AsyncGenerator, Callable, Mapping
from http import HTTPStatus
from pathlib import Path

from pyhaul._engine_common import (
    DEFAULT_CHUNK,
    DEFAULT_FLUSH,
    PrepareHaul,
    StreamPlan,
    after_stream,
    datasync,
    flush_dirty,
    handle_response,
    open_part_file,
    prepare_haul,
    reject_excess,
    write_all,
)
from pyhaul._session_dispatch import coerce_async_session
from pyhaul._types import (
    AsyncProgressCallback,
    CompleteHaul,
    HaulState,
    PartialHaulError,
)
from pyhaul.transport.errors import TransportConnectionError, TransportError
from pyhaul.transport.protocols import AsyncTransportSession

logger = logging.getLogger(__name__)


def _datasync_and_close(fd: int) -> None:
    """Sync and close *fd* once the stream has ended normally."""
    try:
        datasync(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _flush_dirty_and_close(fd: int, plan: StreamPlan, prep: PrepareHaul) -> None:
    """Save the bytes written so far if the disk allows it, then close *fd*."""
    try:
        with contextlib.suppress(OSError):
            flush_dirty(fd, plan, prep)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


async def _in_thread[*Ts, T](
    fn: Callable[[*Ts], T],
    *args: *Ts,
    undo: Callable[[T], object] | None = None,
) -> T:
    """Run blocking *fn* in a worker thread, and wait for it to end even if canceled.

    A thread can't be interrupted.  Returning early would leave it changing
    files that the error path, or the caller's next attempt, also uses.

    Cancellation is raised once *fn* has ended, after passing its result to *undo*.
    """
    future = asyncio.get_running_loop().run_in_executor(None, fn, *args)
    canceled: asyncio.CancelledError | None = None
    while not future.done():
        try:
            await asyncio.wait([future])
        except asyncio.CancelledError as exc:
            canceled = exc.with_traceback(None)  # asyncio.wait's frame can refer to this task
    if canceled is None:
        return future.result()
    if future.exception() is None and undo is not None:
        undo(future.result())
    try:
        raise canceled
    finally:
        del canceled  # its traceback refers to this frame: a reference cycle


async def _maybe_await_progress(cb: AsyncProgressCallback, state: HaulState) -> None:
    out = cb(state)
    if inspect.isawaitable(out):
        await out


async def haul_async(  # noqa: C901, PLR0912, PLR0915 — stream loop + transport/error paths; keep linear
    url: str,
    client: AsyncTransportSession | object,
    *,
    dest: str | Path,
    headers: Mapping[str, str] | None = None,
    state: HaulState | None = None,
    chunk_size: int = DEFAULT_CHUNK,
    flush_every: int = DEFAULT_FLUSH,
    on_progress: AsyncProgressCallback | None = None,
) -> CompleteHaul:
    """Async equivalent of :func:`pyhaul.engine.haul`.

    *client* is your async HTTP session — ``httpx.AsyncClient``,
    ``niquests.AsyncSession``, ``aiohttp.ClientSession``, or ``wreq.Client``.

    *url* is validated on entry; invalid schemes or missing hosts raise
    :class:`ValueError`.

    *headers*, when provided, are merged with pyhaul's structural requirements.

    *state*, when provided, is a :class:`HaulState` updated in-place
    throughout the download — always accurate regardless of how the
    function exits.

    *on_progress*, if set, is called once before the first chunk is read,
    then after each chunk, as in :func:`pyhaul.engine.haul`.  It may be an
    ordinary synchronous callable or return an awaitable (for example
    an ``async def``); when the return value is awaitable, it is
    awaited before the next chunk is read.  :func:`pyhaul.engine.haul`
    accepts only synchronous callbacks.

    Returns :class:`CompleteHaul` on success.  Raises
    :class:`PartialHaulError` when the stream ends before all bytes
    arrive (the ``.part`` and ``.part.ctrl`` files remain on disk for
    the next call to resume from).  Transport errors from the
    underlying HTTP library propagate unwrapped.

    Canceling waits for disk work in progress to end, so that a new call
    for the same *dest* is safe as soon as this one has been canceled.
    """
    if state is None:
        state = HaulState()
    transport = coerce_async_session(client)

    prep = await _in_thread(functools.partial(prepare_haul, url, dest, user_headers=headers))

    prepare_fn = getattr(transport, "prepare_headers", None)
    final_headers = prepare_fn(prep.merged_headers) if prepare_fn else prep.merged_headers

    try:
        async with transport.stream_get(prep.parsed_url, headers=final_headers) as resp:
            # 416 → _on_416 may SHA-hash multi-GB .part files before finalize — offload.
            if resp.status_code == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE:
                action = await _in_thread(handle_response, resp.status_code, resp.headers, prep, state)
            else:
                action = handle_response(resp.status_code, resp.headers, prep, state)

            if not isinstance(action, StreamPlan):
                return action

            plan = action
            if on_progress is not None:
                await _maybe_await_progress(on_progress, state)
            logger.debug(
                "Beginning response body stream",
                extra={"pyhaul_part_path": str(prep.part_path)},
            )
            chunks = resp.aiter_raw_bytes(chunk_size=chunk_size)
            fd = await _in_thread(open_part_file, plan, prep.part_path, undo=os.close)
            stream_ended = False
            try:
                async for chunk in chunks:
                    reject_excess(chunk, plan, prep, state)
                    write_all(fd, chunk)
                    n = memoryview(chunk).nbytes
                    plan.cursor += n
                    plan.bytes_since_flush += n
                    state.bytes_read += n
                    state.valid_length = plan.cursor
                    plan.hb.update(chunk)
                    state.hashes = plan.hb.completed_hashes.copy()

                    if plan.bytes_since_flush >= flush_every:
                        await _in_thread(flush_dirty, fd, plan, prep)

                    if on_progress is not None:
                        await _maybe_await_progress(on_progress, state)
                stream_ended = True
            except TransportError as exc:
                raise PartialHaulError("connection lost during stream") from exc
            finally:
                # Every exit closes *fd* here, exactly once.  Any early one,
                # cancellation included, first saves the bytes written so far.
                try:
                    if stream_ended:
                        await _in_thread(_datasync_and_close, fd)
                    else:
                        await _in_thread(_flush_dirty_and_close, fd, plan, prep)
                finally:
                    if isinstance(chunks, AsyncGenerator):
                        # An error here must not replace the one being raised.
                        with contextlib.suppress(TransportError):
                            await chunks.aclose()

            return await _in_thread(after_stream, plan, prep, state)
    except TransportConnectionError as ce:
        raise PartialHaulError("connection error") from ce
    except TransportError as te:
        original = te.__cause__
        if original is not None:
            raise original from None
        raise
