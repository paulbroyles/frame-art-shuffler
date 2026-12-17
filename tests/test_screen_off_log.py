"""Tests for the screen-off rule and its log."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.frame_art_shuffler import frame_tv
from custom_components.frame_art_shuffler.screen_off_log import ScreenOffRecorder

IP = "192.168.1.50"


def _setup(tmp_path, mode_after="off"):
    hass = MagicMock()
    hass.config.path = lambda p: str(tmp_path / p)

    async def _job(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = _job
    client = MagicMock(ip=IP)
    client.ensure_connected = AsyncMock()
    client.art.get_artmode = AsyncMock(return_value=mode_after)
    frame_tv._last_power_command.clear()
    return ScreenOffRecorder(hass), client


def _lines(tmp_path):
    path = tmp_path / "frame_art/logs/screen_off.log"
    return [json.loads(line) for line in path.read_text().splitlines()]


def _event(**data):
    return {"data": json.dumps(data)}


def _standby(recorder, client):
    """Announce standby; returns whether a return to art mode was asked for."""
    returns = []
    asyncio.run(
        recorder.async_standby_event("tv1", "Kitchen", client, lambda: returns.append(1))
    )
    return bool(returns)


def test_empty_room_while_showing_art_is_left_alone(tmp_path):
    recorder, client = _setup(tmp_path, mode_after="on")
    recorder.note_mode("tv1", True)
    assert _standby(recorder, client) is False
    (line,) = _lines(tmp_path)
    assert (line["showing"], line["would_return"], line["mode_after"]) == ("art", False, "on")


def test_off_while_showing_tv_would_return(tmp_path):
    recorder, client = _setup(tmp_path)
    recorder.note_event("tv1", _event(event="art_mode_changed", status="off"))
    assert _standby(recorder, client) is True
    (line,) = _lines(tmp_path)
    assert (line["showing"], line["would_return"]) == ("tv", True)


def test_second_empty_room_off_after_returning_to_art_is_left_alone(tmp_path):
    """The loop to avoid: waking the TV again each time it sleeps in an empty room."""
    recorder, client = _setup(tmp_path)
    recorder.note_mode("tv1", False)
    _standby(recorder, client)
    client.art.get_artmode.return_value = "on"
    recorder.note_event("tv1", _event(event="wakeup"))
    asyncio.run(recorder.async_poll_mode("tv1", client))
    _standby(recorder, client)
    assert [line["would_return"] for line in _lines(tmp_path)] == [True, False]


def test_turned_off_by_us_would_not_return(tmp_path):
    recorder, client = _setup(tmp_path)
    recorder.note_mode("tv1", False)
    frame_tv._note_power_command(IP)
    assert _standby(recorder, client) is False
    (line,) = _lines(tmp_path)
    assert line["by_us"] is True and line["would_return"] is False


def test_waking_the_tv_does_not_count_as_turning_it_off(tmp_path):
    """The Apple TV can be turned off again seconds after we brought art back."""
    recorder, client = _setup(tmp_path)
    recorder.note_mode("tv1", False)
    with patch.object(frame_tv, "_make_remote", return_value=MagicMock(send_commands=AsyncMock())):
        asyncio.run(frame_tv._RemoteSession(IP).click("KEY_POWER"))
    assert _standby(recorder, client) is True


def test_mode_reported_in_standby_does_not_replace_what_was_showing(tmp_path):
    recorder, client = _setup(tmp_path)
    recorder.note_mode("tv1", False)
    _standby(recorder, client)
    recorder.note_mode("tv1", True)
    asyncio.run(recorder.async_screen_off_polled("tv1", "Kitchen", IP))
    assert [(l["signal"], l["showing"]) for l in _lines(tmp_path)] == [
        ("standby_event", "tv"), ("poll", "tv"),
    ]


def test_late_screen_on_reading_does_not_replace_what_was_showing(tmp_path):
    """The screen check can lag the announcement and still say the screen is on."""
    recorder, client = _setup(tmp_path, mode_after="on")
    recorder.note_mode("tv1", False)
    _standby(recorder, client)
    asyncio.run(recorder.async_poll_mode("tv1", client))
    asyncio.run(recorder.async_screen_off_polled("tv1", "Kitchen", IP))
    assert [line["showing"] for line in _lines(tmp_path)] == ["tv", "tv"]


def test_unknown_mode_never_returns(tmp_path):
    recorder, client = _setup(tmp_path)
    client.art.get_artmode.side_effect = TimeoutError()
    assert _standby(recorder, client) is False
    (line,) = _lines(tmp_path)
    assert line["showing"] is None and line["would_return"] is False
    assert line["mode_after"] == "unknown (TimeoutError)"


def test_malformed_event_is_ignored(tmp_path):
    recorder, _ = _setup(tmp_path)
    for bad in (None, {}, {"data": "nope"}):
        recorder.note_event("tv1", bad)
    assert recorder._showing == {}


def test_power_keys_are_noted():
    frame_tv._last_power_command.clear()
    remote = MagicMock(send_commands=AsyncMock(), close=AsyncMock())
    with patch.object(frame_tv, "_make_remote", return_value=remote):
        asyncio.run(frame_tv._remote_click(IP, "KEY_HOME"))
        assert frame_tv.seconds_since_power_command(IP) is None
        asyncio.run(frame_tv._remote_click(IP, "KEY_POWER"))
    assert frame_tv.seconds_since_power_command(IP) < 5


def test_recorder_sends_no_commands(tmp_path):
    recorder, client = _setup(tmp_path)
    recorder.note_mode("tv1", False)
    asyncio.run(recorder.async_poll_mode("tv1", client))
    _standby(recorder, client)
    asyncio.run(recorder.async_screen_off_polled("tv1", "Kitchen", IP))
    assert {c[0] for c in client.art.method_calls} == {"get_artmode"}
