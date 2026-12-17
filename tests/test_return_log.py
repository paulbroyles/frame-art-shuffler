"""Tests for the record kept of each return to art mode."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.frame_art_shuffler import art_mode_return, return_log
from custom_components.frame_art_shuffler.return_log import ReturnLog, result_of


def _log(tmp_path):
    hass = MagicMock()
    hass.config.path = lambda p: str(tmp_path / p)

    async def _job(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = _job
    return hass, ReturnLog(hass)


def _lines(tmp_path):
    path = tmp_path / "frame_art/logs/art_returns.log"
    return [json.loads(line) for line in path.read_text().splitlines()]


def _tv(status):
    return {"data": json.dumps({"event": "art_mode_changed", "status": status})}


@pytest.fixture(autouse=True)
def _quick():
    registry = MagicMock()
    registry.entities.values.return_value = []
    with patch.object(return_log, "_TAIL", 0), \
         patch.object(return_log.er, "async_get", return_value=registry):
        yield registry


ON, OFF = "tv: art_mode_changed on", "tv: art_mode_changed off"


@pytest.mark.parametrize("marks, settled, expected", [
    ([OFF, "press", ON, "art", "settled"], True, "clean"),
    ([ON, "art", OFF, ON, "settled"], True, "flash"),  # too short for our own checks
    (["art", "lost", "art", "settled"], True, "flash"),
    (["art", "settled", OFF], True, "clean"),  # the user turned the Apple TV on
    (["art", "lost"], False, "failed"),
    ([], False, "failed"),
])
def test_result(marks, settled, expected):
    assert result_of([(0, m) for m in marks], settled) == expected


def test_one_line_timed_from_the_press(tmp_path):
    _, log = _log(tmp_path)
    with patch.object(return_log.time, "monotonic", side_effect=[99.0, 100.0, 102.0, 105.5, 107.0]):
        log.start("tv1", "Kitchen", 185.3)
        log.note("tv1", "press")
        log.note_event("tv1", _tv("on"))
        log.note("tv1", "settled")
        log.note("tv2", "press")  # not being recorded
        log.note_event("tv1", {"data": "nope"})
    asyncio.run(log.async_finish("tv1", True))
    log.note("tv1", "late")
    (line,) = _lines(tmp_path)
    assert (line["tv"], line["result"], line["viewing"]) == ("Kitchen", "clean", 185)
    assert line["timeline"] == [[-2.0, "standby"], [0.0, "press"], [3.5, ON], [5.0, "settled"]]


def test_players_are_followed_until_the_end(tmp_path, _quick):
    hass, log = _log(tmp_path)
    _quick.entities.values.return_value = [
        SimpleNamespace(entity_id="media_player.atv", platform="apple_tv", domain="media_player"),
        SimpleNamespace(entity_id="remote.atv", platform="apple_tv", domain="remote"),
        SimpleNamespace(entity_id="media_player.x", platform="sonos", domain="media_player"),
    ]
    hass.states.get.return_value = SimpleNamespace(
        state="off", last_changed=return_log.dt_util.utcnow(), attributes={"app_name": "TV"})
    with patch.object(return_log, "async_track_state_change_event") as track:
        log.start("tv1", "Kitchen", None)
    (_, ids, changed), _ = track.call_args
    assert ids == ["media_player.atv"]
    for old, new in (("off", "idle"), ("idle", "idle")):
        changed(SimpleNamespace(data={
            "old_state": SimpleNamespace(state=old),
            "new_state": SimpleNamespace(state=new, entity_id="media_player.atv")}))
    asyncio.run(log.async_finish("tv1", True))
    track.return_value.assert_called_once()
    (line,) = _lines(tmp_path)
    assert line["players"] == {"media_player.atv": ["off", 0.0, "TV"]}
    assert [what for _, what in line["timeline"]] == ["standby", "media_player.atv: idle"]


def test_turned_off_again_during_the_tail_gives_two_lines(tmp_path):
    _, log = _log(tmp_path)

    async def _main():
        log.start("tv1", "Kitchen", 1)
        with patch.object(return_log, "_TAIL", 0.02):
            first = asyncio.create_task(log.async_finish("tv1", True))
            await asyncio.sleep(0)
            log.start("tv1", "Kitchen", 2)
            await first
        await log.async_finish("tv1", False)

    asyncio.run(_main())
    assert [(x["viewing"], x["result"]) for x in _lines(tmp_path)] == [(1, "clean"), (2, "failed")]


def test_a_recording_error_does_not_stop_the_return(tmp_path, _quick):
    _quick.entities.values.side_effect = RuntimeError("boom")
    _, log = _log(tmp_path)
    log.start("tv1", "Kitchen", None)
    log.note("tv1", "press")


def test_only_a_return_after_standby_is_recorded(tmp_path):
    hass, log = _log(tmp_path)
    recorder = MagicMock()
    recorder.ended_viewing.return_value = 42
    hass.data = {"frame_art_shuffler": {"entry1": {"return_log": log, "screen_off_recorder": recorder}}}
    entry = MagicMock(entry_id="entry1")
    entry.data = {"tvs": {"tv1": {"name": "Kitchen", "ip": "192.168.1.50"}}}

    async def _rest(ip, timeout):
        return True, False

    async def _wake(ip, client, note):
        for what in ("press", "art", "settled"):
            note(what)
        return True

    async def _main():
        tasks = []
        entry.async_create_background_task = lambda h, coro, name: tasks.append(asyncio.create_task(coro))
        await art_mode_return.async_return_to_art_mode(hass, entry, "tv1")
        assert tasks == []
        await art_mode_return.async_return_to_art_mode(hass, entry, "tv1", going_to_standby=True)
        await asyncio.gather(*tasks)

    hass.data["frame_art_shuffler"]["entry1"]["art_clients"] = {"tv1": MagicMock(stop_sleep_upload=AsyncMock())}
    with patch.object(art_mode_return, "check_rest_state", _rest), \
         patch.object(art_mode_return, "wake_into_art_mode", _wake), \
         patch.object(art_mode_return, "log_activity"):
        asyncio.run(_main())
    (line,) = _lines(tmp_path)
    assert (line["viewing"], line["result"]) == (42, "clean")
