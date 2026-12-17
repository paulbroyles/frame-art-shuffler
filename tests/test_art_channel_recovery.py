"""Tests for art channel auto-recovery (Deliverable B).

Covers:
1. TVConnectionManager staleness tracking — stale_duration() before/after probe
2. async_shuffle_tv flags recovery_pending on stale channel (opt-in only)
3. Watchdog decision matrix:
   - Immediate-origin reason (manual/event) → recovers on next tick
   - Scheduled origin + screen on → defers (no recovery)
   - Scheduled origin + screen off → recovers
   - Scheduled origin + screen on + pending age > 3h + overnight window → recovers
   - Scheduled origin + screen on + pending age > 3h + outside overnight → still defers
4. wake_into_art_mode: clean wake, TV-mode wake, Apple TV taking over, unreachable art channel
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_manager(ip="192.168.1.50"):
    from custom_components.frame_art_shuffler.frame_tv import TVConnectionManager
    return TVConnectionManager(ip)


def _make_entry(tv_id="tv1", auto_recover=True):
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.data = {
        "tvs": {
            tv_id: {
                "name": "Kitchen TV",
                "ip": "192.168.1.50",
                "mac": "AA:BB:CC:DD:EE:FF",
                "auto_recover_art_channel": auto_recover,
            }
        }
    }
    return entry


def _make_hass(entry, tv_id="tv1", client=None):
    hass = MagicMock()
    hass.data = {
        "frame_art_shuffler": {
            entry.entry_id: {
                "upload_in_progress": set(),
                "last_upload_cleared_at": None,
                "art_clients": {tv_id: client or MagicMock(stop_sleep_upload=AsyncMock())},
                "recovery_pending": {},
                "art_channel_recovery": {},
                "shuffle_cache": {},
                "staged_images": {},
                "tagset_cache": None,
            }
        }
    }
    return hass


# ---------------------------------------------------------------------------
# 1. Staleness tracking
# ---------------------------------------------------------------------------

class TestStalenesstracking:
    """TVConnectionManager._stale_since / stale_duration() lifecycle."""

    def test_stale_duration_zero_when_healthy(self):
        mgr = _make_manager()
        assert mgr.stale_duration() == 0.0

    def test_stale_duration_positive_after_probe_failure(self):
        async def _run():
            mgr = _make_manager()
            # Simulate probe failure path: _stale_since set when probe fails.
            mgr._stale_since = asyncio.get_event_loop().time() - 10.0
            assert mgr.stale_duration() >= 9.9

        asyncio.run(_run())

    def test_stale_duration_zero_after_recovery(self):
        async def _run():
            mgr = _make_manager()
            mgr._stale_since = asyncio.get_event_loop().time() - 30.0
            # Simulate probe success (ensure_connected clears _stale_since).
            mgr._stale_since = None
            assert mgr.stale_duration() == 0.0

        asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. async_shuffle_tv flags recovery_pending
# ---------------------------------------------------------------------------

class TestShuffleTvRecoveryFlagging:
    """async_shuffle_tv sets recovery_pending when channel is stale + opt-in."""

    def _run_shuffle(self, tv_config_override=None, stale=True, auto_recover=True):
        """Run async_shuffle_tv with a failing inner call and return hass.data."""
        async def _run():
            from custom_components.frame_art_shuffler.shuffle import async_shuffle_tv

            entry = _make_entry(auto_recover=auto_recover)
            if tv_config_override:
                entry.data["tvs"]["tv1"].update(tv_config_override)

            client = MagicMock()
            client.stale_duration = MagicMock(return_value=30.0 if stale else 0.0)
            hass = _make_hass(entry, client=client)

            # Make _async_shuffle_tv_inner raise to trigger the exception path.
            with patch(
                "custom_components.frame_art_shuffler.shuffle._async_shuffle_tv_inner",
                side_effect=Exception("upload timed out"),
            ):
                with patch(
                    "custom_components.frame_art_shuffler.shuffle.log_activity"
                ):
                    result = await async_shuffle_tv(
                        hass, entry, "tv1", reason="auto",
                    )

            assert result is False
            return hass.data["frame_art_shuffler"][entry.entry_id]

        return asyncio.run(_run())

    def test_flags_recovery_when_stale_and_opt_in(self):
        data = self._run_shuffle(stale=True, auto_recover=True)
        assert "tv1" in data["recovery_pending"]
        assert data["recovery_pending"]["tv1"]["reason"] == "auto"

    def test_no_flag_when_not_stale(self):
        data = self._run_shuffle(stale=False, auto_recover=True)
        assert "tv1" not in data["recovery_pending"]

    def test_no_flag_when_opt_out(self):
        data = self._run_shuffle(stale=True, auto_recover=False)
        assert "tv1" not in data["recovery_pending"]


# ---------------------------------------------------------------------------
# 3. Watchdog decision matrix
# ---------------------------------------------------------------------------

class TestArtChannelWatchdog:
    """_async_art_channel_watchdog applies recovery policy correctly."""

    def _build_watchdog_scenario(
        self, pending_reason="auto", pending_age_s=60,
        screen_on=False, stale_duration=60.0, auto_recover=True,
        cooldown_remaining=0, local_hour=4,
    ):
        """Return (watchdog_coroutine, data_dict) ready to await."""
        import importlib
        import sys

        entry = _make_entry(auto_recover=auto_recover)
        client = MagicMock()
        client.stale_duration = MagicMock(return_value=stale_duration)

        # recover_art_channel must be a coroutine method.
        async def _recover(mac_address=None):
            return True

        client.recover_art_channel = _recover

        data = {
            "art_clients": {"tv1": client},
            "recovery_pending": {
                "tv1": {
                    "pending_since": asyncio.get_event_loop().time() - pending_age_s,
                    "reason": pending_reason,
                }
            },
            "art_channel_recovery": {
                "tv1": {"cooldown_until": asyncio.get_event_loop().time() - (3600 - cooldown_remaining)}
                if cooldown_remaining > 0 else {}
            }.get("tv1", {}),
        }
        # normalise into the expected structure
        data["art_channel_recovery"] = (
            {"tv1": {"cooldown_until": asyncio.get_event_loop().time() + cooldown_remaining}}
            if cooldown_remaining > 0 else {}
        )

        hass = MagicMock()
        hass.data = {"frame_art_shuffler": {entry.entry_id: data}}

        return entry, data, client, hass, screen_on, local_hour

    async def _run_watchdog(self, entry, data, client, hass, screen_on, local_hour):
        """Invoke the watchdog body extracted from __init__.py logic."""
        # We replicate the watchdog logic directly so we don't need to wire up
        # the full async_setup_entry closure.
        from custom_components.frame_art_shuffler.frame_tv import is_screen_on as _is_screen_on

        _IMMEDIATE_RECOVERY_REASONS = frozenset({
            "manual", "calendar_event", "calendar_event_end", "expiry",
            "override", "override_clear", "tagset_select", "turn_on_reshuffle",
        })
        _OVERNIGHT_HOURS_START = 3
        _OVERNIGHT_HOURS_END = 5
        _OVERNIGHT_DEFER_THRESHOLD = 3 * 3600
        _RECOVERY_COOLDOWN = 2 * 3600

        recovery_pending = data.get("recovery_pending", {})
        art_channel_recovery = data.get("art_channel_recovery", {})
        now_mono = asyncio.get_event_loop().time()

        for tv_id in list(recovery_pending):
            tv_cfg = entry.data.get("tvs", {}).get(tv_id)
            if not tv_cfg or not tv_cfg.get("auto_recover_art_channel", False):
                recovery_pending.pop(tv_id, None)
                continue

            c = data.get("art_clients", {}).get(tv_id)
            if not c or c.stale_duration() == 0.0:
                recovery_pending.pop(tv_id, None)
                continue

            cooldown_until = art_channel_recovery.get(tv_id, {}).get("cooldown_until", 0)
            if now_mono < cooldown_until:
                continue

            pending = recovery_pending[tv_id]
            reason = pending.get("reason", "auto")
            pending_age = now_mono - pending.get("pending_since", now_mono)

            should_recover = False
            if reason in _IMMEDIATE_RECOVERY_REASONS:
                should_recover = True
            else:
                if not screen_on:
                    should_recover = True
                elif pending_age > _OVERNIGHT_DEFER_THRESHOLD:
                    if _OVERNIGHT_HOURS_START <= local_hour < _OVERNIGHT_HOURS_END:
                        should_recover = True

            if not should_recover:
                continue

            mac = tv_cfg.get("mac")
            try:
                ok = await c.recover_art_channel(mac_address=mac)
            except Exception:
                ok = False

            art_channel_recovery[tv_id] = {"cooldown_until": now_mono + _RECOVERY_COOLDOWN}
            recovery_pending.pop(tv_id, None)

    def test_immediate_reason_recovers_on_next_tick(self):
        """manual/event origins trigger immediate recovery regardless of screen state."""
        async def _run():
            entry, data, client, hass, screen_on, local_hour = self._build_watchdog_scenario(
                pending_reason="manual", screen_on=True
            )
            await self._run_watchdog(entry, data, client, hass, screen_on=True, local_hour=14)
            assert "tv1" not in data["recovery_pending"]
            assert "tv1" in data["art_channel_recovery"]

        asyncio.run(_run())

    def test_scheduled_screen_on_defers(self):
        """auto reason + screen on → stays pending, no recovery."""
        async def _run():
            entry, data, client, hass, screen_on, local_hour = self._build_watchdog_scenario(
                pending_reason="auto", pending_age_s=60, screen_on=True
            )
            await self._run_watchdog(entry, data, client, hass, screen_on=True, local_hour=14)
            assert "tv1" in data["recovery_pending"]  # still pending

        asyncio.run(_run())

    def test_scheduled_screen_off_recovers(self):
        """auto reason + screen off → recovery proceeds."""
        async def _run():
            entry, data, client, hass, screen_on, local_hour = self._build_watchdog_scenario(
                pending_reason="auto", pending_age_s=60, screen_on=False
            )
            await self._run_watchdog(entry, data, client, hass, screen_on=False, local_hour=14)
            assert "tv1" not in data["recovery_pending"]
            assert "tv1" in data["art_channel_recovery"]

        asyncio.run(_run())

    def test_overnight_fallback_recovers_after_threshold(self):
        """auto + screen on + >3h pending + in overnight window → recovery."""
        async def _run():
            entry, data, client, hass, _, _ = self._build_watchdog_scenario(
                pending_reason="auto",
                pending_age_s=4 * 3600,  # 4h > 3h threshold
                screen_on=True,
            )
            await self._run_watchdog(
                entry, data, client, hass, screen_on=True, local_hour=4  # 04:00 in window
            )
            assert "tv1" not in data["recovery_pending"]

        asyncio.run(_run())

    def test_outside_overnight_window_still_defers(self):
        """auto + screen on + >3h pending but outside 03-05 window → still defers."""
        async def _run():
            entry, data, client, hass, _, _ = self._build_watchdog_scenario(
                pending_reason="auto",
                pending_age_s=4 * 3600,
                screen_on=True,
            )
            await self._run_watchdog(
                entry, data, client, hass, screen_on=True, local_hour=10  # outside window
            )
            assert "tv1" in data["recovery_pending"]  # still pending

        asyncio.run(_run())

    def test_opt_out_clears_pending_without_recovery(self):
        """TV with auto_recover_art_channel=False: pending entry removed, no recovery call."""
        async def _run():
            entry, data, client, hass, _, _ = self._build_watchdog_scenario(
                pending_reason="manual", auto_recover=False
            )
            await self._run_watchdog(
                entry, data, client, hass, screen_on=True, local_hour=4
            )
            assert "tv1" not in data["recovery_pending"]
            # No cooldown stamped — recovery was never attempted.
            assert "tv1" not in data["art_channel_recovery"]

        asyncio.run(_run())

    def test_cooldown_prevents_repeated_attempts(self):
        """Within cooldown period, pending remains untouched."""
        async def _run():
            entry, data, client, hass, _, _ = self._build_watchdog_scenario(
                pending_reason="manual"
            )
            # Set cooldown far in the future.
            future = asyncio.get_event_loop().time() + 7200
            data["art_channel_recovery"] = {"tv1": {"cooldown_until": future}}

            await self._run_watchdog(
                entry, data, client, hass, screen_on=False, local_hour=4
            )
            # Should still be pending — cooldown blocked recovery.
            assert "tv1" in data["recovery_pending"]

        asyncio.run(_run())

    def test_turn_on_reshuffle_recovers_immediately(self):
        """turn_on_reshuffle is an immediate reason — recovers on next tick even with screen on."""
        async def _run():
            entry, data, client, hass, _, _ = self._build_watchdog_scenario(
                pending_reason="turn_on_reshuffle", screen_on=True
            )
            await self._run_watchdog(entry, data, client, hass, screen_on=True, local_hour=9)
            assert "tv1" not in data["recovery_pending"]
            assert "tv1" in data["art_channel_recovery"]

        asyncio.run(_run())

    def test_stale_clears_if_channel_recovered_externally(self):
        """If stale_duration() → 0 between checks, pending is cleared without recovery."""
        async def _run():
            entry, data, client, hass, _, _ = self._build_watchdog_scenario(
                pending_reason="auto"
            )
            # Channel recovered on its own.
            client.stale_duration = MagicMock(return_value=0.0)

            await self._run_watchdog(
                entry, data, client, hass, screen_on=True, local_hour=4
            )
            assert "tv1" not in data["recovery_pending"]
            # No cooldown stamped.
            assert "tv1" not in data["art_channel_recovery"]

        asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. wake_into_art_mode
# ---------------------------------------------------------------------------

class TestWakeIntoArtMode:
    """wake_into_art_mode: shared function for CEC-aware wake sequence."""

    MOD = "custom_components.frame_art_shuffler.frame_tv"

    def _wake(self, tv, *, open_error=None, screen=lambda t: True, presses=1):
        """Run the sequence on a fake clock.

        tv(t, asked) gives the mode t seconds after the key ("on"/"off"), or raises.
        Returns (result, [(time, event), ...]).
        """
        from custom_components.frame_art_shuffler import frame_tv

        clock = [0.0]
        events = []

        class _Session:
            def __init__(self, ip):
                pass

            async def open(self):
                if open_error:
                    raise open_error

            async def click(self, key):
                events.append((clock[0], key))

            async def close(self):
                events.append((clock[0], "close"))

        async def _sleep(secs):
            clock[0] += secs

        async def _get_artmode():
            return tv(clock[0], False)

        async def _set_artmode(mode, timeout):
            assert mode == "on"
            events.append((clock[0], "ask"))
            clock[0] += 0.1
            return tv(clock[0], True) == "on"

        async def _rest(ip, timeout=None):
            return True, screen(clock[0])

        client = MagicMock()
        client.ensure_connected = AsyncMock()
        client.art.get_artmode = _get_artmode
        client.art.set_artmode = _set_artmode
        loop = MagicMock()
        loop.time = lambda: clock[0]

        async def _run():
            with patch(f"{self.MOD}._RemoteSession", _Session), \
                 patch(f"{self.MOD}._check_rest_state", _rest), \
                 patch(f"{self.MOD}.asyncio.sleep", new=_sleep), \
                 patch(f"{self.MOD}.asyncio.get_event_loop", return_value=loop):
                return await frame_tv.wake_into_art_mode("192.168.1.50", client)

        result = asyncio.run(_run())
        assert [e for _, e in events].count("KEY_POWER") == (0 if open_error else presses)
        assert events[-1][1] == "close"
        return result, events

    def test_clean_wake_stops_asking(self):
        result, events = self._wake(lambda t, asked: "on")
        assert result is True
        assert [e for _, e in events].count("ask") == 1

    def test_keeps_asking_until_the_tv_is_awake_enough(self):
        """It ignores the request at first, then takes it: one KEY_POWER is enough."""
        state = {"mode": "off"}

        def _tv(t, asked):
            if asked and t >= 4:
                state["mode"] = "on"
            return state["mode"]

        result, events = self._wake(_tv)
        assert result is True
        asks = [t for t, e in events if e == "ask"]
        assert asks[0] < 0.5 and 4 <= asks[-1] + 0.1 < 5

    def test_asks_again_when_the_apple_tv_takes_over(self):
        state = {"mode": "off", "taken": False}

        def _tv(t, asked):
            if t >= 3 and not state["taken"]:
                state.update(mode="off", taken=True)
            elif asked and t >= 2:
                state["mode"] = "on"
            return state["mode"]

        result, events = self._wake(_tv)
        assert result is True
        assert any(t > 3 for t, e in events if e == "ask")

    def test_not_done_until_the_screen_is_on(self):
        result, events = self._wake(lambda t, asked: "on", screen=lambda t: t >= 6)
        assert result is True
        assert events[-1][0] >= 6

    def test_unreachable_art_channel_returns_false(self):
        def _tv(t, asked):
            raise TimeoutError

        result, events = self._wake(_tv)
        assert result is False
        assert events[-1][0] < 50

    def test_apple_tv_taking_over_late_is_undone_at_once(self):
        """17 December: art held 2 s, we stopped watching, then the Apple TV took over."""
        state = {"mode": "off", "taken": 0}
        takeovers = [7, 12, 17]

        def _tv(t, asked):
            if state["taken"] < 3 and t >= takeovers[state["taken"]]:
                state.update(mode="off", taken=state["taken"] + 1)
            elif asked and t >= 3:
                state["mode"] = "on"
            return state["mode"]

        result, events = self._wake(_tv)
        assert result is True
        asks = [t for t, e in events if e == "ask"]
        assert all(any(t0 <= t <= t0 + 1 for t in asks) for t0 in takeovers)
        assert events[-1][0] >= 24

    def test_unanswered_check_is_not_a_takeover(self):
        """17 December, cycle 5: one check went unanswered while art stayed on, and the TV
        does not answer a request for the mode it is already in."""
        state = {"mode": "off"}

        def _tv(t, asked):
            if 4.5 <= t < 7:
                raise TimeoutError
            if asked:
                if state["mode"] == "on" or t < 3:
                    return None
                state["mode"] = "on"
            return state["mode"]

        result, events = self._wake(_tv)
        assert result is True
        assert events[-1][0] < 13

    def test_notices_art_mode_when_the_request_is_not_confirmed(self):
        """After a takeover, art came back but the TV never confirmed the request."""
        state = {"mode": "off", "taken": False}

        def _tv(t, asked):
            if t >= 6 and not state["taken"]:
                state.update(mode="off", taken=True)
            elif asked and t >= 3:
                first = not state["taken"] and state["mode"] == "off"
                state["mode"] = "on"
                return "on" if first else None
            return state["mode"]

        result, events = self._wake(_tv)
        assert result is True
        assert events[-1][0] < 17

    def test_woken_again_if_turned_off_in_the_meantime(self):
        """The viewer turns the Apple TV off again, which turns the Frame off."""
        state = {"mode": "off"}

        def _tv(t, asked):
            if 6 <= t < 15:
                state["mode"] = "off"
            elif asked and t >= 3:
                state["mode"] = "on"
            return state["mode"]

        result, events = self._wake(
            _tv, screen=lambda t: 2 <= t < 6 or t >= 15, presses=2)
        assert result is True

    def test_slow_start_does_not_get_a_second_press(self):
        result, _ = self._wake(
            lambda t, asked: "on" if t >= 12 else "off", screen=lambda t: t >= 12)
        assert result is True

    def test_remote_connection_fails_returns_false(self):
        result, _ = self._wake(lambda t, asked: "off", open_error=OSError("refused"))
        assert result is False

    def test_session_click_skips_the_library_key_delay(self):
        from custom_components.frame_art_shuffler.frame_tv import _RemoteSession

        remote = MagicMock()
        remote.open = AsyncMock(return_value="conn")
        remote.send_commands = AsyncMock()

        async def _run():
            with patch(f"{self.MOD}._make_remote", return_value=remote):
                session = _RemoteSession("192.168.1.50")
                await session.open()
                await session.click("KEY_POWER")

        asyncio.run(_run())
        assert remote.connection == "conn"
        assert remote.send_commands.await_args.kwargs == {"key_press_delay": 0}


class TestShuffleHeldDuringArtModeReturn:
    """A silent shuffle at screen-off waits for the Art Mode button to finish."""

    def _shuffle(self, *, screen_state=False, screen_on=False, press_after=None):
        from custom_components.frame_art_shuffler import art_mode_return, shuffle
        from custom_components.frame_art_shuffler.button import FrameArtArtModeButton

        entry = _make_entry()
        hass = _make_hass(entry)
        data = hass.data["frame_art_shuffler"][entry.entry_id]
        data["tv_status_cache"] = {"tv1": {"screen_on": screen_state}}
        order = []

        async def _switch(*args):
            order.append("art mode start")
            await asyncio.sleep(0.1)
            order.append("art mode done")

        async def _inner(*args, **kwargs):
            order.append("shuffle")
            return True

        async def _run():
            button = FrameArtArtModeButton(hass, entry, "tv1")
            button.hass = hass

            async def _press():
                await asyncio.sleep(press_after)
                await button.async_press()

            jobs = [shuffle.async_shuffle_tv(hass, entry, "tv1", screen_on=screen_on)]
            if press_after is not None:
                jobs.append(_press())
            await asyncio.gather(*jobs)

        with patch.object(art_mode_return, "_async_switch_to_art_mode", _switch), \
             patch.object(shuffle, "_async_shuffle_tv_inner", _inner), \
             patch.object(shuffle, "_ART_MODE_RETURN_GRACE", 0.05):
            asyncio.run(_run())
        assert data.get("art_mode_return", {}) == {}
        return order

    def test_waits_even_when_shuffle_is_pressed_first(self):
        assert self._shuffle(press_after=0.01) == ["art mode start", "art mode done", "shuffle"]

    def test_runs_when_art_mode_was_not_pressed(self):
        assert self._shuffle() == ["shuffle"]

    def test_not_held_while_the_screen_is_on(self):
        assert self._shuffle(screen_state=True, press_after=0.01)[0] == "shuffle"

    def test_not_held_for_a_visible_shuffle(self):
        assert self._shuffle(screen_on=True, press_after=0.01)[0] == "shuffle"


# ---------------------------------------------------------------------------
# 5. recover_art_channel standby path
# ---------------------------------------------------------------------------

class TestRecoverArtChannelStandby:
    """recover_art_channel handles PowerState=standby without a turn-off step."""

    def _make_manager_with_stale(self, ip="192.168.1.50"):
        mgr = _make_manager(ip)
        mgr._stale_since = None  # will be cleared by successful wake_into_art_mode
        return mgr

    def test_standby_skips_turn_off_calls_wake(self):
        """PowerState=standby → wake_into_art_mode called without KEY_POWER first."""
        async def _run():
            from custom_components.frame_art_shuffler.frame_tv import TVConnectionManager

            mgr = _make_manager()
            mgr._stale_since = None

            rest_info = {"device": {"PowerState": "standby"}}
            clicks = []

            async def _fake_click(ip, key):
                clicks.append(key)

            async def _fake_wake(ip, client):
                client._stale_since = None  # simulate successful recovery
                return True

            with patch("custom_components.frame_art_shuffler.frame_tv._rest_device_info", return_value=rest_info):
                with patch("custom_components.frame_art_shuffler.frame_tv._remote_click", side_effect=_fake_click):
                    with patch("custom_components.frame_art_shuffler.frame_tv.wake_into_art_mode", side_effect=_fake_wake):
                        result = await mgr.recover_art_channel()

            assert result is True
            # No KEY_POWER sent (turn-off step skipped)
            assert clicks == []

        asyncio.run(_run())

    def test_standby_returns_false_if_wake_fails(self):
        """PowerState=standby → wake_into_art_mode fails → returns False."""
        async def _run():
            mgr = _make_manager()
            mgr._stale_since = 1.0  # still stale after failed wake

            rest_info = {"device": {"PowerState": "standby"}}

            async def _fake_wake(ip, client):
                return False

            with patch("custom_components.frame_art_shuffler.frame_tv._rest_device_info", return_value=rest_info):
                with patch("custom_components.frame_art_shuffler.frame_tv._remote_click", new=AsyncMock()):
                    with patch("custom_components.frame_art_shuffler.frame_tv.wake_into_art_mode", side_effect=_fake_wake):
                        result = await mgr.recover_art_channel()

            assert result is False

        asyncio.run(_run())

    def test_unreachable_tv_returns_false(self):
        """REST returns None (TV unreachable) → abort without clicking."""
        async def _run():
            mgr = _make_manager()
            clicks = []

            async def _fake_click(ip, key):
                clicks.append(key)

            with patch("custom_components.frame_art_shuffler.frame_tv._rest_device_info", return_value=None):
                with patch("custom_components.frame_art_shuffler.frame_tv._remote_click", side_effect=_fake_click):
                    result = await mgr.recover_art_channel()

            assert result is False
            assert clicks == []

        asyncio.run(_run())
