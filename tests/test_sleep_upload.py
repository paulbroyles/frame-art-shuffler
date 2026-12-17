"""Tests for uploading the next image while the TV falls asleep, and choosing it ahead."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.frame_art_shuffler import frame_tv, shuffle, sleep_upload
from custom_components.frame_art_shuffler.sleep_upload import SleepUpload, begin

from tests.test_shuffle import (
    _TAGSETS,
    _WEB_SOURCE_SELECT_RESULT,
    _LoadedTagsetCache,
    _make_entry,
)

TV = "tv1"


def _data(screen=False, since_off=2.0, **more):
    recorder = MagicMock()
    recorder.seconds_since_off.return_value = since_off
    return {"tv_status_cache": {TV: {"screen_on": screen}}, "screen_off_recorder": recorder, **more}


# -- when to try ---------------------------------------------------------------

@pytest.mark.parametrize("data, expected", [
    (_data(), True),
    (_data(since_off=16), False),             # too late to start
    (_data(since_off=None), False),           # never seen going off
    (_data(screen=True), False),              # on: the ordinary path
    (_data(screen=None), False),              # unknown
    (_data(art_mode_return={TV: object()}), False),
    ({"tv_status_cache": {TV: {"screen_on": False}}}, False),  # no recorder
])
def test_begin(data, expected):
    assert (begin(data, TV, "Kitchen") is not None) is expected


# -- one attempt -------------------------------------------------------------

def _attempt(data, *, since_off=2.0):
    with patch.object(sleep_upload.time, "monotonic", return_value=100.0):
        return SleepUpload(data, TV, "Kitchen", since_off)


def test_racing_the_tv_uses_one_short_attempt():
    attempt = _attempt(_data())
    with patch.object(frame_tv, "upload_before_sleep", AsyncMock(return_value="MY_F1")) as race, \
         patch.object(frame_tv, "upload_to_tv_only", AsyncMock()) as plain, \
         patch.object(sleep_upload.time, "monotonic", return_value=103.0):
        assert asyncio.run(attempt.async_upload("client", "/x.jpg", "mac", None)) == "MY_F1"
    plain.assert_not_called()
    assert race.await_args.args[2] == pytest.approx(25.0)  # 30 s after off, 5 s gone


def test_somebody_came_back_uses_the_ordinary_upload():
    data = _data()
    attempt = _attempt(data)
    data["tv_status_cache"][TV]["screen_on"] = True
    with patch.object(frame_tv, "upload_before_sleep", AsyncMock()) as race, \
         patch.object(frame_tv, "upload_to_tv_only", AsyncMock(return_value="MY_F2")):
        assert asyncio.run(attempt.async_upload("client", "/x.jpg", None, None)) == "MY_F2"
    race.assert_not_called()


@pytest.mark.parametrize("now, returning", [(128.5, False), (103.0, True)])
def test_refused_when_too_late_or_returning_to_art(now, returning, tmp_path):
    data = _data(art_mode_return={TV: object()} if returning else {})
    attempt = _attempt(data)
    with patch.object(frame_tv, "upload_before_sleep", AsyncMock()) as race, \
         patch.object(sleep_upload.time, "monotonic", return_value=now):
        with pytest.raises(frame_tv.FrameArtUploadError):
            asyncio.run(attempt.async_upload("client", "/x.jpg", None, None))
    race.assert_not_called()

    hass = MagicMock()
    hass.config.path = lambda p: str(tmp_path / p)

    async def _job(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = _job
    with patch.object(sleep_upload.time, "monotonic", return_value=now):
        asyncio.run(attempt.async_log(hass, False))
    line = json.loads((tmp_path / "frame_art/logs/sleep_uploads.log").read_text())
    assert line["result"] == "failed" and line["started"] == 2.0 and line["error"]


# -- upload_before_sleep ---------------------------------------------------------

def _client():
    client = MagicMock(ip="192.0.2.1")
    client.async_close = AsyncMock()
    client._sleep_upload = None
    return client


def _race(work, time_left=1.0, *, stop_after=None):
    client = _client()

    async def _upload(*args, **kwargs):
        assert kwargs["attempts"] == 1
        return await work()

    async def _main():
        task = asyncio.ensure_future(frame_tv.upload_before_sleep(client, "/x.jpg", time_left))
        if stop_after is not None:
            await asyncio.sleep(stop_after)
            await frame_tv.TVConnectionManager.stop_sleep_upload(client)
        return await task

    with patch.object(frame_tv, "upload_to_tv_only", _upload):
        try:
            return asyncio.run(_main()), client
        except frame_tv.FrameArtUploadError as err:
            return err, client
        finally:
            assert client._sleep_upload is None


def test_taken_in_time():
    async def _ok():
        return "MY_F3"
    result, client = _race(_ok)
    assert result == "MY_F3"
    client.async_close.assert_not_called()


def test_too_slow_drops_the_connection():
    async def _hang():
        await asyncio.sleep(10)
    result, client = _race(_hang, 0.05)
    assert "before falling asleep" in str(result)
    client.async_close.assert_awaited_once()


def test_failure_drops_the_connection():
    async def _fail():
        raise frame_tv.FrameArtUploadError("no answer")
    result, client = _race(_fail)
    assert "no answer" in str(result)
    client.async_close.assert_awaited_once()


def test_stopped_leaves_the_connection_to_the_one_who_needs_it():
    async def _hang():
        await asyncio.sleep(10)
    result, client = _race(_hang, 5, stop_after=0.02)
    assert "Stopped" in str(result)
    client.async_close.assert_not_called()


# -- the next image, chosen ahead ----------------------------------------------

def _entry_data(screen):
    return {
        "tagset_cache": _LoadedTagsetCache(_TAGSETS),
        "staged_images": {},
        "shuffle_cache": {},
        "art_clients": {TV: MagicMock()},
        "tv_status_cache": {TV: {"screen_on": screen}},
    }


def _select_next(entry_data, select, moods=()):
    with patch.object(shuffle, "_async_select_image", select), \
         patch.object(shuffle, "_resolve_active_moods", return_value=list(moods)):
        return asyncio.run(shuffle._async_select_next(
            MagicMock(), _make_entry(), TV, entry_data, _make_entry().data["tvs"][TV], None))


def test_a_choice_made_ahead_is_used_once():
    entry_data = _entry_data(True)
    select = AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT)
    first = _select_next(entry_data, select)
    entry_data["next_choice"] = {TV: first}
    assert _select_next(entry_data, select) is first
    assert select.await_count == 1
    assert TV not in entry_data["next_choice"]


def test_a_choice_for_other_moods_is_not_used():
    entry_data = _entry_data(True)
    select = AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT)
    entry_data["next_choice"] = {TV: _select_next(entry_data, select)}
    _select_next(entry_data, select, moods=["night"])
    assert select.await_count == 2


def test_choosing_ahead_downloads_a_web_image():
    entry_data = _entry_data(True)
    entry = _make_entry()
    hass = MagicMock()
    with patch.object(shuffle, "_async_select_image", AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT)), \
         patch.object(shuffle, "_resolve_active_moods", return_value=[]), \
         patch.object(shuffle, "get_tv_device", return_value=MagicMock(id="dev1")), \
         patch.object(shuffle, "_async_trigger_prefetch", AsyncMock()) as prefetch:
        asyncio.run(shuffle._async_choose_next(hass, entry, TV, entry_data, entry.data["tvs"][TV]))
    assert entry_data["next_choice"][TV]["image"]["_virtual_tag_id"] == "google-wallpaper"
    assert prefetch.await_args.args[2:4] == ("dev1", "google-wallpaper")


# -- the pre-upload with the screen off ------------------------------------------

def _pre_upload(entry_data, inner, attempt=True):
    hass = MagicMock()
    hass.async_create_background_task = lambda coro, name: coro.close()
    attempt_obj = MagicMock(async_log=AsyncMock()) if attempt else None
    with patch.object(shuffle, "begin_sleep_upload", return_value=attempt_obj), \
         patch.object(shuffle, "_async_pre_upload_next_inner", inner):
        asyncio.run(shuffle._async_pre_upload_next(hass, _make_entry(), TV, entry_data))
    return attempt_obj


def test_screen_off_upload_is_tried_and_logged():
    entry_data = _entry_data(False)
    seen = []

    async def _inner(hass, entry, tv_id, data, tv_config):
        seen.append(data["sleep_uploads"][tv_id])
        data["staged_images"][tv_id] = {"content_id": "MY_F4"}

    attempt = _pre_upload(entry_data, _inner)
    assert seen == [attempt]
    assert entry_data["sleep_uploads"] == {}
    attempt.async_log.assert_awaited_once()
    assert attempt.async_log.await_args.args[1] is True


def test_screen_off_too_late_still_waits_for_the_screen():
    entry_data = _entry_data(False)
    inner = AsyncMock()
    _pre_upload(entry_data, inner, attempt=False)
    inner.assert_not_called()


def test_failed_attempt_hands_over_if_somebody_came_back():
    entry_data = _entry_data(False)
    calls = []

    async def _inner(hass, entry, tv_id, data, tv_config):
        calls.append(tv_id in data.get("sleep_uploads", {}))
        if len(calls) == 1:
            data["tv_status_cache"][tv_id]["screen_on"] = True  # walked in meanwhile
        else:
            data["staged_images"][tv_id] = {"content_id": "MY_F5"}

    attempt = _pre_upload(entry_data, _inner)
    assert calls == [True, False]
    assert attempt.async_log.await_args.args[1] is False
    assert "tv1" in entry_data["staged_images"]


# -- a screen-off shuffle with nothing staged -----------------------------------

def _silent_shuffle(entry_data, stage, attempt=True):
    entry = _make_entry()

    async def _pre_upload(hass, entry, tv_id, data):
        if stage:
            data["staged_images"][tv_id] = {
                "content_id": "MY_F6",
                "tagset_fingerprint": shuffle.get_tagset_fingerprint(entry, tv_id, tagsets=_TAGSETS),
            }

    pre_upload = AsyncMock(side_effect=_pre_upload)
    fast = AsyncMock(return_value=True)
    hass = MagicMock()
    hass.data = {"frame_art_shuffler": {"entry123": entry_data}}
    with patch.object(shuffle, "begin_sleep_upload", return_value=object() if attempt else None), \
         patch.object(shuffle, "_async_pre_upload_next", pre_upload), \
         patch.object(shuffle, "_async_fast_path_shuffle", fast), \
         patch.object(shuffle, "_async_select_image", AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT)), \
         patch.object(shuffle, "log_activity"):
        result = asyncio.run(shuffle._async_shuffle_tv_inner(
            hass, entry, TV, entry.data["tvs"][TV], "Test TV", "button", False,
            lambda s, m: None, screen_on=False))
    return result, pre_upload, fast


def test_nothing_staged_at_screen_off_uploads_then_shows_it():
    result, pre_upload, fast = _silent_shuffle(_entry_data(False), stage=True)
    assert result is True
    pre_upload.assert_awaited()
    fast.assert_awaited_once()


def test_nothing_staged_and_the_upload_fails_skips_as_before():
    result, pre_upload, fast = _silent_shuffle(_entry_data(False), stage=False)
    assert result is False
    assert pre_upload.await_count == 1
    fast.assert_not_called()


def test_too_late_to_try_skips_as_before():
    result, pre_upload, _ = _silent_shuffle(_entry_data(False), stage=True, attempt=False)
    assert result is False
    pre_upload.assert_not_called()
