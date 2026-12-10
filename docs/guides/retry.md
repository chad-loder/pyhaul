# Retry Patterns

One [`haul()`][pyhaul.engine.haul] = one HTTP request. When the stream ends early, pyhaul raises
[`PartialHaulError`][pyhaul._types.PartialHaulError] and saves progress to disk. Retries are your responsibility
— a deliberate design choice that lets you use whatever retry strategy fits
your application.

## Simple for-loop

The most straightforward approach — no dependencies:

=== "httpx"

    ```python
    import time
    import httpx
    from pyhaul import haul, PartialHaulError, HaulState

    state = HaulState()

    with httpx.Client() as client:
        result = None
        for attempt in range(1, 11):
            try:
                result = haul(url, client, dest="file.bin", state=state)
                print(f"done: {state.valid_length:,} bytes")
                break
            except PartialHaulError as exc:
                print(f"attempt {attempt}: {exc.reason}")
                time.sleep(min(2**attempt, 30))
        if result is None:
            raise RuntimeError("download failed after 10 attempts")
    ```

=== "aiohttp"

    ```python
    import asyncio
    import aiohttp
    from pyhaul import haul_async, PartialHaulError, HaulState


    async def main():
        state = HaulState()

        async with aiohttp.ClientSession() as session:
            for attempt in range(1, 11):
                try:
                    result = await haul_async(url, session, dest="file.bin", state=state)
                    print(f"done: {state.valid_length:,} bytes")
                    return
                except PartialHaulError as exc:
                    print(f"attempt {attempt}: {exc.reason}")
                    await asyncio.sleep(min(2**attempt, 30))
            raise RuntimeError("download failed after 10 attempts")


    asyncio.run(main())
    ```

=== "requests"

    ```python
    import time
    import requests
    from pyhaul import haul, PartialHaulError, HaulState

    state = HaulState()

    with requests.Session() as session:
        result = None
        for attempt in range(1, 11):
            try:
                result = haul(url, session, dest="file.bin", state=state)
                print(f"done: {state.valid_length:,} bytes")
                break
            except PartialHaulError as exc:
                print(f"attempt {attempt}: {exc.reason}")
                time.sleep(min(2**attempt, 30))
        if result is None:
            raise RuntimeError("download failed after 10 attempts")
    ```

=== "niquests"

    ```python
    import time
    import niquests
    from pyhaul import haul, PartialHaulError, HaulState

    state = HaulState()

    with niquests.Session() as session:
        result = None
        for attempt in range(1, 11):
            try:
                result = haul(url, session, dest="file.bin", state=state)
                print(f"done: {state.valid_length:,} bytes")
                break
            except PartialHaulError as exc:
                print(f"attempt {attempt}: {exc.reason}")
                time.sleep(min(2**attempt, 30))
        if result is None:
            raise RuntimeError("download failed after 10 attempts")
    ```

=== "urllib3"

    ```python
    import time
    import urllib3
    from pyhaul import haul, PartialHaulError, HaulState

    state = HaulState()

    pool = urllib3.PoolManager()
    result = None
    for attempt in range(1, 11):
        try:
            result = haul(url, pool, dest="file.bin", state=state)
            print(f"done: {state.valid_length:,} bytes")
            break
        except PartialHaulError as exc:
            print(f"attempt {attempt}: {exc.reason}")
            time.sleep(min(2**attempt, 30))
    if result is None:
        raise RuntimeError("download failed after 10 attempts")
    pool.clear()
    ```

=== "wreq"

    ```python
    import asyncio
    import wreq
    from pyhaul import haul_async, PartialHaulError, HaulState


    async def main():
        state = HaulState()

        async with wreq.Client() as client:
            for attempt in range(1, 11):
                try:
                    result = await haul_async(url, client, dest="file.bin", state=state)
                    print(f"done: {state.valid_length:,} bytes")
                    return
                except PartialHaulError as exc:
                    print(f"attempt {attempt}: {exc.reason}")
                    await asyncio.sleep(min(2**attempt, 30))
            raise RuntimeError("download failed after 10 attempts")


    asyncio.run(main())
    ```

=== "impit"

    ```python
    import asyncio
    import impit
    from pyhaul import haul_async, PartialHaulError, HaulState


    async def main():
        state = HaulState()

        async with impit.AsyncClient(timeout=None) as client:
            for attempt in range(1, 11):
                try:
                    result = await haul_async(url, client, dest="file.bin", state=state)
                    print(f"done: {state.valid_length:,} bytes")
                    return
                except PartialHaulError as exc:
                    print(f"attempt {attempt}: {exc.reason}")
                    await asyncio.sleep(min(2**attempt, 30))
            raise RuntimeError("download failed after 10 attempts")


    asyncio.run(main())
    ```

## tenacity

[tenacity](https://tenacity.readthedocs.io/) is the standard Python retry
library. This retries network errors and busy servers, waits at least as long as
the server asks, and gives up if that's over an hour. It works with every client:

```python
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)
from pyhaul import haul, PartialHaulError, UnexpectedStatusError


backoff = wait_exponential_jitter(initial=2, max=60)


def retryable(exc):
    if isinstance(exc, UnexpectedStatusError):
        return exc.is_transient and (exc.retry_after_seconds or 0) <= 3600
    return isinstance(exc, PartialHaulError)


def wait(retry_state):
    exc = retry_state.outcome.exception()
    retry_after = exc.retry_after_seconds if isinstance(exc, UnexpectedStatusError) else None
    return max(retry_after or 0, backoff(retry_state))


@retry(retry=retry_if_exception(retryable), wait=wait, stop=stop_after_attempt(10))
def download(client, url, dest):
    return haul(url, client, dest=dest)
```

For `haul_async`, put the same decorator on an `async def`:

```python
@retry(retry=retry_if_exception(retryable), wait=wait, stop=stop_after_attempt(10))
async def download(client, url, dest):
    return await haul_async(url, client, dest=dest)
```

## What to retry and what not to retry

For the short version, see [When a download fails](../reference/exceptions.md#when-a-download-fails).

| Exception | Retry? | Why |
| --- | --- | --- |
| [`PartialHaulError`][pyhaul._types.PartialHaulError] | Yes | Retryable network error, like a dropped connection or a timeout; progress is saved |
| Your HTTP library's exception | No | A retry won't fix it, for example a bad certificate or a redirect loop |
| [`UnexpectedStatusError`][pyhaul._types.UnexpectedStatusError] | Caller decides | `exc.is_transient` is True for common temporary statuses (408, 425, 429, many 5xx, CDN codes); `exc.is_server_error` is True for any HTTP 5xx |
| [`ServerMisconfiguredError`][pyhaul._types.ServerMisconfiguredError] | No | Server violates HTTP in a way that prevents safe resume |
| [`DestinationError`][pyhaul._types.DestinationError] | No | Path problem — retrying won't fix it |
| [`ControlFileError`][pyhaul._types.ControlFileError] | Auto-recovers | Corrupt checkpoint is discarded; next attempt starts fresh |

You don't need to catch `requests.ConnectionError`, `httpx.TransportError` and
the like in a retry loop. `PartialHaulError` already covers network errors.

## Transient HTTP status errors

When the server returns a non-download status (anything other than 200, 206, or
416), pyhaul raises [`UnexpectedStatusError`][pyhaul._types.UnexpectedStatusError]
with structured metadata — `status_code`, `headers`,
`is_transient` / `is_server_error`, and parsed `retry_after_seconds` — so you can branch on status codes and honor
`Retry-After` (delay seconds or HTTP-date) without manual parsing.

`retry_after_seconds` comes straight from the server, and pyhaul doesn't limit it: it can be hours or days.
These examples treat anything over an hour (3600 seconds) as a permanent error. Choose a limit that suits your program:

=== "httpx"

    ```python
    import time
    import httpx
    from pyhaul import haul, PartialHaulError, UnexpectedStatusError

    with httpx.Client() as client:
        result = None
        for attempt in range(1, 11):
            try:
                result = haul(url, client, dest="file.bin")
                break
            except PartialHaulError:
                time.sleep(min(2**attempt, 30))
            except UnexpectedStatusError as exc:
                wait = max(exc.retry_after_seconds or 0, min(2**attempt, 60))
                if not exc.is_transient or wait > 3600:
                    raise  # 404, 403, etc., or the server asks for over an hour
                time.sleep(wait)
        if result is None:
            raise RuntimeError("download failed after 10 attempts")
    ```

=== "aiohttp"

    ```python
    import asyncio
    import aiohttp
    from pyhaul import haul_async, PartialHaulError, UnexpectedStatusError


    async def main():
        async with aiohttp.ClientSession() as session:
            result = None
            for attempt in range(1, 11):
                try:
                    result = await haul_async(url, session, dest="file.bin")
                    break
                except PartialHaulError:
                    await asyncio.sleep(min(2**attempt, 30))
                except UnexpectedStatusError as exc:
                    wait = max(exc.retry_after_seconds or 0, min(2**attempt, 60))
                    if not exc.is_transient or wait > 3600:
                        raise  # 404, 403, etc., or the server asks for over an hour
                    await asyncio.sleep(wait)
            if result is None:
                raise RuntimeError("download failed after 10 attempts")


    asyncio.run(main())
    ```

=== "requests"

    ```python
    import time
    import requests
    from pyhaul import haul, PartialHaulError, UnexpectedStatusError

    with requests.Session() as session:
        result = None
        for attempt in range(1, 11):
            try:
                result = haul(url, session, dest="file.bin")
                break
            except PartialHaulError:
                time.sleep(min(2**attempt, 30))
            except UnexpectedStatusError as exc:
                wait = max(exc.retry_after_seconds or 0, min(2**attempt, 60))
                if not exc.is_transient or wait > 3600:
                    raise  # 404, 403, etc., or the server asks for over an hour
                time.sleep(wait)
        if result is None:
            raise RuntimeError("download failed after 10 attempts")
    ```

=== "niquests"

    ```python
    import time
    import niquests
    from pyhaul import haul, PartialHaulError, UnexpectedStatusError

    with niquests.Session() as session:
        result = None
        for attempt in range(1, 11):
            try:
                result = haul(url, session, dest="file.bin")
                break
            except PartialHaulError:
                time.sleep(min(2**attempt, 30))
            except UnexpectedStatusError as exc:
                wait = max(exc.retry_after_seconds or 0, min(2**attempt, 60))
                if not exc.is_transient or wait > 3600:
                    raise  # 404, 403, etc., or the server asks for over an hour
                time.sleep(wait)
        if result is None:
            raise RuntimeError("download failed after 10 attempts")
    ```

=== "urllib3"

    ```python
    import time
    import urllib3
    from pyhaul import haul, PartialHaulError, UnexpectedStatusError

    pool = urllib3.PoolManager()
    result = None
    for attempt in range(1, 11):
        try:
            result = haul(url, pool, dest="file.bin")
            break
        except PartialHaulError:
            time.sleep(min(2**attempt, 30))
        except UnexpectedStatusError as exc:
            wait = max(exc.retry_after_seconds or 0, min(2**attempt, 60))
            if not exc.is_transient or wait > 3600:
                raise  # 404, 403, etc., or the server asks for over an hour
            time.sleep(wait)
    if result is None:
        raise RuntimeError("download failed after 10 attempts")
    pool.clear()
    ```

=== "wreq"

    ```python
    import asyncio
    import wreq
    from pyhaul import haul_async, PartialHaulError, UnexpectedStatusError


    async def main():
        async with wreq.Client() as client:
            result = None
            for attempt in range(1, 11):
                try:
                    result = await haul_async(url, client, dest="file.bin")
                    break
                except PartialHaulError:
                    await asyncio.sleep(min(2**attempt, 30))
                except UnexpectedStatusError as exc:
                    wait = max(exc.retry_after_seconds or 0, min(2**attempt, 60))
                    if not exc.is_transient or wait > 3600:
                        raise  # 404, 403, etc., or the server asks for over an hour
                    await asyncio.sleep(wait)
            if result is None:
                raise RuntimeError("download failed after 10 attempts")


    asyncio.run(main())
    ```

=== "impit"

    ```python
    import asyncio
    import impit
    from pyhaul import haul_async, PartialHaulError, UnexpectedStatusError


    async def main():
        async with impit.AsyncClient(timeout=None) as client:
            result = None
            for attempt in range(1, 11):
                try:
                    result = await haul_async(url, client, dest="file.bin")
                    break
                except PartialHaulError:
                    await asyncio.sleep(min(2**attempt, 30))
                except UnexpectedStatusError as exc:
                    wait = max(exc.retry_after_seconds or 0, min(2**attempt, 60))
                    if not exc.is_transient or wait > 3600:
                        raise  # 404, 403, etc., or the server asks for over an hour
                    await asyncio.sleep(wait)
            if result is None:
                raise RuntimeError("download failed after 10 attempts")


    asyncio.run(main())
    ```

!!! note
    pyhaul reads the HTTP status code directly from the streaming response
    before your client has a chance to raise its own status exception.
    A 429 or 503 always surfaces as `UnexpectedStatusError` with
    `is_transient == True`, regardless of your client's `raise_for_status`
    configuration.

`exc.headers` is a [`TransportHeaders`](../reference/headers.md) — an
immutable, case-insensitive mapping you can query for `Retry-After` and other
response metadata. Sensitive headers like `Authorization` are automatically
redacted in logs and tracebacks.

## Backoff strategies

### Exponential backoff with jitter

Best for most cases — prevents thundering herd when multiple downloads
retry simultaneously:

```python
wait = wait_exponential_jitter(initial=2, max=60)
```

### Skip backoff when progress was made

If `haul()` transferred bytes before failing, the connection is working but
unstable. You can retry immediately in that case:

```python
state = HaulState()

for attempt in range(1, 11):
    state.bytes_read = 0
    try:
        result = haul(url, client, dest="file.bin", state=state)
        break
    except PartialHaulError:
        if state.bytes_read == 0:
            time.sleep(min(2**attempt, 30))
        # else: retry immediately — connection works, just dropped
```

The CLI uses this strategy internally.

## Progress-aware retry

Pass a `HaulState` to track cumulative progress across retries:

```python
state = HaulState()

for attempt in range(1, 11):
    try:
        result = haul(url, client, dest="file.bin", state=state)
        break
    except PartialHaulError:
        if state.reported_length:
            pct = state.valid_length / state.reported_length * 100
            print(f"attempt {attempt}: {pct:.1f}% complete, retrying…")
```

`state.valid_length` reflects the total bytes saved to disk (not just this
attempt). `state.reported_length` is the server-claimed total size (may be
`None` for chunked responses).
