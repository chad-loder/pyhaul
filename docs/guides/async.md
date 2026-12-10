# Async Usage

pyhaul has a real async engine — not a sync wrapper running in a thread pool.
[`haul_async()`][pyhaul.async_engine.haul_async] uses `async with` and `async for` natively, sharing all
non-I/O logic with the sync path.

## Supported async clients

| Library | Client type | Install |
| --- | --- | --- |
| httpx | `httpx.AsyncClient` | `pip install pyhaul[httpx]` |
| aiohttp | `aiohttp.ClientSession` | `pip install pyhaul[aiohttp]` |
| niquests | `niquests.AsyncSession` | `pip install pyhaul[niquests]` |
| wreq | `wreq.Client` | `pip install pyhaul[wreq]` |
| impit | `impit.AsyncClient` | `pip install pyhaul[impit]` |

!!! tip "What about urllib3?"
    urllib3 is sync-only. For async downloads with urllib3, use
    [`asyncio.to_thread()`](#mixing-sync-clients-with-asyncio) to run the sync
    `haul()` in a thread pool.

## Basic async download

=== "httpx"

    ```python
    import asyncio
    import httpx
    from pathlib import Path
    from pyhaul import haul_async


    async def main():
        async with httpx.AsyncClient() as client:
            result = await haul_async(
                "https://example.com/file.bin",
                client,
                dest="file.bin",
            )
            print(f"done: {Path('file.bin').stat().st_size:,} bytes")


    asyncio.run(main())
    ```

=== "aiohttp"

    ```python
    import asyncio
    import aiohttp
    from pathlib import Path
    from pyhaul import haul_async


    async def main():
        async with aiohttp.ClientSession() as session:
            result = await haul_async(
                "https://example.com/file.bin",
                session,
                dest="file.bin",
            )
            print(f"done: {Path('file.bin').stat().st_size:,} bytes")


    asyncio.run(main())
    ```

=== "niquests"

    ```python
    import asyncio
    import niquests
    from pathlib import Path
    from pyhaul import haul_async


    async def main():
        async with niquests.AsyncSession() as session:
            result = await haul_async(
                "https://example.com/file.bin",
                session,
                dest="file.bin",
            )
            print(f"done: {Path('file.bin').stat().st_size:,} bytes")


    asyncio.run(main())
    ```

=== "wreq"

    ```python
    import asyncio
    import wreq
    from pathlib import Path
    from pyhaul import haul_async


    async def main():
        async with wreq.Client() as client:
            result = await haul_async(
                "https://example.com/file.bin",
                client,
                dest="file.bin",
            )
            print(f"done: {Path('file.bin').stat().st_size:,} bytes")


    asyncio.run(main())
    ```

=== "impit"

    ```python
    import asyncio
    import impit
    from pyhaul import haul_async


    async def main():
        async with impit.AsyncClient(browser="chrome", timeout=None) as client:
            result = await haul_async(
                "https://example.com/file.bin",
                client,
                dest="file.bin",
            )
            print(f"done: sha256={result.sha256[:16]}…")


    asyncio.run(main())
    ```

!!! note
    pyhaul sets `auto_decompress=False` on aiohttp requests, and turns off
    wreq's gzip, brotli, deflate, and zstd decompression per request, to
    ensure raw bytes for accurate resume. impit cannot turn decompression off
    per request; see [impit](adapters.md#impit) for what that means. Your
    session's other settings (auth, proxies, timeouts) pass through unchanged.

## Concurrent downloads with TaskGroup

`asyncio.TaskGroup` (Python 3.11+) is the cleanest way to download multiple
files concurrently:

=== "httpx"

    ```python
    import asyncio
    from pathlib import Path
    import httpx
    from pyhaul import haul_async, PartialHaulError

    URLS = [
        ("https://data.example.edu/census/2024-vol01.csv.gz", Path("data/vol01.csv.gz")),
        ("https://data.example.edu/census/2024-vol02.csv.gz", Path("data/vol02.csv.gz")),
        ("https://data.example.edu/census/2024-vol03.csv.gz", Path("data/vol03.csv.gz")),
    ]


    async def download_one(client: httpx.AsyncClient, url: str, dest: Path):
        for attempt in range(1, 11):
            try:
                await haul_async(url, client, dest=dest)
                return dest
            except PartialHaulError:
                if attempt == 10:
                    raise
                await asyncio.sleep(min(2**attempt, 30))


    async def main():
        Path("data").mkdir(exist_ok=True)
        async with httpx.AsyncClient() as client:
            async with asyncio.TaskGroup() as tg:
                tasks = [tg.create_task(download_one(client, url, dest)) for url, dest in URLS]
        for task in tasks:
            print(f"done: {task.result()}")


    asyncio.run(main())
    ```

=== "aiohttp"

    ```python
    import asyncio
    from pathlib import Path
    import aiohttp
    from pyhaul import haul_async, PartialHaulError

    URLS = [
        ("https://data.example.edu/census/2024-vol01.csv.gz", Path("data/vol01.csv.gz")),
        ("https://data.example.edu/census/2024-vol02.csv.gz", Path("data/vol02.csv.gz")),
        ("https://data.example.edu/census/2024-vol03.csv.gz", Path("data/vol03.csv.gz")),
    ]


    async def download_one(session: aiohttp.ClientSession, url: str, dest: Path):
        for attempt in range(1, 11):
            try:
                await haul_async(url, session, dest=dest)
                return dest
            except PartialHaulError:
                if attempt == 10:
                    raise
                await asyncio.sleep(min(2**attempt, 30))


    async def main():
        Path("data").mkdir(exist_ok=True)
        async with aiohttp.ClientSession() as session:
            async with asyncio.TaskGroup() as tg:
                tasks = [tg.create_task(download_one(session, url, dest)) for url, dest in URLS]
        for task in tasks:
            print(f"done: {task.result()}")


    asyncio.run(main())
    ```

=== "niquests"

    ```python
    import asyncio
    from pathlib import Path
    import niquests
    from pyhaul import haul_async, PartialHaulError

    URLS = [
        ("https://data.example.edu/census/2024-vol01.csv.gz", Path("data/vol01.csv.gz")),
        ("https://data.example.edu/census/2024-vol02.csv.gz", Path("data/vol02.csv.gz")),
        ("https://data.example.edu/census/2024-vol03.csv.gz", Path("data/vol03.csv.gz")),
    ]


    async def download_one(session: niquests.AsyncSession, url: str, dest: Path):
        for attempt in range(1, 11):
            try:
                await haul_async(url, session, dest=dest)
                return dest
            except PartialHaulError:
                if attempt == 10:
                    raise
                await asyncio.sleep(min(2**attempt, 30))


    async def main():
        Path("data").mkdir(exist_ok=True)
        async with niquests.AsyncSession() as session:
            async with asyncio.TaskGroup() as tg:
                tasks = [tg.create_task(download_one(session, url, dest)) for url, dest in URLS]
        for task in tasks:
            print(f"done: {task.result()}")


    asyncio.run(main())
    ```

=== "wreq"

    ```python
    import asyncio
    from pathlib import Path
    import wreq
    from pyhaul import haul_async, PartialHaulError

    URLS = [
        ("https://data.example.edu/census/2024-vol01.csv.gz", Path("data/vol01.csv.gz")),
        ("https://data.example.edu/census/2024-vol02.csv.gz", Path("data/vol02.csv.gz")),
        ("https://data.example.edu/census/2024-vol03.csv.gz", Path("data/vol03.csv.gz")),
    ]


    async def download_one(client: wreq.Client, url: str, dest: Path):
        for attempt in range(1, 11):
            try:
                await haul_async(url, client, dest=dest)
                return dest
            except PartialHaulError:
                if attempt == 10:
                    raise
                await asyncio.sleep(min(2**attempt, 30))


    async def main():
        Path("data").mkdir(exist_ok=True)
        async with wreq.Client() as client:
            async with asyncio.TaskGroup() as tg:
                tasks = [tg.create_task(download_one(client, url, dest)) for url, dest in URLS]
        for task in tasks:
            print(f"done: {task.result()}")


    asyncio.run(main())
    ```

=== "impit"

    ```python
    import asyncio
    from pathlib import Path
    import impit
    from pyhaul import haul_async, PartialHaulError

    URLS = [
        ("https://data.example.edu/census/2024-vol01.csv.gz", Path("data/vol01.csv.gz")),
        ("https://data.example.edu/census/2024-vol02.csv.gz", Path("data/vol02.csv.gz")),
        ("https://data.example.edu/census/2024-vol03.csv.gz", Path("data/vol03.csv.gz")),
    ]


    async def download_one(client: impit.AsyncClient, url: str, dest: Path):
        for attempt in range(1, 11):
            try:
                await haul_async(url, client, dest=dest)
                return dest
            except PartialHaulError:
                if attempt == 10:
                    raise
                await asyncio.sleep(min(2**attempt, 30))


    async def main():
        Path("data").mkdir(exist_ok=True)
        async with impit.AsyncClient(timeout=None) as client:
            async with asyncio.TaskGroup() as tg:
                tasks = [tg.create_task(download_one(client, url, dest)) for url, dest in URLS]
        for task in tasks:
            print(f"done: {task.result()}")


    asyncio.run(main())
    ```

Each `haul_async()` call manages its own checkpoint independently. A crash
partway through leaves each file in a separately resumable state.

These examples retry only network errors. A busy server (429 or 503) raises
`UnexpectedStatusError`, which cancels the rest of the group. To wait and retry
instead, see [Transient HTTP status errors](retry.md#transient-http-status-errors).

## Limiting concurrency with Semaphore

When downloading many files, limit concurrency to avoid overwhelming the
server or exhausting file descriptors:

=== "httpx"

    ```python
    sem = asyncio.Semaphore(8)


    async def download_one(client: httpx.AsyncClient, url: str, dest: str):
        async with sem:
            for attempt in range(1, 11):
                try:
                    await haul_async(url, client, dest=dest)
                    return dest
                except PartialHaulError:
                    if attempt == 10:
                        raise
                    await asyncio.sleep(min(2**attempt, 30))
    ```

=== "aiohttp"

    ```python
    sem = asyncio.Semaphore(8)


    async def download_one(session: aiohttp.ClientSession, url: str, dest: str):
        async with sem:
            for attempt in range(1, 11):
                try:
                    await haul_async(url, session, dest=dest)
                    return dest
                except PartialHaulError:
                    if attempt == 10:
                        raise
                    await asyncio.sleep(min(2**attempt, 30))
    ```

=== "niquests"

    ```python
    sem = asyncio.Semaphore(8)


    async def download_one(session: niquests.AsyncSession, url: str, dest: str):
        async with sem:
            for attempt in range(1, 11):
                try:
                    await haul_async(url, session, dest=dest)
                    return dest
                except PartialHaulError:
                    if attempt == 10:
                        raise
                    await asyncio.sleep(min(2**attempt, 30))
    ```

=== "wreq"

    ```python
    sem = asyncio.Semaphore(8)


    async def download_one(client: wreq.Client, url: str, dest: str):
        async with sem:
            for attempt in range(1, 11):
                try:
                    await haul_async(url, client, dest=dest)
                    return dest
                except PartialHaulError:
                    if attempt == 10:
                        raise
                    await asyncio.sleep(min(2**attempt, 30))
    ```

=== "impit"

    ```python
    sem = asyncio.Semaphore(8)


    async def download_one(client: impit.AsyncClient, url: str, dest: str):
        async with sem:
            for attempt in range(1, 11):
                try:
                    await haul_async(url, client, dest=dest)
                    return dest
                except PartialHaulError:
                    if attempt == 10:
                        raise
                    await asyncio.sleep(min(2**attempt, 30))
    ```

## Async with tenacity

[tenacity](https://tenacity.readthedocs.io/) supports async natively. The
[retry guide](retry.md#tenacity) has an example that works with every client.

=== "impit"

    ```python
    from tenacity import (
        retry,
        retry_if_exception,
        stop_after_attempt,
        wait_exponential_jitter,
    )
    import impit
    from pyhaul import haul_async, PartialHaulError, UnexpectedStatusError


    def _retryable(exc: BaseException) -> bool:
        if isinstance(exc, (PartialHaulError, impit.TransportError)):
            return True
        return isinstance(exc, UnexpectedStatusError) and exc.is_transient


    @retry(
        retry=retry_if_exception(_retryable),
        wait=wait_exponential_jitter(initial=2, max=60),
        stop=stop_after_attempt(10),
    )
    async def download(client: impit.AsyncClient, url: str, dest: str):
        return await haul_async(url, client, dest=dest)
    ```

## Mixing sync clients with asyncio

urllib3 and `requests.Session` are sync-only. If your application is async but
you need one of these clients, use [`asyncio.to_thread()`](https://docs.python.org/3/library/asyncio-task.html#asyncio.to_thread)
to run the sync `haul()` in a thread without blocking the event loop:

=== "urllib3"

    ```python
    import asyncio
    import urllib3
    from pathlib import Path
    from pyhaul import haul


    async def main():
        pool = urllib3.PoolManager()
        result = await asyncio.to_thread(
            haul,
            "https://example.com/file.bin",
            pool,
            dest="file.bin",
        )
        print(f"done: {Path('file.bin').stat().st_size:,} bytes")
        pool.clear()


    asyncio.run(main())
    ```

=== "requests"

    ```python
    import asyncio
    import requests
    from pathlib import Path
    from pyhaul import haul


    async def main():
        with requests.Session() as session:
            result = await asyncio.to_thread(
                haul,
                "https://example.com/file.bin",
                session,
                dest="file.bin",
            )
            print(f"done: {Path('file.bin').stat().st_size:,} bytes")


    asyncio.run(main())
    ```

!!! warning
    `asyncio.to_thread()` runs the download in a separate OS thread.
    You get non-blocking I/O from the event loop's perspective, but you
    lose the benefits of true async streaming (single-threaded concurrency,
    lower memory, backpressure). Prefer a native async client when possible.

## Progress reporting

`haul_async` accepts an [`AsyncProgressCallback`][pyhaul._types.AsyncProgressCallback]:
either a synchronous callable or one whose return value is awaitable (for example
`async def`). The engine awaits each chunk's hook before reading the next chunk,
so you can push updates over websockets or similar without wrapping each call in
[`asyncio.create_task`](https://docs.python.org/3/library/asyncio-task.html#asyncio.create_task). Keep work bounded — progress runs on the
download's critical path.

[`haul()`][pyhaul.engine.haul] still accepts only synchronous callbacks.

The first call comes as soon as the response headers arrive, before any of the
file is downloaded, so your UI can show the total and the resume position while
it waits for the first chunk.

Pass a [`HaulState`][pyhaul.HaulState] to track progress. Example with a sync hook:

```python
import asyncio

import httpx

from pyhaul import haul_async, HaulState

state = HaulState()


def show_progress(state: HaulState):
    if state.reported_length:
        pct = state.valid_length / state.reported_length * 100
        print(f"\r{pct:.1f}%", end="", flush=True)


async def main():
    url = "https://example.com/file.bin"
    async with httpx.AsyncClient() as client:
        await haul_async(
            url,
            client,
            dest="file.bin",
            state=state,
            on_progress=show_progress,
        )


asyncio.run(main())
```

Across retries, progress can [move backward](../quickstart.md#track-progress).

!!! note "Cancellation and outer timeouts"
    pyhaul only maps **HTTP client** failures (timeouts, disconnects, TLS, etc.)
    to [`TransportError`][pyhaul.transport.errors.TransportError] subclasses.
    **Caller-owned** deadlines — `asyncio.wait_for(...)`, `asyncio.Task.cancel()`, or
    cooperative cancellation — surface as `asyncio.TimeoutError` or
    `asyncio.CancelledError`. Those bypass adapter translation and are **not**
    turned into [`PartialHaulError`][pyhaul.PartialHaulError]; treat them as
    application policy, not transport failure.
