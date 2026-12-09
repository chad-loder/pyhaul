"""Shared logic for :func:`~pyhaul.probe.probe` / :func:`~pyhaul.async_probe.probe_async`."""

from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus

from pyhaul._engine_common import unexpected_status
from pyhaul._types import ContentRangeError, ETag, ProbeResult, Url, parse_etag, require_url
from pyhaul.content_range import parse_content_length, parse_content_range
from pyhaul.headers import DEFAULT_HEADERS, merge_headers
from pyhaul.transport._headers import TransportHeaders
from pyhaul.transport.errors import TransportError
from pyhaul.transport.protocols import (
    AsyncTransportResponse,
    AsyncTransportSession,
    TransportResponse,
    TransportSession,
)
from pyhaul.transport.types import TransportRequestOptions

_CHUNK = 1 << 16


@dataclass(frozen=True, slots=True)
class _Snapshot:
    """Fields extracted from one HEAD or GET response."""

    status_code: int
    headers: TransportHeaders
    total_length: int | None
    etag: ETag
    last_modified: str
    content_type: str
    content_disposition: str
    accept_ranges_bytes: bool


def _total_length(status: int, headers: TransportHeaders) -> int | None:
    if status == HTTPStatus.OK:
        return parse_content_length(headers.get("Content-Length"))
    try:
        cr = parse_content_range(headers.get("Content-Range") or "")
    except ContentRangeError:
        return None
    return cr.instance_length if cr.is_unsatisfied == (status == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE) else None


def _snapshot(resp: TransportResponse | AsyncTransportResponse) -> _Snapshot:
    status, headers = resp.status_code, resp.headers
    # The Content-Type of a 416 describes the error page.
    is_file = status != HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
    return _Snapshot(
        status_code=status,
        headers=headers,
        total_length=_total_length(status, headers),
        etag=parse_etag(headers.get("ETag", "")),
        last_modified=headers.get("Last-Modified") or "",
        content_type=(headers.get("Content-Type") or "") if is_file else "",
        content_disposition=headers.get("Content-Disposition") or "",
        accept_ranges_bytes=(headers.get("Accept-Ranges") or "").strip().lower() == "bytes",
    )


def _needs_get(head: _Snapshot | None) -> bool:
    """False if the HEAD response already has everything a probe reports."""
    return not (
        head
        and head.status_code == HTTPStatus.OK
        and head.accept_ranges_bytes
        and head.etag
        and head.content_disposition
        and head.total_length
    )


def _result(url: Url, head: _Snapshot | None, get: _Snapshot | None) -> ProbeResult:
    """Combine both responses; the GET wins, because it is what a download gets."""
    ok_head = head if head and head.status_code == HTTPStatus.OK else None
    main = get or ok_head
    assert main is not None  # noqa: S101 — _needs_get() is True without a usable HEAD

    total = main.total_length
    ranges = main.accept_ranges_bytes or bool(ok_head and ok_head.accept_ranges_bytes)
    if main.status_code == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE:
        # S3 and others send no Content-Range with the 416 for an empty file.
        if total is None and ok_head and ok_head.total_length == 0:
            total = 0
        if total is None:
            raise unexpected_status(main.status_code, main.headers)
    elif main.status_code in (HTTPStatus.OK, HTTPStatus.PARTIAL_CONTENT):
        if get:
            ranges = get.status_code == HTTPStatus.PARTIAL_CONTENT
        if total is None and ok_head:
            # Servers that generate responses often send Content-Length: 0 for any HEAD.
            total = ok_head.total_length or None
    else:
        raise unexpected_status(main.status_code, main.headers)

    other = ok_head or main
    return ProbeResult(
        url=url,
        status_code=main.status_code,
        total_length=total,
        etag=main.etag or other.etag,
        last_modified=main.last_modified or other.last_modified,
        content_type=main.content_type or other.content_type,
        content_disposition=main.content_disposition or other.content_disposition,
        accept_ranges_bytes=ranges,
        head_attempted=True,
        head_status_code=head.status_code if head else None,
        ranged_get_used=get is not None,
    )


def _request_headers(
    transport: TransportSession | AsyncTransportSession,
    user_headers: Mapping[str, str] | None,
    extra: Mapping[str, str],
) -> dict[str, str]:
    merged = merge_headers(dict(user_headers or {}), {**DEFAULT_HEADERS, **extra})
    return dict(transport.prepare_headers(TransportHeaders.from_mapping(merged)).items())


def _is_one_byte(resp: TransportResponse | AsyncTransportResponse) -> bool:
    """True if the server honored ``Range: bytes=0-0``; otherwise the body may be the whole file."""
    return parse_content_length(resp.headers.get("Content-Length")) == 1


@contextmanager
def _original_errors() -> Generator[None]:
    """Re-raise the HTTP library's own exception instead of pyhaul's wrapper."""
    try:
        yield
    except TransportError as exc:
        if exc.__cause__ is None:
            raise
        raise exc.__cause__ from None


def run_probe_sync(
    transport: object,
    url: str,
    *,
    headers: Mapping[str, str] | None,
    options: TransportRequestOptions | None,
) -> ProbeResult:
    """Send HEAD, then ``GET`` with ``Range: bytes=0-0`` if needed."""
    if not isinstance(transport, TransportSession):
        msg = "client must coerce to TransportSession (same adapters as haul)"
        raise TypeError(msg)

    parsed = require_url(url)
    head: _Snapshot | None = None
    get: _Snapshot | None = None
    with _original_errors():
        try:
            with transport.stream_head(
                parsed, headers=_request_headers(transport, headers, {}), options=options
            ) as resp:
                head = _snapshot(resp)
        except TransportError:
            pass  # some servers drop HEAD requests; if the host is down, the GET fails too
        if _needs_get(head):
            ranged = _request_headers(transport, headers, {"Range": "bytes=0-0"})
            with transport.stream_get(parsed, headers=ranged, options=options) as resp:
                get = _snapshot(resp)
                if _is_one_byte(resp):  # lets the client reuse the connection
                    for _ in resp.iter_raw_bytes(chunk_size=_CHUNK):
                        pass
    return _result(parsed, head, get)


async def run_probe_async(
    transport: object,
    url: str,
    *,
    headers: Mapping[str, str] | None,
    options: TransportRequestOptions | None,
) -> ProbeResult:
    """Async version of :func:`run_probe_sync`."""
    if not isinstance(transport, AsyncTransportSession):
        msg = "client must coerce to AsyncTransportSession (same adapters as haul_async)"
        raise TypeError(msg)

    parsed = require_url(url)
    head: _Snapshot | None = None
    get: _Snapshot | None = None
    with _original_errors():
        try:
            async with transport.stream_head(
                parsed, headers=_request_headers(transport, headers, {}), options=options
            ) as resp:
                head = _snapshot(resp)
        except TransportError:
            pass  # some servers drop HEAD requests; if the host is down, the GET fails too
        if _needs_get(head):
            ranged = _request_headers(transport, headers, {"Range": "bytes=0-0"})
            async with transport.stream_get(parsed, headers=ranged, options=options) as resp:
                get = _snapshot(resp)
                if _is_one_byte(resp):  # lets the client reuse the connection
                    async for _ in resp.aiter_raw_bytes(chunk_size=_CHUNK):
                        pass
    return _result(parsed, head, get)
