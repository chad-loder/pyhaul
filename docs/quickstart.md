# Quick Start

This walkthrough takes you from installation through a complete
download-resume-retry cycle. It takes about 3 minutes.

## Install

pyhaul has zero required dependencies. Pick an HTTP client extra that matches
what you already use:

=== "httpx"

    ```bash
    pip install "pyhaul[httpx]"
    ```

=== "requests"

    ```bash
    pip install "pyhaul[requests]"
    ```

=== "niquests"

    ```bash
    pip install "pyhaul[niquests]"
    ```

=== "aiohttp"

    ```bash
    pip install "pyhaul[aiohttp]"
    ```

=== "urllib3"

    ```bash
    pip install "pyhaul[urllib3]"
    ```

=== "wreq"

    ```bash
    pip install "pyhaul[wreq]"
    ```

=== "impit"

    ```bash
    pip install "pyhaul[impit]"
    ```

## Download a file

The entire API surface fits in one function: [`haul()`][pyhaul.engine.haul] (or [`haul_async()`][pyhaul.async_engine.haul_async] for
async code). Pass a URL, your HTTP client, and a destination path:

```python
from pathlib import Path
import httpx
from pyhaul import haul

dest = Path("big.zip")
with httpx.Client() as client:
    result = haul("https://example.com/big.zip", client, dest=dest)
    print(f"done: {dest.stat().st_size:,} bytes")
```

`haul()` returns a [`CompleteHaul`][pyhaul._types.CompleteHaul] on success and raises an exception
otherwise. `CompleteHaul` carries the ETag, the content type and a `tree_hash`, which is not the
file's ordinary SHA-256.

## What happens on interruption

If the download is interrupted — network drop, process kill, `Ctrl-C` — two
sidecar files remain on disk:

- `big.zip.part` — the bytes downloaded so far
- `big.zip.part.ctrl` — a binary checkpoint with the cursor position, ETag,
  and block-level hashes

The destination file (`big.zip`) **does not exist** at this point. There is no
state where a partially-written file sits at the final path.

## Resume

To resume, call `haul()` again with the same destination. pyhaul reads the
checkpoint and sends `Range` for the tail of the object. When the checkpoint
holds a **strong** ETag, pyhaul also sends **`If-Range`** with that validator;
weak or missing validators omit **`If-Range`** (byte-range preconditioning only
applies to strong validators). It then appends from where it left off:

```python
# Just call haul() again — it resumes automatically
result = haul("https://example.com/big.zip", client, dest="big.zip")
```

If the remote file's ETag or size changed between attempts, pyhaul discards the
old bytes and restarts from byte 0. If the server sends no ETag, pyhaul can't
detect a new file of the same size.

## Add retry logic

One `haul()` = one HTTP request. When the stream ends early, pyhaul raises
[`PartialHaulError`][pyhaul._types.PartialHaulError] and saves progress. Wrap it in a retry loop:

```python
import time
from pyhaul import haul, PartialHaulError, HaulState

state = HaulState()

with httpx.Client() as client:
    for attempt in range(1, 11):
        try:
            result = haul(
                "https://example.com/big.zip",
                client,
                dest="big.zip",
                state=state,
            )
            print(f"done: {state.valid_length:,} bytes")
            break
        except PartialHaulError as exc:
            print(f"attempt {attempt}: {exc.reason} ({state.valid_length:,} bytes so far)")
            if attempt == 10:
                raise
            time.sleep(min(2**attempt, 30))
```

[`HaulState`][pyhaul._types.HaulState] is an optional mutable bag updated in-place throughout the
download — useful for progress reporting or deciding whether to retry.

## Track progress

Pass `on_progress` to get called once as soon as the response headers arrive,
before any of the file is downloaded, and then after each chunk lands on disk:

```python
def show_progress(state: HaulState) -> None:
    if state.reported_length:
        pct = state.valid_length / state.reported_length * 100
        print(f"\r{pct:.1f}%", end="", flush=True)


result = haul(url, client, dest="big.zip", state=state, on_progress=show_progress)
```

The first call lets your UI respond right away, instead of looking stuck while
the first chunk downloads on a slow connection. It already has the total size,
if the server sent one, and the position the download resumes from, so your
progress bar needs no extra request. `state.bytes_read` can be 0 in that call,
so don't divide by it.

!!! note "Progress can move backward between retries"
    If the remote file changed, or the server ignores `Range`, pyhaul starts
    over: `valid_length` drops to 0, and `reported_length` can change or become
    `None`. Read both from `state` on every call instead of remembering the
    first total or the highest position.

## Look up a file without downloading it

Most programs don't need this. `haul()` never probes, and a progress bar gets
the size from `on_progress`. Use [`probe()`][pyhaul.probe.probe] when you need
to know something *before* you start, such as whether the file fits on disk or
what to name it:

```python
from pyhaul import probe

info = probe("https://example.com/big.zip", client)
print(info.total_length, info.content_type, info.content_disposition)
```

It costs one or two extra requests. The values are what the server claims, and
the file can change before you download it, so treat them as hints.
[`probe_async()`][pyhaul.async_probe.probe_async] does the same for async clients.

## Use the CLI

pyhaul also works as a command-line tool for quick smoke tests:

```bash
python -m pyhaul -o big.zip https://example.com/big.zip
```

The CLI handles retries automatically (up to 20 attempts with exponential
backoff). See [CLI Reference](reference/cli.md) for all options. Note that
the CLI is not a stable interface — for scripting and automation, use the
Python API directly.

## Next steps

- **[Bulk Downloads](guides/bulk-downloads.md)** — parallel downloads,
  interruption handling, and destination file safety
- **[HTTP Client Adapters](guides/adapters.md)** — integrate with your existing
  auth, session pooling, and proxy configuration
- **[Retry Patterns](guides/retry.md)** — advanced retry strategies with
  tenacity and backoff
- **[Async Usage](guides/async.md)** — `haul_async()` with TaskGroup and
  semaphore-based concurrency
