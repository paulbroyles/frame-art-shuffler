"""Tests for changing the art while the TV is showing something else."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.frame_art_shuffler import background_shuffle as bg
from custom_components.frame_art_shuffler import frame_tv, shuffle
from custom_components.frame_art_shuffler import screen_off_log

TV = "tv1"


class _Env:
    """One TV on a fake clock, checked every 10 s as the real poll does."""

    def __init__(self, *, jumps=False, shuffle_ok=True):
        self.now = 1000.0
        self.runs = []
        self.jumps = jumps
        self.client = MagicMock()
        self.client.art.set_artmode = AsyncMock(return_value=True)
        self.data = {"art_clients": {TV: self.client}, "staged_images": {TV: {}}}
        self.entry = MagicMock(entry_id="e1")
        self.entry.async_create_background_task = lambda hass, coro, name: asyncio.run(coro)
        self.hass = MagicMock()
        self.hass.data = {"frame_art_shuffler": {"e1": self.data}}
        self.hass.config.path = lambda p: f"/nonexistent/{p}"
        self.recorder = screen_off_log.ScreenOffRecorder(self.hass)
        self.shuffle_ok = shuffle_ok
        self.saved = None
        with patch.object(bg, "Store"):
            self.bg = bg.BackgroundShuffle(self.hass, self.entry, self.recorder)
        self.bg._store.async_save = AsyncMock(side_effect=self._save)

    async def _save(self, value):
        self.saved = value

    async def _shuffle(self, *args, **kwargs):
        assert kwargs["background"] is True
        self.runs.append(self.now)
        return self.shuffle_ok

    async def _mode(self, client):
        return self.jumps

    def show(self, mode, seconds):
        with patch.object(bg.time, "monotonic", lambda: self.now), \
             patch.object(bg, "async_shuffle_tv", self._shuffle), \
             patch.object(bg, "log_activity"), \
             patch.object(bg, "_WATCH_INTERVAL", 0), \
             patch.object(frame_tv, "is_art_mode_enabled", self._mode):
            for _ in range(seconds // 10):
                self.now += 10
                self.recorder.note_mode(TV, mode == "art")
                self.bg.check(TV, "Kitchen")

    def unseen(self):
        return self.bg.art_unseen(TV)


def test_changes_once_after_two_minutes():
    env = _Env()
    env.show("art", 60)
    env.show("tv", 120)
    assert env.runs == []
    env.show("tv", 3600)
    assert len(env.runs) == 1


def test_brief_tv_mode_does_not_change_the_art():
    """The TV passes through TV mode while returning to art."""
    env = _Env()
    for _ in range(5):
        env.show("tv", 60)
        env.show("art", 60)
    assert env.runs == []


def test_each_viewing_gets_its_own_change():
    env = _Env()
    env.show("tv", 300)
    env.show("art", 60)
    env.show("tv", 300)
    assert len(env.runs) == 2


def test_screen_off_ends_the_viewing():
    env = _Env()
    env.show("tv", 100)
    with patch.object(bg.time, "monotonic", lambda: env.now):
        env.recorder._enter_standby(TV)
    env.recorder._in_standby.clear()
    env.show("tv", 100)
    assert env.runs == []


@pytest.mark.parametrize("key,value", [
    ("art_mode_return", {TV: object()}),
    ("upload_in_progress", {TV}),
    ("staged_images", {}),
])
def test_waits_while_busy_or_nothing_is_staged(key, value):
    env = _Env()
    normal = env.data.get(key, {})
    env.data[key] = value
    env.show("tv", 300)
    assert env.runs == []
    env.data[key] = normal
    env.show("tv", 10)
    assert len(env.runs) == 1


def test_unseen_until_art_is_on_screen():
    env = _Env()
    assert env.unseen() is False
    env.show("art", 60)
    env.show("tv", 300)
    assert env.unseen() is True
    env.show("art", 20)      # a glimpse: the Apple TV took over again
    env.show("tv", 20)
    assert env.unseen() is True
    env.show("art", 80)
    assert env.unseen() is False


@pytest.mark.parametrize("before,seconds,skipped", [
    ("tv", 60, True),     # the art was away for under 2 minutes
    ("tv", 300, False),   # long enough, and the background change failed
    ("art", 60, False),   # an ordinary screen-off
])
def test_screen_off_after_a_brief_viewing_does_not_shuffle(before, seconds, skipped):
    env = _Env(shuffle_ok=False)
    env.show("art", 60)
    env.show(before, seconds)
    with patch.object(bg.time, "monotonic", lambda: env.now):
        env.recorder._enter_standby(TV)   # the TV announces it...
        env.now += 5
        env.recorder._enter_standby(TV)   # ...and the screen check sees it
        assert (env.bg.skip_reason(TV) is not None) is skipped
        env.now += 60                     # a later press of the button is not affected
        assert env.bg.skip_reason(TV) is None


def test_not_unseen_if_the_change_failed():
    env = _Env(shuffle_ok=False)
    env.show("tv", 300)
    assert len(env.runs) == 1 and env.unseen() is False


def test_jump_to_art_mode_is_undone_and_turns_the_feature_off():
    env = _Env(jumps=True)
    env.show("tv", 300)
    env.client.art.set_artmode.assert_awaited_once_with("off", timeout=3)
    assert env.saved == {"disabled": [TV]}
    env.show("art", 60)
    env.show("tv", 300)
    assert len(env.runs) == 1


def _shuffle(*, background=False, unseen=True, screen=False):
    inner = AsyncMock(return_value=True)
    entry = MagicMock(entry_id="e1")
    entry.data = {"tvs": {TV: {"name": "Kitchen", "ip": "192.168.1.50"}}}
    hass = MagicMock()
    hass.data = {"frame_art_shuffler": {"e1": {
        "tv_status_cache": {TV: {"screen_on": screen}},
        "background_shuffle": MagicMock(skip_reason=lambda tv_id: "unseen" if unseen else None),
    }}}
    with patch.object(shuffle, "_async_shuffle_tv_inner", inner), \
         patch.object(shuffle, "log_activity"), \
         patch.object(shuffle, "_ART_MODE_RETURN_GRACE", 0):
        asyncio.run(shuffle.async_shuffle_tv(
            hass, entry, TV, screen_on=False, background=background))
    return inner.await_count


def test_screen_off_shuffle_skipped_only_while_the_new_art_is_unseen():
    assert _shuffle(unseen=True) == 0
    assert _shuffle(unseen=False) == 1
    assert _shuffle(unseen=True, screen=True) == 1
    assert _shuffle(unseen=True, background=True) == 1


@pytest.mark.parametrize("selected", [True, False])
def test_select_in_background_never_shows_and_must_be_confirmed(selected):
    client = MagicMock(ip="192.168.1.50")
    client.ensure_connected = AsyncMock()
    client.art.select_image = AsyncMock()

    async def _run():
        with patch.object(frame_tv, "_check_rest_state", AsyncMock(return_value=(True, True))), \
             patch.object(frame_tv, "_ensure_tv_reachable", AsyncMock()), \
             patch.object(frame_tv, "_poll_until", AsyncMock(return_value=selected)), \
             patch.object(frame_tv, "_delete_other_images", AsyncMock()) as delete:
            ok = await frame_tv.select_and_cleanup(
                client, "MY_F1", screen_on=False, background=True, blocking_cleanup=True)
            return ok, delete.await_count

    assert asyncio.run(_run()) == (selected, int(selected))
    client.art.select_image.assert_awaited_once_with("MY_F1", show=False)
