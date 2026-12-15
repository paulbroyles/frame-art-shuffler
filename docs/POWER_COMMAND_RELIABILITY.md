# Power Command Reliability

## Issue: REST API Timing

Samsung Frame TVs occasionally have timing issues where the REST API endpoint used during client initialization is temporarily unavailable or slow to respond.

## Symptoms

```bash
$ python scripts/frame_tv_cli.py 192.168.1.249 off
Error: Unable to connect to TV 192.168.1.249: TV unreachable or feature not supported

$ python scripts/frame_tv_cli.py 192.168.1.249 status
TV is in art mode

$ python scripts/frame_tv_cli.py 192.168.1.249 off
Power off command sent  # Works now
```

## Root Cause

The `tv_on()` (after sending Wake-on-LAN) and `tv_off()` functions use the remote control interface, which requires initializing a `SamsungTVWS` client. During initialization, the library:

1. Connects to the REST API endpoint (`http://TV_IP:8001/api/v2/`)
2. Calls `get_model_year()` to determine TV capabilities
3. If the REST API doesn't respond quickly → initialization fails

**Why it's intermittent:**
- REST API may be in a low-power state
- TV just woke from sleep/screen-off
- Network interface settling after mode change
- Timing/race conditions

**Why subsequent attempts work:**
- The first connection "warms up" the REST API
- TV's network interface becomes fully active
- Caches/buffers are populated

## Solution: Automatic Retry

Added Wake-on-LAN support and retry logic to `tv_on()` plus retries for `tv_off()`:

```python
_POWER_COMMAND_RETRIES = 4  # Try up to 4 times
_POWER_RETRY_DELAY = 2      # Wait 2 seconds between retries

_send_wake_on_lan(mac_address)
time.sleep(_WOL_WAKE_DELAY)

for attempt in range(_POWER_COMMAND_RETRIES):
    if attempt > 0:
        time.sleep(_POWER_RETRY_DELAY)
    try:
        remote = _build_client(ip, token_path)
        remote.open()
        remote.send_key("KEY_POWER")  # or hold_key for off
        remote.close()
        return  # Success!
    except Exception as err:
        # Log and try again
        last_error = err
```

## Benefits

- **Transparent to user**: Retry happens automatically
- **Fast when working**: First attempt usually succeeds (no delay)
- **Reliable when flaky**: Second attempt catches timing issues
- **Logged for debugging**: Can see retry attempts in debug logs

## Alternative Considered: Longer Timeout

We could increase `DEFAULT_TIMEOUT` in `const.py`, but:
- ❌ Slows down all operations (even successful ones)
- ❌ Doesn't solve race conditions
- ❌ Makes failures take longer to report
- ✅ Retry is better: fast when working, resilient when needed

## Monitoring

With debug logging enabled:
```
DEBUG:tv_on attempt 1 failed: TV unreachable
DEBUG:Retrying tv_on attempt 2/2
DEBUG:tv_on succeeded on attempt 2
```

## WOL Wake Reliability

`tv_on()` sends two WOL magic packets (with a 12-second gap) but does **not** verify
the TV actually woke or retry on failure — it always returns `True`. This differs from
`tv_off()` which retries up to 4 times.

As of March 2026 this has not been a problem in practice. WOL unreliability observed
in March 2026 (upstream) turned out to be caused by the `samsungtv_smart` HA
integration continuously pinging the TV on port 9197 (every 1 second) and opening
WebSocket connections, which prevented the TV from entering proper deep sleep. Removing
`samsungtv_smart` for the affected TV resolved the issue.

**If WOL failures resurface in the future**, adding retry logic to `tv_on()` would be
straightforward — check `is_screen_on()` after the wake sequence, and if still off,
retry WOL (up to 3 attempts with a short delay). The motion handler
(`async_handle_motion`) also does not call `set_art_mode()` after `tv_on()` unlike
other power-on paths (service handler, power switch) — adding that call could improve
wake reliability if the TV needs an explicit art mode activation after WOL.

## There Is No Silent Wake (2026-12-13)

**One Wake-on-LAN packet lights a sleeping Frame's screen.** The old model — a first
packet wakes the network interface with the screen dark, a second lights the screen —
is wrong, and the silent paths that relied on it have been removed.

Measured on our Kitchen Frame (QN32LS03C, 2023) from the HA log, 5–12 Dec 2026: of 9
"single packet — network wake only, screen stays off" wakes, 6 lit the screen, 1 never
woke, 2 left no evidence either way.

- **The TV said so.** 2026-12-12 16:03:43 the packet went out; at 16:03:46.239 the TV
  sent `art_mode_changed` / `status: on`, then `image_selected … is_shown: "Yes"`.
- **The screen poll said so.** `binary_sensor.py` logs *screen off detected by poll*
  only on an on→off transition. The screen was reported dark before each packet and
  that line fired 5 m 04 s – 5 m 12 s after four of them (12 m 20 s after a fifth):
  the screen lit, then the Frame's own no-motion timeout turned it off. That is why
  nobody noticed.

This matches upstream (`billyfw/frame-art-shuffler` 0.7.2, `docs/POWER_COMMANDS.md`),
measured on the same model: one packet lit a sleeping TV in 1.9–10 s in 10 of 12
wakes; no packet lights a TV that is awake in standby. Their explanation for the old
two-packet result: the early tests ran in the minute after a screen-off, when every
packet is ignored until the TV has really fallen asleep.

### What the code does now

- **Silent operations (`screen_on=False`) never send Wake-on-LAN.**
  `set_art_on_tv_deleteothers`, `upload_to_tv_only` and `select_and_cleanup` raise
  `FrameArtDeepSleepError` if the TV is in deep sleep. `tv_network_wake()` is gone.
- **A silent shuffle with nothing staged is skipped** unless the screen is known to be
  on. The Shuffle button is pressed by an automation the instant the screen turns off,
  and the TV is in deep sleep ~20–25 s later, so a full fetch-and-upload at that
  moment races the sleep (and, before this change, lost by waking the TV).
  **Opt-in override:** the per-TV **Wake to Stage** switch (`wake_to_stage`, off by
  default). With it on, that shuffle wakes the TV visibly and does the full upload
  instead of skipping, so the right image is ready even if the TV is next turned on
  by hand rather than by motion. The cost is a lit screen (until the Frame's own
  ~5 min no-motion timeout) with nobody there.
- **Staging (pre-upload) only runs while the screen is on**, and the screen-on
  transition in the status poll stages the next image if nothing usable is staged. So
  a screen-off shuffle is normally a fast-path select of an image staged while the TV
  was awake. If staging fails while the screen stays on, the poll retries it with
  backoff (60 s, doubling to 15 min) until something is staged.
- **A visible wake re-checks that the file still exists.** The connectivity check can
  stall for over a minute against a TV that is falling asleep (vendored samsungtvws
  3.0.5 waited for `ms.channel.connect`/`ms.channel.ready` with no timeout; fixed by the
  4.4.0 bump on 2026-12-14). By then the manager add-on may have given up and deleted its file; waking the
  TV for that upload only lit the screen for nothing (2026-12-05 21:10:51).

`tv_on()` still sends two packets for visible wakes. That works, since the first
already lights the screen, but it is slower than it needs to be; see upstream 0.7.2
(`c20e34b`) before reworking it.

## Related: Art Operations Don't Have This Issue

Functions like `set_art_on_tv_deleteothers()`, `set_tv_brightness()`, and `is_tv_on()` use the art websocket directly (via `_FrameTVSession`) and don't hit the REST API during initialization, so they're not affected by this timing issue.

## Returning to Art Mode After an Apple TV (CEC) Power-Off

When the Apple TV turns off, CEC turns this model fully off instead of putting it in
art mode, as its own remote would. `set_artmode` is ignored in that state, and waking
the TV can make the Apple TV turn on again and take over the screen.

`wake_into_art_mode()` handles it: `KEY_POWER` wakes the TV, the art channel reports
which mode it woke in, and if that is TV mode a second `KEY_POWER` during the startup
spinner sends it to art mode. The second press has about 2-3 s before the Apple TV
reacts, so:

- Both presses share one remote connection, opened before the first. Opening one takes
  about 1.5 s, and the library normally sleeps 1 s after each key.
- A silent shuffle that starts at the same screen-off waits until the Art Mode button
  finishes (`async_wait_for_art_mode_return`). The new picture therefore appears a moment
  after art mode does.
- Log lines give the time since the first press. If the Apple TV still wins, compare the
  `click 2 sent (+N s)` line. The `art mode in standby` value is logged to find out whether
  it predicts the mode the TV wakes in; if it does, the second press could be sent sooner.

What triggers it lives in Home Assistant, not here: an automation that presses the Art
Mode button when the screen goes off soon after the Apple TV goes idle.
