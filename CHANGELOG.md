# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Released versions are published to PyPI at <https://pypi.org/project/pyhaul/#history>.

<!-- version list -->

## v1.2.0 (2026-12-10) — [Release](https://github.com/chad-loder/pyhaul/releases/tag/v1.2.0) · [PyPI](https://pypi.org/project/pyhaul/1.2.0)

Support for [impit](https://github.com/apify/impit), the HTTP client that impersonates browser TLS and
HTTP/2 fingerprints. Install it with `pip install "pyhaul[impit]"`.

### Features

- **impit**: Pass an `impit.Client` or `impit.AsyncClient` to `haul()`, `haul_async()` or `probe()`.
  Supports impit 0.12 and later ([#187](https://github.com/chad-loder/pyhaul/pull/187))
- **impit**: impit always decompresses response bodies. When a server sends an encoded body despite
  `Accept-Encoding: identity`, pyhaul raises `TransportUnsupportedError` before writing anything,
  instead of saving bytes that would break resume and the hash
  ([#187](https://github.com/chad-loder/pyhaul/pull/187))
- **impit**: TLS failures map to `TransportTLSError`, and dropped connections and timeouts raise
  `PartialHaulError` ([#187](https://github.com/chad-loder/pyhaul/pull/187))

### Documentation

- Add impit examples beside every other client, and notes on its timeouts, decompression and
  redirects ([#187](https://github.com/chad-loder/pyhaul/pull/187))
- Retry examples no longer sleep after the last attempt or report success after every attempt
  failed ([#187](https://github.com/chad-loder/pyhaul/pull/187))
- Quote `pip install` extras so the commands work in zsh
  ([#187](https://github.com/chad-loder/pyhaul/pull/187))

### Continuous Integration

- Test impit at its minimum version on Python 3.12
  ([#187](https://github.com/chad-loder/pyhaul/pull/187))


## v1.1.1 (2026-12-08) — [Release](https://github.com/chad-loder/pyhaul/releases/tag/v1.1.1) · [PyPI](https://pypi.org/project/pyhaul/1.1.1)

Fixes for interrupted downloads, damaged files and the `pyhaul` command. Downloads started with
1.0.0 or 1.1.0 still resume.

### Behavior Changes

- **requests, niquests, urllib3**: A redirect loop, or an invalid URL or header, raises the library's
  own error instead of `PartialHaulError`, so retry loops no longer repeat it
  ([#182](https://github.com/chad-loder/pyhaul/pull/182))
- An empty URL raises `ValueError`, as documented
  ([#185](https://github.com/chad-loder/pyhaul/pull/185))
- A destination without a file name raises `DestinationError`
  ([#170](https://github.com/chad-loder/pyhaul/pull/170))

### Bug Fixes

#### Resuming and crash safety

- Raise `PartialHaulError` when a `206` without a total length or `Content-Length` is cut short. The
  truncated file was accepted as complete ([#185](https://github.com/chad-loder/pyhaul/pull/185))
- Check the last saved block before resuming, and every block when the server answers that `.part`
  is already complete ([#172](https://github.com/chad-loder/pyhaul/pull/172))
- Start over when the header of the control file is damaged
  ([#167](https://github.com/chad-loder/pyhaul/pull/167))
- Save progress when Ctrl-C or an error in a callback stops `haul()`
  ([#168](https://github.com/chad-loder/pyhaul/pull/168))
- Keep the checkpoint usable when `haul_async()` is interrupted between writing and hashing a chunk
  ([#173](https://github.com/chad-loder/pyhaul/pull/173))
- Sync the directory after every download, so a power cut can't undo the final rename of a small
  file ([#185](https://github.com/chad-loder/pyhaul/pull/185))

#### Async, paths and Windows

- Don't block the event loop while `haul_async()` checks saved bytes
  ([#169](https://github.com/chad-loder/pyhaul/pull/169))
- Support the longest file names, and long Windows paths on network shares, in deep directories or
  with emoji ([#170](https://github.com/chad-loder/pyhaul/pull/170),
  [#185](https://github.com/chad-loder/pyhaul/pull/185))

#### Command line

- Retry `429`, `503` and other temporary statuses, and honor `Retry-After` up to one hour
  ([#177](https://github.com/chad-loder/pyhaul/pull/177))
- Stop on the first Ctrl-C or SIGTERM, and save progress
  ([#177](https://github.com/chad-loder/pyhaul/pull/177),
  [#182](https://github.com/chad-loder/pyhaul/pull/182))
- Apply `--connect-timeout` and `--read-timeout` with niquests and requests
  ([#182](https://github.com/chad-loder/pyhaul/pull/182))
- Never let a file name taken from the URL point outside the current directory
  ([#182](https://github.com/chad-loder/pyhaul/pull/182))

### Documentation

- Simplify the retry examples ([#176](https://github.com/chad-loder/pyhaul/pull/176))
- Say which HTTP libraries support `TransportRequestOptions.verify`
  ([#185](https://github.com/chad-loder/pyhaul/pull/185))

### Continuous Integration

- Upload coverage without a stored token ([#180](https://github.com/chad-loder/pyhaul/pull/180))
- Unblock Renovate updates and run fewer macOS jobs
  ([#156](https://github.com/chad-loder/pyhaul/pull/156),
  [#178](https://github.com/chad-loder/pyhaul/pull/178))
- Update zizmor and ty, and run the type checkers before each push
  ([#175](https://github.com/chad-loder/pyhaul/pull/175),
  [#179](https://github.com/chad-loder/pyhaul/pull/179),
  [#183](https://github.com/chad-loder/pyhaul/pull/183))

## v1.1.0 (2026-12-08) — [Release](https://github.com/chad-loder/pyhaul/releases/tag/v1.1.0) · [PyPI](https://pypi.org/project/pyhaul/1.1.0)

Mostly reliability fixes for edge cases: badly behaved servers, and downloads that are interrupted
at an awkward moment.

### Behavior Changes

- `on_progress` gets one extra call, with no new bytes, before the first chunk. Callbacks that count
  calls or divide by `bytes_read` need to allow for it
  ([#127](https://github.com/chad-loder/pyhaul/pull/127))
- A strong ETag that changed between attempts raises `PartialHaulError` instead of
  `ServerMisconfiguredError`, so retry loops handle it
  ([#117](https://github.com/chad-loder/pyhaul/pull/117))
- A response with more bytes than the server announced raises `ServerMisconfiguredError` instead of
  being saved ([#122](https://github.com/chad-loder/pyhaul/pull/122))
- `probe()` and `probe_async()` raise the HTTP library's own errors instead of `TransportError`, and
  `UnexpectedStatusError` for anything other than a file
  ([#128](https://github.com/chad-loder/pyhaul/pull/128))
- **httpx, urllib3, wreq**: A failed TLS handshake, such as a bad certificate, raises the library's
  own error instead of `PartialHaulError`, so retry loops no longer repeat it
  ([#148](https://github.com/chad-loder/pyhaul/issues/148))
- Canceling `haul_async()` waits for the disk step in progress
  ([#132](https://github.com/chad-loder/pyhaul/pull/132))

### Features

- Call `on_progress` as soon as the response headers arrive, so a progress bar can show the resume
  position, and the total if known, right away
  ([#127](https://github.com/chad-loder/pyhaul/pull/127))
- Declare support for free-threaded Python 3.14 and 3.15, now tested in CI
  ([#152](https://github.com/chad-loder/pyhaul/issues/152))
- Add `CompleteHaul.tree_hash`, a clearer name for `sha256`, which isn't the file's SHA-256. The old
  name still works, and the CLI no longer prints the hash
  ([#158](https://github.com/chad-loder/pyhaul/issues/158))

### Bug Fixes

#### Badly behaved servers

- Start over when the file changed on a server that ignores `If-Range`, instead of mixing two
  versions or failing on every retry ([#117](https://github.com/chad-loder/pyhaul/pull/117))
- Resume when the ETag is unquoted or contains a backslash, a space or non-ASCII bytes
  ([#120](https://github.com/chad-loder/pyhaul/pull/120))
- Stop when a server sends more bytes than it announced, and reject absurd lengths
  ([#122](https://github.com/chad-loder/pyhaul/pull/122))
- Download empty files from servers that answer `416`, such as GitHub Pages, S3 and Google Cloud
  Storage. S3 and Google Cloud Storage need a second attempt
  ([#126](https://github.com/chad-loder/pyhaul/pull/126),
  [#129](https://github.com/chad-loder/pyhaul/pull/129))
- Make `probe()` work when `HEAD` fails or reports the wrong size, and never download the whole file
  when the server ignores `Range` ([#122](https://github.com/chad-loder/pyhaul/pull/122),
  [#128](https://github.com/chad-loder/pyhaul/pull/128))
- Return `None` for malformed `Retry-After` values instead of raising
  ([#136](https://github.com/chad-loder/pyhaul/pull/136))
- **wreq**: Raise `PartialHaulError`, which allows a retry, when the server hangs up without
  answering ([#134](https://github.com/chad-loder/pyhaul/pull/134))

#### Resuming and crash safety

- Resume when the checkpoint header needs no padding. Downloads of 256 MiB to 4 GiB from nginx
  always restarted from the beginning ([#110](https://github.com/chad-loder/pyhaul/pull/110))
- Keep `.part` and its checkpoint consistent if the process is killed at any point
  ([#119](https://github.com/chad-loder/pyhaul/pull/119))
- Finish short disk writes, so a nearly full disk can't leave a gap in the file
  ([#138](https://github.com/chad-loder/pyhaul/pull/138))
- **requests, niquests, urllib3**: Raise `PartialHaulError`, which allows a retry, when the
  connection is lost during the TLS handshake
  ([#148](https://github.com/chad-loder/pyhaul/issues/148))
- **httpx, aiohttp, niquests (async), requests, urllib3**: Keep what a connection delivered before
  it failed, even if that was less than 64 KiB. Downloads could get stuck when every connection
  failed that early ([#154](https://github.com/chad-loder/pyhaul/issues/154))

#### Threads, async and Windows

- Close `.part` only once after a lost connection. The second close could close a file or socket
  that another thread had just opened ([#143](https://github.com/chad-loder/pyhaul/pull/143))
- **aiohttp**: Raise `PartialHaulError`, which allows a retry, when the session's total timeout runs
  out. By default that is after 5 minutes ([#147](https://github.com/chad-loder/pyhaul/issues/147))
- Never save an async checkpoint after a failed disk sync
  ([#143](https://github.com/chad-loder/pyhaul/pull/143))
- Clean up fully when `haul_async()` is canceled, without leaving disk work running
  ([#132](https://github.com/chad-loder/pyhaul/pull/132),
  [#145](https://github.com/chad-loder/pyhaul/pull/145))
- Replace an existing destination file on Windows instead of failing at the end of the download
  ([#140](https://github.com/chad-loder/pyhaul/pull/140))

### Documentation

- Document `probe()`, and say that `haul()` doesn't need it
  ([#128](https://github.com/chad-loder/pyhaul/pull/128))
- Explain that progress can move backward between retries
  ([#127](https://github.com/chad-loder/pyhaul/pull/127))
- Explain which errors raise `PartialHaulError`, and stop the retry examples from repeating bad
  certificates
- Limit how long the retry examples wait when a server sends a very long `Retry-After`
  ([#136](https://github.com/chad-loder/pyhaul/pull/136))

### Continuous Integration

- Test requests and urllib3 without niquests, which replaces urllib3 with a fork
  ([#123](https://github.com/chad-loder/pyhaul/pull/123))
- Update publishing tools with known vulnerabilities
  ([#115](https://github.com/chad-loder/pyhaul/pull/115))
- Run the publish jobs on Ubuntu 24.04 ([#146](https://github.com/chad-loder/pyhaul/pull/146))
- Pin the Renovate image, enforce its 14-day cooldown and drop semgrep
  ([#111](https://github.com/chad-loder/pyhaul/pull/111),
  [#112](https://github.com/chad-loder/pyhaul/pull/112),
  [#113](https://github.com/chad-loder/pyhaul/pull/113),
  [#141](https://github.com/chad-loder/pyhaul/pull/141))

## v1.0.0 (2026-10-15) — [Release](https://github.com/chad-loder/pyhaul/releases/tag/v1.0.0) · [PyPI](https://pypi.org/project/pyhaul/1.0.0)

### Features

- Declare Production/Stable and Python 3.15 support
  ([#93](https://github.com/chad-loder/pyhaul/pull/93),
  [`d56343a`](https://github.com/chad-loder/pyhaul/commit/d56343a2b57f94d290c829685fef95c95ffeb131))


## v0.8.0 (2026-10-08) — [Release](https://github.com/chad-loder/pyhaul/releases/tag/v0.8.0) · [PyPI](https://pypi.org/project/pyhaul/0.8.0)

### Bug Fixes

- **transport**: Keep wreq response bodies undecoded, and cover wreq wherever the docs list clients
  ([#90](https://github.com/chad-loder/pyhaul/pull/90),
  [`bbedae8`](https://github.com/chad-loder/pyhaul/commit/bbedae87ff005aa91fad6cbf72a758a82366fd01))

### Features

- **transport**: Add a sync wreq adapter for wreq.blocking.Client, and map wreq body and decoding
  failures to connection errors ([#91](https://github.com/chad-loder/pyhaul/pull/91),
  [`05d9b67`](https://github.com/chad-loder/pyhaul/commit/05d9b67c7a934d3a3cd45ddfdb3c76c6ec733fcf))


## v0.7.1 (2026-10-08) — [Release](https://github.com/chad-loder/pyhaul/releases/tag/v0.7.1) · [PyPI](https://pypi.org/project/pyhaul/0.7.1)

### Bug Fixes

- **ci**: Bind the publish index to the deployment environment and allow production PyPI only from
  release tags ([#88](https://github.com/chad-loder/pyhaul/pull/88),
  [`bd6f3aa`](https://github.com/chad-loder/pyhaul/commit/bd6f3aa5cdf8f610c3e8a9f6da5bc7836aa42e1f))

- **release**: Create annotated tags in release-tag so signed-tag configs work
  ([#84](https://github.com/chad-loder/pyhaul/pull/84),
  [`26257e4`](https://github.com/chad-loder/pyhaul/commit/26257e47d5ca661a46b0cba383d2083c8ea3928a))

### Continuous Integration

- Harden CI gating for forks, merge queues, workflow scanning, and Renovate
  ([#87](https://github.com/chad-loder/pyhaul/pull/87),
  [`54f40ba`](https://github.com/chad-loder/pyhaul/commit/54f40ba870a76d9a510935c86c5bda33f9f0ce92))

### Documentation

- Cover every HTTP client in snippet tabs, enforce it in the docs build, and harden versioned
  deploys ([#86](https://github.com/chad-loder/pyhaul/pull/86),
  [`4dbe8a7`](https://github.com/chad-loder/pyhaul/commit/4dbe8a77d9a09fad3aefc5a77bba0e2798fa5bbe))

- Publish versioned docs with mike (release tags as X.Y/latest, main as dev)
  ([#85](https://github.com/chad-loder/pyhaul/pull/85),
  [`a8a01da`](https://github.com/chad-loder/pyhaul/commit/a8a01daa6a87e94f84f621c910f94f8ebc8e995c))


## v0.7.0 (2026-10-08) — [Release](https://github.com/chad-loder/pyhaul/releases/tag/v0.7.0) · [PyPI](https://pypi.org/project/pyhaul/0.7.0)

### Bug Fixes

- **alloc**: Fall back to sparse sizing when Darwin F_PREALLOCATE returns ENOSPC
  ([#78](https://github.com/chad-loder/pyhaul/pull/78),
  [`2c71fc1`](https://github.com/chad-loder/pyhaul/commit/2c71fc1356c3a53a9a58e52e4f9e8aaf10a0f88d))

- **release**: Add --repo flag to gh release upload and upgrade download-artifact
  ([#51](https://github.com/chad-loder/pyhaul/pull/51),
  [`0fb66ac`](https://github.com/chad-loder/pyhaul/commit/0fb66acf150a324543b484ce5f32a187469de758))

- **transport**: Support wreq 0.13 memoryview chunks zero-copy and always close wreq responses
  ([#81](https://github.com/chad-loder/pyhaul/pull/81),
  [`06c8d61`](https://github.com/chad-loder/pyhaul/commit/06c8d6159035d8bd2ce14759266949348000bc8b))

### Chores

- **config**: Migrate config renovate.json ([#54](https://github.com/chad-loder/pyhaul/pull/54),
  [`fadf50d`](https://github.com/chad-loder/pyhaul/commit/fadf50d7ac48685e507251e07179cfe4ecf0277e))

- **deps**: Refresh lockfile, dev tools, actions, and hooks; add HTTP client minimum-version policy
  ([#82](https://github.com/chad-loder/pyhaul/pull/82),
  [`d86a46b`](https://github.com/chad-loder/pyhaul/commit/d86a46b24c8d224c1747836bfcad74c932184c52))

### Continuous Integration

- Bump build-and-inspect-python-package to v3.0.1 for metadata 2.5 support
  ([#80](https://github.com/chad-loder/pyhaul/pull/80),
  [`fb8d51e`](https://github.com/chad-loder/pyhaul/commit/fb8d51e83def651310454c1af662aeb8fb3f02d7))

### Documentation

- Fix mkdocs strict autoref targets for async guide
  ([#53](https://github.com/chad-loder/pyhaul/pull/53),
  [`03cb1ea`](https://github.com/chad-loder/pyhaul/commit/03cb1eaebbc7012a3cd5bbae32342914acbdf7f9))

- Streamline readme and consolidate documentation
  ([#52](https://github.com/chad-loder/pyhaul/pull/52),
  [`4244a1e`](https://github.com/chad-loder/pyhaul/commit/4244a1ef87fdb8a835bcc7e4577b4b21fc3eb97c))

- **pypi**: Backlink to PyPI from README, docs, CHANGELOG, and future releases
  ([#59](https://github.com/chad-loder/pyhaul/pull/59),
  [`11c4a96`](https://github.com/chad-loder/pyhaul/commit/11c4a961093c1bd7554abbfa7e8d4990e17fce61))

### Features

- **transport**: Add wreq-python async adapter + pyhaul[wreq] extra
  ([#79](https://github.com/chad-loder/pyhaul/pull/79),
  [`878261e`](https://github.com/chad-loder/pyhaul/commit/878261eed7eb870f054bf6ad2a7df155b4c16411))

### Testing

- Run the live fault suite against async adapters with a rotating reduced CI matrix
  ([#79](https://github.com/chad-loder/pyhaul/pull/79),
  [`878261e`](https://github.com/chad-loder/pyhaul/commit/878261eed7eb870f054bf6ad2a7df155b4c16411))


## [0.6.0](https://github.com/chad-loder/pyhaul/compare/v0.5.0...v0.6.0) (2026-05-02)


### Features

* **probe:** probe API, stream_head transport, and download stack updates ([#42](https://github.com/chad-loder/pyhaul/issues/42)) ([0e89255](https://github.com/chad-loder/pyhaul/commit/0e8925567af98109116473e06c26acf21c2a84b6))
* **transport:** optional headers, prepare_headers hook, and session proxy ([#37](https://github.com/chad-loder/pyhaul/issues/37)) ([d3e383b](https://github.com/chad-loder/pyhaul/commit/d3e383b9cfef3d23f4e40e30db0ccb7d1dd6a0f9))


### Bug Fixes

* **ci:** correct action SHA pins in docs workflow ([#31](https://github.com/chad-loder/pyhaul/issues/31)) ([edf13cc](https://github.com/chad-loder/pyhaul/commit/edf13cc7c14d36ea50c3cbb1e203c3d1309e9d5a))
* consistent PartialHaulError for retryable transport errors ([#36](https://github.com/chad-loder/pyhaul/issues/36)) ([a1f41dd](https://github.com/chad-loder/pyhaul/commit/a1f41dda39e0bd45279c76678e7407962bd0a54d))
* http protocol edge cases for ETags, ranges, and headers ([#41](https://github.com/chad-loder/pyhaul/issues/41)) ([5de10d8](https://github.com/chad-loder/pyhaul/commit/5de10d8c4d867c8b8327a43bc8ae2251760e1acb))
* **session:** thread-safe adapter registry with lock and tuple COW ([#39](https://github.com/chad-loder/pyhaul/issues/39)) ([a6486bb](https://github.com/chad-loder/pyhaul/commit/a6486bbf9941b8d10a12395dcbab8422652f68e2))


### Documentation

* tabbed examples for async and landing page, fix docstring rendering ([#33](https://github.com/chad-loder/pyhaul/issues/33)) ([215a0be](https://github.com/chad-loder/pyhaul/commit/215a0be827470cc6517474f86b32601f02d6da4a))

## [0.5.0](https://github.com/chad-loder/pyhaul/compare/v0.4.0...v0.5.0) (2026-04-28)


### Documentation

* add ProperDocs documentation site with CI/CD pipeline ([#28](https://github.com/chad-loder/pyhaul/issues/28)) ([1a21ad9](https://github.com/chad-loder/pyhaul/commit/1a21ad91022ad6e0855ea971264cd970afae182d))
* **contributing:** note GitHub App must be installed or token step 404s ([#18](https://github.com/chad-loder/pyhaul/issues/18)) ([82b6d5b](https://github.com/chad-loder/pyhaul/commit/82b6d5b9743c5698c845b9c4191edb5567b28930))
* refresh CONTRIBUTING.md for prek and current lint targets ([#27](https://github.com/chad-loder/pyhaul/issues/27)) ([de5d756](https://github.com/chad-loder/pyhaul/commit/de5d756a95fa1559ee93b42b81b9069ed02a6281))


### Chores

* override release version to 0.5.0 ([#30](https://github.com/chad-loder/pyhaul/issues/30)) ([a601b04](https://github.com/chad-loder/pyhaul/commit/a601b043605a49169489e680ae14e6d6989ce6de))

## [0.4.0](https://github.com/chad-loder/pyhaul/compare/v0.3.0...v0.4.0) (2026-04-27)


### Features

* binary checkpoints and incremental tree hashing ([#7](https://github.com/chad-loder/pyhaul/issues/7)) ([10eb5c7](https://github.com/chad-loder/pyhaul/commit/10eb5c7eac7cfa03e28639c0074b0b9d4cebc660))
* tail hash verification and test reliability improvements ([#10](https://github.com/chad-loder/pyhaul/issues/10)) ([f862d43](https://github.com/chad-loder/pyhaul/commit/f862d4368d493cd8a24288ea0bffb6f29bd67d6d))
* upgrade V4 format with framed TLVs and 8-byte alignment ([#13](https://github.com/chad-loder/pyhaul/issues/13)) ([42651ce](https://github.com/chad-loder/pyhaul/commit/42651ce9dc53a1d0852aa7c3cdd4ee51b57eedbd))


### Bug Fixes

* close urllib3 response to prevent socket leaks ([#11](https://github.com/chad-loder/pyhaul/issues/11)) ([de6c6aa](https://github.com/chad-loder/pyhaul/commit/de6c6aa152ef1370f6a582a20aca1d946b48794d))


### Documentation

* add RFC-style `docs/SPEC.md` and fix rumdl command in justfile ([#12](https://github.com/chad-loder/pyhaul/issues/12)) ([183eeda](https://github.com/chad-loder/pyhaul/commit/183eeda5cb1b5202ed953bd4ce40aeb8ae9825e6))
* finalize `docs/SPEC.md` (alignment + strategy) ([#14](https://github.com/chad-loder/pyhaul/issues/14)) ([734f4c7](https://github.com/chad-loder/pyhaul/commit/734f4c78e08a0d78103b516456d0f19ce9fd5f48))
* update checkpoint format description to binary ([#9](https://github.com/chad-loder/pyhaul/issues/9)) ([661de1c](https://github.com/chad-loder/pyhaul/commit/661de1ccd50b8986fa8a201bc44ebb585501d0de))

## [0.3.0](https://github.com/chad-loder/pyhaul/compare/v0.2.1...v0.3.0) (2026-04-26)

### Features

- initial release of pyhaul ([e661cbe](https://github.com/chad-loder/pyhaul/commit/e661cbed13166549c2a3b403036386383fdd596b))

### Documentation

- v0.2.1 aiohttp readme, pypi keyword, and merge dev ([#3](https://github.com/chad-loder/pyhaul/issues/3)) ([526c973](https://github.com/chad-loder/pyhaul/commit/526c973281accb16db94f867589f2e54e809df87))

## [0.2.1](https://github.com/chad-loder/pyhaul/compare/v0.2.0...v0.2.1) (2026-04-26)

### Documentation

- Document **aiohttp** as a supported async client; add the `aiohttp` PyPI keyword.

## [0.2.0](https://github.com/chad-loder/pyhaul/compare/v0.1.0...v0.2.0) (2026-04-26)

### Features

- initial release of pyhaul ([e661cbe](https://github.com/chad-loder/pyhaul/commit/e661cbed13166549c2a3b403036386383fdd596b))

## [Unreleased]

### Added

- Cursor-based single-range resume engine (sync and async).
- Crash-safe persistence via `.part` + `.part.ctrl` (binary checkpoint) files.
- Transport adapters for httpx, niquests, requests, and urllib3.
- Async engine with niquests and httpx async adapters.
- `Content-Range` parser with full RFC 9110 coverage.
- CLI (`pyhaul` command) with proxy, TLS, timeout, and backend selection.
- `posix_fallocate` / `ftruncate` pre-allocation for reduced fragmentation.

### Changed

- Build system switched from hatchling to uv-build.
- Architecture rewritten from multi-piece parallel model to single-range
  cursor model.

## [0.1.0] - 2026-04-18

- Project bootstrapped.
