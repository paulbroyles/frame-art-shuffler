"""Tests for returning a TV to art mode: one attempt at a time, and only once it is off."""

import asyncio
from unittest.mock import MagicMock, patch

from custom_components.frame_art_shuffler import art_mode_return
from custom_components.frame_art_shuffler.art_mode_return import async_return_to_art_mode


def _setup():
    entry = MagicMock(entry_id="entry1")
    entry.data = {"tvs": {"tv1": {"name": "Kitchen", "ip": "192.168.1.50"}}}
    hass = MagicMock()
    hass.data = {"frame_art_shuffler": {"entry1": {}}}
    return hass, entry


def _run(screen, jobs, *, error=None):
    """Run jobs(hass, entry).  screen: REST screen states in order, the last repeating."""
    hass, entry = _setup()
    states = list(screen)
    log = []

    async def _rest(ip, timeout):
        state = states.pop(0) if len(states) > 1 else states[0]
        log.append("on" if state else "off")
        return True, state

    async def _switch(*args):
        log.append("switch")
        await asyncio.sleep(0.02)
        if error:
            raise error

    async def _main():
        return await asyncio.gather(*jobs(hass, entry), return_exceptions=True)

    with patch.object(art_mode_return, "check_rest_state", _rest), \
         patch.object(art_mode_return, "_async_switch_to_art_mode", _switch), \
         patch.object(art_mode_return, "_SCREEN_OFF_POLL", 0.001), \
         patch.object(art_mode_return, "_SCREEN_OFF_MAX_WAIT", 0.05):
        asyncio.run(_main())
    assert hass.data["frame_art_shuffler"]["entry1"]["art_mode_return"] == {}
    return log


def test_waits_for_the_screen_to_go_off():
    log = _run([True, True, False],
               lambda h, e: [async_return_to_art_mode(h, e, "tv1", going_to_standby=True)])
    assert log == ["on", "on", "off", "switch"]


def test_left_alone_if_the_screen_stays_on():
    log = _run([True],
               lambda h, e: [async_return_to_art_mode(h, e, "tv1", going_to_standby=True)])
    assert "switch" not in log


def test_announcement_and_button_make_one_attempt():
    log = _run([True, False], lambda h, e: [
        async_return_to_art_mode(h, e, "tv1", going_to_standby=True),
        async_return_to_art_mode(h, e, "tv1"),
    ])
    assert log.count("switch") == 1


def test_a_failed_attempt_does_not_block_the_next():
    async def _twice(hass, entry):
        for _ in range(2):
            try:
                await async_return_to_art_mode(hass, entry, "tv1")
            except RuntimeError:
                pass

    log = _run([False], lambda h, e: [_twice(h, e)], error=RuntimeError("boom"))
    assert log == ["switch", "switch"]
