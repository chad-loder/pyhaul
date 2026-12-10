# pyhaul

**Resumable HTTP downloads for Python. Bring your own client.**

pyhaul borrows your existing HTTP session and handles byte-range negotiation,
crash-safe checkpointing, and validation. One call to [`haul()`][pyhaul.engine.haul] = one request.
It either succeeds, or it saves progress so the next call resumes.

Install [`pyhaul`](https://pypi.org/project/pyhaul/) from PyPI — pick the extra matching your HTTP client:

=== "httpx"

    ```bash
    pip install pyhaul[httpx]
    ```

    ```python
    import time
    import httpx
    from pathlib import Path
    from pyhaul import haul, PartialHaulError

    dest = Path("big.zip")
    with httpx.Client() as client:
        result = None
        for _ in range(10):
            try:
                result = haul("https://example.com/big.zip", client, dest=dest)
                break
            except PartialHaulError:
                time.sleep(1)  # network error: wait, then resume
        if result is None:
            raise SystemExit("download failed")

    print(f"done: {dest.stat().st_size:,} bytes")
    ```

=== "aiohttp"

    ```bash
    pip install pyhaul[aiohttp]
    ```

    ```python
    import asyncio
    import aiohttp
    from pathlib import Path
    from pyhaul import haul_async, PartialHaulError


    async def main():
        dest = Path("big.zip")
        async with aiohttp.ClientSession() as session:
            result = None
            for _ in range(10):
                try:
                    result = await haul_async("https://example.com/big.zip", session, dest=dest)
                    break
                except PartialHaulError:
                    await asyncio.sleep(1)  # network error: wait, then resume
            if result is None:
                raise SystemExit("download failed")
        print(f"done: {dest.stat().st_size:,} bytes")


    asyncio.run(main())
    ```

=== "requests"

    ```bash
    pip install pyhaul[requests]
    ```

    ```python
    import time
    import requests
    from pathlib import Path
    from pyhaul import haul, PartialHaulError

    dest = Path("big.zip")
    with requests.Session() as session:
        result = None
        for _ in range(10):
            try:
                result = haul("https://example.com/big.zip", session, dest=dest)
                break
            except PartialHaulError:
                time.sleep(1)  # network error: wait, then resume
        if result is None:
            raise SystemExit("download failed")

    print(f"done: {dest.stat().st_size:,} bytes")
    ```

=== "niquests"

    ```bash
    pip install pyhaul[niquests]
    ```

    ```python
    import time
    import niquests
    from pathlib import Path
    from pyhaul import haul, PartialHaulError

    dest = Path("big.zip")
    with niquests.Session() as session:
        result = None
        for _ in range(10):
            try:
                result = haul("https://example.com/big.zip", session, dest=dest)
                break
            except PartialHaulError:
                time.sleep(1)  # network error: wait, then resume
        if result is None:
            raise SystemExit("download failed")

    print(f"done: {dest.stat().st_size:,} bytes")
    ```

=== "urllib3"

    ```bash
    pip install pyhaul[urllib3]
    ```

    ```python
    import time
    import urllib3
    from pathlib import Path
    from pyhaul import haul, PartialHaulError

    dest = Path("big.zip")
    pool = urllib3.PoolManager()
    result = None
    for _ in range(10):
        try:
            result = haul("https://example.com/big.zip", pool, dest=dest)
            break
        except PartialHaulError:
            time.sleep(1)  # network error: wait, then resume
    if result is None:
        raise SystemExit("download failed")

    print(f"done: {dest.stat().st_size:,} bytes")
    pool.clear()
    ```

=== "wreq"

    ```bash
    pip install pyhaul[wreq]
    ```

    ```python
    import asyncio
    import wreq
    from pathlib import Path
    from pyhaul import haul_async, PartialHaulError


    async def main():
        dest = Path("big.zip")
        async with wreq.Client() as client:
            result = None
            for _ in range(10):
                try:
                    result = await haul_async("https://example.com/big.zip", client, dest=dest)
                    break
                except PartialHaulError:
                    await asyncio.sleep(1)  # network error: wait, then resume
            if result is None:
                raise SystemExit("download failed")
        print(f"done: {dest.stat().st_size:,} bytes")


    asyncio.run(main())
    ```

=== "impit"

    ```bash
    pip install pyhaul[impit]
    ```

    ```python
    import impit
    from pathlib import Path
    from pyhaul import haul, PartialHaulError

    dest = Path("big.zip")
    with impit.Client(browser="chrome", timeout=None) as client:
        for _ in range(10):
            try:
                result = haul("https://example.com/big.zip", client, dest=dest)
                break
            except PartialHaulError:
                pass

    print(f"done: {dest.stat().st_size:,} bytes")
    ```

## Guarantees

- **The destination file will not exist until download is complete.** Incomplete
  data lives in a `.part` file; on completion it is atomically moved into place.
- **Interrupted downloads resume when possible.** Kill the process, lose the
  network — the next `haul()` picks up from the last durable byte.
- **If the remote resource changes, retry will not corrupt.** ETag-based
  validation detects changes between attempts.
- **Your HTTP client is borrowed, not owned.** pyhaul never creates, configures,
  or closes sessions.
- **[Errors tell you what to do next.](reference/exceptions.md#when-a-download-fails)**
  `PartialHaulError` means the network failed: call `haul()` again.
  `UnexpectedStatusError` means the server said no, and includes any
  `Retry-After` time, already parsed. Other errors from your HTTP library reach
  you unchanged.

## Where to go next

<div class="grid cards" markdown>

-   **[Quick Start](quickstart.md)**

    Install pyhaul, download a file, resume after failure — in under 3 minutes.

-   **[Bulk Downloads](guides/bulk-downloads.md)**

    Parallel downloads, interruption handling, and when you can safely access
    the destination file.

-   **[HTTP Client Adapters](guides/adapters.md)**

    Use pyhaul with httpx, requests, aiohttp, niquests, wreq, impit, or urllib3 — including
    auth and session integration.

-   **[API Reference](reference/api.md)**

    Complete reference for `haul()`, `haul_async()`, types, and state.

</div>
