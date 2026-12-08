# Exceptions

## When a download fails

| What happened | What you get | What to do |
| --- | --- | --- |
| Network problem, like a dropped connection or a timeout | `PartialHaulError` | Call `haul()` again to resume |
| Server is busy, like a 429 or 503 | `UnexpectedStatusError` with `is_transient` set | Wait at least `retry_after_seconds`, if the server sent it, then call `haul()` again. Give up if that's too long |
| Any other HTTP error, like a 404 | `UnexpectedStatusError` | Usually, give up |
| Anything else your HTTP library raises, like a bad certificate | That same exception, unchanged | Handle it as you already do |

pyhaul raises a few rarer errors of its own, such as `DestinationError` for a bad
path. They all inherit from `HaulError`.

## Exception hierarchy

```text
HaulError
├── PartialHaulError
├── UnexpectedStatusError
├── ServerMisconfiguredError
├── ContentRangeError
├── ControlFileError
└── DestinationError
```

## Reference

| Exception | When | Retryable? |
| --- | --- | --- |
| `PartialHaulError` | Retryable network error: dropped or refused connection, timeout, incomplete download. | Yes — call `haul()` again; progress is saved |
| `UnexpectedStatusError` | Server returned a non-download status (408, 429, 5xx, 404, …). | Lets caller decide — check `exc.is_transient` / `exc.is_server_error` |
| `ServerMisconfiguredError` | Server violated HTTP in a way that prevents safe resume. | No |
| `ContentRangeError` | 206 `Content-Range` doesn't match the requested range. | Often yes |
| `ControlFileError` | `.part.ctrl` is corrupt or version-mismatched. | Auto-recovers — corrupt checkpoint is discarded on next attempt |
| `DestinationError` | Destination path can't accommodate sidecar files. | No — fix the path |
| *Your HTTP library's exception* | Errors a retry won't fix, like a bad certificate. | No |
| `TransportError` | Only for authors of [custom adapters](../guides/custom-transport.md#error-mapping-optional-but-recommended). | — |

## Details

::: pyhaul._types.HaulError
    options:
      show_source: false

::: pyhaul._types.PartialHaulError
    options:
      show_source: false

::: pyhaul._types.UnexpectedStatusError
    options:
      show_source: false

The `.headers` attribute is a [`TransportHeaders`](headers.md) — an immutable,
case-insensitive mapping with multi-value support and automatic redaction of
sensitive values in logs.

::: pyhaul._types.ServerMisconfiguredError
    options:
      show_source: false

::: pyhaul._types.ContentRangeError
    options:
      show_source: false

::: pyhaul._types.ControlFileError
    options:
      show_source: false

::: pyhaul._types.DestinationError
    options:
      show_source: false

::: pyhaul.transport.errors.TransportError
    options:
      show_source: false

::: pyhaul.transport.errors.TransportConnectionError
    options:
      show_source: false

::: pyhaul.transport.errors.TransportTLSError
    options:
      show_source: false

::: pyhaul.transport.errors.TransportHTTPError
    options:
      show_source: false

::: pyhaul.transport.errors.TransportUnsupportedError
    options:
      show_source: false
