"""Sync download engine: single-range, cursor-based, resumable.

One range, one session, one part file.  The caller borrows a
``TransportSession`` to the engine; the engine never closes it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path

from pyhaul._engine_common import (
    DEFAULT_CHUNK,
    DEFAULT_FLUSH,
    StreamPlan,
    after_stream,
    datasync_and_close,
    flush_dirty_and_close,
    handle_response,
    open_part_file,
    prepare_haul,
    write_chunk,
)
from pyhaul._session_dispatch import coerce_sync_session
from pyhaul._types import CompleteHaul, HaulState, PartialHaulError
from pyhaul.transport.errors import TransportConnectionError, TransportError
from pyhaul.transport.protocols import TransportSession

logger = logging.getLogger(__name__)


def haul(  # noqa: C901 — stream loop + transport/error paths; keep linear
    url: str,
    client: TransportSession | object,
    *,
    dest: str | Path,
    headers: Mapping[str, str] | None = None,
    state: HaulState | None = None,
    chunk_size: int = DEFAULT_CHUNK,
    flush_every: int = DEFAULT_FLUSH,
    on_progress: Callable[[HaulState], None] | None = None,
) -> CompleteHaul:
    """Download a single byte range to *dest*, resumably.

    *client* is your HTTP session — ``requests.Session``,
    ``httpx.Client``, ``niquests.Session``, ``urllib3.PoolManager``,
    ``wreq.blocking.Client``, or ``impit.Client``.

    *url* is validated on entry; invalid schemes or missing hosts raise
    :class:`ValueError`.

    *headers*, when provided, are merged with pyhaul's structural requirements.

    *state*, when provided, is a :class:`HaulState` updated in-place
    throughout the download — always accurate regardless of how the
    function exits.

    *on_progress*, if set, is called with the current *state* once before
    the first chunk is read, then after each chunk is written (synchronous;
    keep it fast — e.g. progress UI, metrics).  The first call lets a
    progress bar show the total, if the server sent one, and the resume
    position right away; ``bytes_read`` may still be 0.  There are no calls
    if the response has nothing to stream, such as a 416 for a file that is
    already complete.

    Returns :class:`CompleteHaul` on success.  Raises
    :class:`PartialHaulError` when the stream ends before all bytes
    arrive (the ``.part`` and ``.part.ctrl`` files remain on disk for
    the next call to resume from).  Transport errors from the
    underlying HTTP library propagate unwrapped.
    """
    if state is None:
        state = HaulState()
    transport = coerce_sync_session(client)

    prep = prepare_haul(url, dest, user_headers=headers)
    prepare_fn = getattr(transport, "prepare_headers", None)
    final_headers = prepare_fn(prep.merged_headers) if prepare_fn else prep.merged_headers

    try:
        with transport.stream_get(prep.parsed_url, headers=final_headers) as resp:
            action = handle_response(resp.status_code, resp.headers, prep, state)

            if not isinstance(action, StreamPlan):
                return action

            plan = action
            if on_progress is not None:
                on_progress(state)
            logger.debug(
                "Beginning response body stream",
                extra={"pyhaul_part_path": str(prep.part_path)},
            )
            fd = open_part_file(plan, prep.part_path)
            stream_ended = False
            try:
                for chunk in resp.iter_raw_bytes(chunk_size=chunk_size):
                    write_chunk(fd, chunk, plan, prep, state, flush_every=flush_every)
                    if on_progress is not None:
                        on_progress(state)
                stream_ended = True
            except TransportError as exc:
                raise PartialHaulError("connection lost during stream") from exc
            finally:
                # Any early exit, Ctrl-C included, first saves the bytes written so far.
                if stream_ended:
                    datasync_and_close(fd)
                else:
                    flush_dirty_and_close(fd, plan, prep)

            return after_stream(plan, prep, state)
    except TransportConnectionError as ce:
        raise PartialHaulError("connection error") from ce
    except TransportError as te:
        original = te.__cause__
        if original is not None:
            raise original from None
        raise
