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
- **Staging (pre-upload) runs while the screen is on**, and the screen-on
  transition in the status poll stages the next image if nothing usable is staged. So
  a screen-off shuffle is normally a fast-path select of an image staged while the TV
  was awake.
- **And once more as the screen goes off** (`sleep_upload.py`, 2026-12-17). The TV stays
  reachable for 20–25 s after its screen goes off. A screen-off shuffle that uses the staged
  image starts the next upload at once; one that finds nothing staged tries an upload and
  shows that. One attempt, never a wake packet; on failure the connection is dropped and
  staging waits for the next screen-on. Measured on the old code (12–14 Dec): of uploads that
  began within 4 s of the poll seeing the screen off, 8 of 11 succeeded; begun after 8 s,
  4 of 46. So two things make it start early: the TV's standby announcement starts a fast
  screen check (every 0.5 s, `async_poll_until_off`), and the image after the staged one is
  chosen in advance (`_async_choose_next`), so the add-on has it downloaded. Every attempt is
  logged in `/config/frame_art/logs/sleep_uploads.log`.
- If staging fails while the screen stays on, the poll retries it with
  backoff (60 s, doubling to 15 min) until something is staged.
- **Pictures that no longer fit are replaced before they are seen** (`recheck.py`).
  A TV holds up to three pictures chosen ahead: the one on it while the screen is off
  (seen at the next wake), the staged one, and the choice after that. After a tagset
  switch or edit, a mood change (sensor or service) or a blacklisting, the add-on is asked
  which still fit (`POST /api/shuffle/eligible`; the add-on calls the `recheck_pictures`
  service after its own edits). Only rules that rule a picture out count; weights and
  boosts keep it. One that no longer fits is replaced: the picture on the TV by a shuffle,
  which wakes it (no silent wake exists); the staged one at once if the screen is on,
  otherwise at the next screen-on, before it would be shown; the next choice by choosing
  again. A picture being looked at is never replaced. A staged picture chosen under other
  rules is also checked before a shuffle uses it. If the TV can't be reached, the shuffle
  runs as soon as the poll sees its screen come on. The add-on's own waiting picture is
  fetched again after a web-source settings change.
- What is staged is also saved to disk (`staged_images.py`), because the image stays on
  the TV through a Home Assistant restart. Before that, a screen-off soon after a restart
  was skipped (twice on 2026-12-17).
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
art mode, as its own remote would. Waking the TV then turns the Apple TV on again, and it
takes over the screen.

**Detecting it.** The TV also turns its own screen off when the room is empty, and must be
left off then. The rule (`screen_off_log.py`): return to art mode only if the TV was
showing something other than art when it announced standby (`go_to_standby`), and we did
not send the power key. The announcement comes up to about 9 s before the 10 s screen poll
notices. Every screen-off is logged in `/config/frame_art/logs/screen_off.log`. If the last
known mode is out of date (stale art channel), a return can be missed; an automation that
presses the Art Mode button is a useful backup. Only one attempt per TV runs at a time
(`art_mode_return.py`).

**Getting back.** `wake_into_art_mode()` sends one `KEY_POWER`, then
`set_artmode` about five times a second until the TV takes it. The TV ignores the request in
standby and while it starts. Waking the TV also wakes the Apple TV, which sometimes takes
the screen back, up to 17 s after the key press and more than once. So it keeps watching,
and asks again at once, until art mode has lasted 7 s (the longest it lasted before a takeover was 5.4 s). If the TV is turned off again in
the meantime it is woken once more. Switching to the Apple TV on purpose within those 7 s
is therefore undone.

The TV doesn't always answer. An unanswered check is not counted as a takeover, though art
mode is requested again in case it is. The TV may also not confirm a request for the mode it
is already in, so once art mode has been on, the mode is read about once a second as well.
Without that, one unanswered check on 2026-12-17 led to 38 s of requests with art probably
on screen, and held up the shuffle.

**What did not work: a second `KEY_POWER`.** By hand, pressing power again the instant the
startup animation appears sends the TV to art mode before it wakes the Apple TV. Sent from
here 1.7-1.9 s after the first press it did nothing, three times out of three (December
2026), and waiting for it delayed the `set_artmode` that did work by 10 s.

**The flash.** In some returns (4 of 12 on 2026-12-17) the Apple TV takes the screen 5.7–7.6 s
after our press, for 2–3 s. Art comes up equally fast in both kinds, so asking sooner doesn't
help, and Home Assistant hears that the Apple TV is awake too late to react. The trigger is
unknown. Each return is recorded in `/config/frame_art/logs/art_returns.log` for comparison;
the fields are described in `return_log.py`.

**Putting the Apple TV back to sleep.** Waking the TV wakes the Apple TV every time, and when
art mode wins it stays awake behind the art, so the next press of power on its remote puts
it to sleep instead of showing it. After a return that followed a standby announcement the
integration fires `frame_art_shuffler_returned_to_art` (`tv_id`, `name`, `seconds` since the
announcement). An automation can then call `media_player.turn_off` on the Apple TV, if it
went from off to awake within that time and is not playing. Not `remote.turn_off`: that only
disconnects Home Assistant. An Apple TV going to sleep behind art left the TV on art in 4 of
4 cases (2026-12-17).

**New art on coming back.** After 2 minutes in TV mode the staged image is selected
without being shown, once per viewing (`background_shuffle.py`), and the silent shuffle at
the next screen-off is skipped because that picture has not been seen. It is also skipped
after less than 2 minutes of TV, so that the art someone just left is still there. The
Frame did this without leaving TV mode when tested (2026-12-17). If it jumps to art mode it is sent back
and the feature turns itself off for that TV, recorded in
`.storage/frame_art_shuffler_background_shuffle`.

Otherwise a silent shuffle that starts at the same screen-off waits until the return is finished
(`async_wait_for_art_mode_return`). `wake_into_art_mode` log lines give the time since the
key press: `reports art mode (+N s, request M)` is when the TV accepted it.
