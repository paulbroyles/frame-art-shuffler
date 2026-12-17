## Stale Art Channel Connection

### Symptom

All art-channel buttons (Shuffle, Shuffle Silently, Art Mode) stop working after the
integration has been running for some hours. A manual integration reload via the HA UI
fixes the problem immediately. The TV is on, art is displaying, ping and the REST API
respond normally — only the WebSocket art channel is unresponsive.

### Root cause

The Samsung Frame TV exposes its art channel over a persistent WebSocket connection to
the endpoint `wss://{ip}:8002/api/v2/channels/com.samsung.art-app`.

The WebSocket transport layer (ping/pong, connection state) is managed by the TV's
general WebSocket server. The art application that actually processes `art_app_request`
commands runs on top of that transport. These are independent components.

When the TV's art application resets or enters a sleep state (firmware-managed, not
user-visible), it can stop processing art commands while the underlying WebSocket
connection remains alive. The TV's WebSocket server continues responding to
protocol-level pings, so the client-side `connection.state` never becomes CLOSED and
`is_alive()` keeps returning True.

The websockets library 16.0 default is `ping_interval=20, ping_timeout=20` — the
integration sends a WebSocket ping every 20 seconds and would close the connection if
no pong was received within 20 seconds. But since the TV's WebSocket SERVER responds
to pings (not the art app), the pings succeed and the connection appears healthy
indefinitely, even after the art app has reset.

The consequence: `TVConnectionManager.ensure_connected()` sees `is_alive() = True` and
returns without reconnecting. Subsequent art requests are sent on the stale connection
but no responses arrive. `wait_for_response` times out, `get_artmode()` raises
`AssertionError`, and the button press fails.

This scenario most commonly occurs overnight or after extended periods of inactivity,
when firmware-managed power transitions silently reset the art application.

### Evidence from related projects

Several community projects have documented related behaviours on Samsung Frame TVs,
confirming that art channel WebSocket connections can become non-functional without
the transport layer indicating a problem:

- Art mode commands hang while the connection appears open:
  https://github.com/xchwarze/samsung-tv-ws-api/issues/108

- Art upload fails despite an established `com.samsung.art-app` connection:
  https://github.com/xchwarze/samsung-tv-ws-api/issues/130

- Art channel socket enters a rapid open/close loop on Tizen 6.5:
  https://github.com/tavicu/homebridge-samsung-tizen/issues/519

- Frame 2021: art channel WebSocket closes after a few seconds and stops recognizing
  events, making persistent connections unreliable:
  https://github.com/Toxblh/node-red-contrib-samsung-tv-control/issues/47

- `WebSocketConnectionClosedException: Connection is already closed` thrown on an
  art channel that reports as connected:
  https://github.com/ollo69/ha-samsungtv-smart/issues/36

Research in the `ollo69/ha-samsungtv-smart` codebase also shows that some
implementations set a ping interval of 3600 seconds (1 hour) because the TV itself
sends pings at that interval. This confirms that the TV-side WebSocket server is the
ping/pong counterpart, not the art application, and that transport-layer keep-alive
gives no signal about art-application health.

### Fix

`TVConnectionManager.ensure_connected()` was modified to probe the art channel with a
lightweight `get_artmode()` request whenever the connection appears alive. If the probe
times out or fails for any reason, the connection is closed and a fresh one is opened
before returning.

This adds at most ~100 ms overhead per `ensure_connected()` call when the connection
is healthy (normal round-trip to TV). When the connection is stale it adds ~2 s
(probe timeout) before triggering the reconnect, which typically succeeds in under 1 s.

All callers of `ensure_connected()` benefit automatically without any changes.

See `TVConnectionManager.ensure_connected()` in `frame_tv.py`.

### Jams that were our own doing (2026-12-17)

Symptom: the Frame wakes normally, but every art request times out until it next sleeps,
and the screen-off shuffle is then skipped with "screen is off and no image is staged".

A short silence from the TV can start it, but our client kept it going. Several tasks share
one art connection. When one closed it while another was reconnecting, the first went on to
wait for the *new* connection's receive loop, which never ends, and then dropped that
connection. The screen poll hung on this each time, before the step that stages the next
image. Against a fake TV that stopped answering for 160 s and then recovered, the old client
stayed stuck for the rest of the test.

The log signature is "Art mode check failed" then "Art channel probe failed" every 10 s
with no "Orientation check failed" lines, then a burst of those in the same second once the
TV sleeps.

Fixed in `close()` (vendored), `_FrameArtClient` and `ensure_connected()`; see
`docs/VENDORING.md`. The screen poll also runs only one orientation check at a time.

A second one, found the same day with the same fake TV: a TV that falls asleep and is woken
within a minute. A request sent on the old connection times out after a new connection has
opened. That starts the library's pause on art requests (30 s, doubling to 4 min), and the
new connection never clears it, because `ensure_connected()` skips its check for 60 s after
the last success. Every request then fails at once with "art service is not answering,
retry in Ns" while the TV is answering fine. The library closes its connection when it
starts a pause, so a pause while connected must come from an earlier connection:
`ensure_connected()` now clears it and checks the connection.
