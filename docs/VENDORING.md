# Vendored Dependencies

## samsungframetv

This component bundles ("vendors") a copy of `samsungframetv`, the successor to the
`samsungtvws` library, in `custom_components/frame_art_shuffler/samsungframetv/`.

- **Current version:** 4.4.0 (released 10 Dec 2026, upstream tag `4.4.0`, commit `04d0cdf`)
- **Upstream:** [NickWaterton/samsung-tv-ws-api](https://github.com/NickWaterton/samsung-tv-ws-api)
- **Previous:** `samsungtvws` 3.0.5 in `samsungtvws/` (Dec 2025 snapshot), replaced 2026-12-14

### Why vendor?
Home Assistant's built-in `samsungtv` integration depends on an older `samsungtvws`, and
Python can't load two versions of one package. Bundling the library inside our package
isolates it. (`flow_utils.py`'s pairing fallback still imports HA's `samsungtvws`; that is
deliberate and separate.)

### Local patches
Each one is marked with a `vendored` comment in the source. Re-apply them after updating.

1. **`remote.py`**: `from samsungframetv.event import …` is made relative
   (`from .event import …`). The absolute import fails when the package is vendored.
2. **`async_remote.py`**: `async_timeout.timeout` is replaced with `asyncio.timeout`, so
   there's no dependency on the deprecated `async_timeout` package.
3. **`async_connection.py` `close()`**: lets go of `connection` and `_recv_loop` before
   awaiting anything, and suppresses errors from the receive loop. Upstream looks at
   `self` again after waiting for the TV to answer the close; if another task has
   reconnected by then, it waits forever on the new receive loop and discards the new
   connection. (Also covers our 3.0.5 patch `2cfbef9`.)

### Behaviour handled in `frame_tv.py` instead of patched
- **No answer to `select_image` / `delete_list` raises.** Upstream sends both as
  "no_reply" requests and returns `None` on timeout, because some older TVs never answer
  them. Our Frames do answer, so `_FrameArtClient` checks the reply and raises. This
  replaces our 3.0.5 `wait_for_response` patch (`c3ebf0c`).
- **The library's fail-fast cooldown is reset on reconnect.** After 3 unanswered art
  requests, 4.x closes the connection and rejects requests for 30–240 s.
  `TVConnectionManager.ensure_connected()` judges staleness itself (with the
  `get_artmode()` probe), so it calls `reset_art_service()` before opening a fresh
  connection.
- **One connection, always listened to.** Several tasks share the art client. Upstream
  doesn't guard against two of them reconnecting at once, which can leave a connection
  open with nothing reading its replies. `_FrameArtClient` opens and listens under a lock
  (`_connect_and_listen()`) and checks that the receive loop belongs to the current
  connection (`is_listening()`).
- **No file I/O on the event loop.** Upstream reads the token file (on every
  connection) and image files (in `upload`) with plain `open()`, which HA 2026.12 flags.
  `_TokenOffLoop` (used by `_FrameArtClient` and by `_Remote`, the remote channel) reads the
  token in an executor before each connect, and serves and saves it without touching disk
  on the loop. Use `_Remote`, not the library's class. `_FrameArtClient.upload()` reads a local path in an executor and passes the bytes on, with `file_type`
  taken from the suffix.
- `_SamsungTVAsyncArtNoInit` is gone: 4.x no longer calls the blocking `get_token()` from
  the constructor.

### Dropped 3.0.5 patches (upstream has them)
- `artmode_status` `.get('value')` guard (`2cfbef9`).
- `wait_for_response` timeout propagation (`c3ebf0c`): replaced by `_FrameArtClient`
  above, plus upstream's `_check_reply` for requests that must be answered.

### Also fixed by 4.4.0
- `open()` now bounds the wait for `ms.channel.connect` / `ms.channel.ready` with a
  timeout. Under 3.0.5 a 4 s connectivity check stalled for 80 s against a TV falling
  asleep (2026-12-05).

### How to update
1. Clone upstream and check out the release tag.
2. Replace `custom_components/frame_art_shuffler/samsungframetv/` with the upstream
   `samsungframetv/` directory.
3. Re-apply the local patches above (`grep -rn vendored` in the old copy lists them).
4. Check the "handled in `frame_tv.py`" items still hold, especially whether
   `select_image` / `delete_list` are still `no_reply`.
5. Check for new absolute `samsungframetv.` imports and new third-party imports (we rely
   on HA providing `aiohttp`, `websockets>=13`, `requests` and `cryptography`).
6. Run `pytest`. `TestFrameArtClientNoAnswer`, `TestFrameArtClientFileIO`,
   `TestReconnectResetsArtService` and `TestSharedConnection` cover the items above.
