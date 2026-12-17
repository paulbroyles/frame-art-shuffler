"""Record each return to art mode after a power-off, to learn why the Apple TV sometimes flashes up.

Waking the TV also wakes the Apple TV, which in some returns takes the screen for a couple
of seconds before art is back.  What decides that is unknown, so each return gets one JSON
line in /config/frame_art/logs/art_returns.log, for comparing the two kinds:

- time: when the TV announced standby; tv
- result: "clean", "flash" (art came up and was lost again) or "failed" (never settled)
- viewing: seconds of TV before the power-off, as far as known
- players: the Apple TV media players at that moment: state, seconds in it, and app
- timeline: [seconds, what] pairs, counted from our power press (before it: negative)
    press, art, lost, settled   the wake sequence (frame_tv.wake_into_art_mode)
    tv: ...                     events from the TV itself; the best timing of a flash
    <entity_id>: <state>        an Apple TV changing state, as late as HA hears of it
    poll: on/off/unknown        our 10 s screen check, which also uses the art connection

It goes on for a while after the return, to include the Apple TV going to sleep.
Recording must never get in the way of the return, so errors here are only logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .screen_off_log import append_line

_LOGGER = logging.getLogger(__name__)

_TAIL = 20  # seconds to go on recording after the return


def result_of(timeline: list[tuple[float, str]], settled: bool) -> str:
    """Whether art was lost again between first coming up and settling."""
    had_art = False
    for _, what in timeline:
        if what == "settled":
            break
        if what in ("art", "tv: art_mode_changed on"):
            had_art = True
        elif had_art and what in ("lost", "tv: art_mode_changed off"):
            return "flash" if settled else "failed"
    return "clean" if settled else "failed"


class _Recording:
    def __init__(self, tv_name: str, viewing: float | None) -> None:
        self.started = time.monotonic()
        self.entry: dict[str, Any] = {
            "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "tv": tv_name,
            "result": None,
            "viewing": None if viewing is None else round(viewing),
            "players": {},
        }
        self.marks: list[tuple[float, str]] = []
        self.unsubscribe: Any = None

    def note(self, what: str) -> None:
        self.marks.append((time.monotonic(), what))

    def finish(self, settled: bool) -> dict[str, Any]:
        zero = next((t for t, what in self.marks if what == "press"), self.started)
        timeline = [(round(t - zero, 2), what) for t, what in self.marks]
        self.entry["result"] = result_of(timeline, settled)
        self.entry["timeline"] = timeline
        return self.entry


class ReturnLog:
    """One recording per TV at a time."""

    def __init__(self, hass: Any) -> None:
        self._hass = hass
        self._path = Path(hass.config.path("frame_art/logs/art_returns.log"))
        self._recordings: dict[str, _Recording] = {}

    def start(self, tv_id: str, tv_name: str, viewing: float | None) -> None:
        """The TV announced standby and will be brought back to art."""
        try:
            self._drop(tv_id)
            recording = self._recordings[tv_id] = _Recording(tv_name, viewing)
            recording.note("standby")
            self._watch_players(recording)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Could not start recording the return to art mode")

    def note(self, tv_id: str, what: str) -> None:
        """Add to the timeline, if a return is being recorded."""
        if recording := self._recordings.get(tv_id):
            recording.note(what)

    def note_event(self, tv_id: str, response: Any) -> None:
        """Add an event from the TV."""
        if tv_id not in self._recordings:
            return
        try:
            data = json.loads(response["data"])
            what = f"tv: {data.get('event')} {data.get('status', data.get('value', ''))}"
        except (AttributeError, KeyError, TypeError, ValueError):
            return
        self.note(tv_id, what.rstrip())

    async def async_finish(self, tv_id: str, settled: bool) -> None:
        """Record a little longer, then write the line."""
        recording = self._recordings.get(tv_id)
        if recording is None:
            return
        try:
            await asyncio.sleep(_TAIL)
        finally:
            if self._recordings.get(tv_id) is recording:  # else turned off again already
                self._drop(tv_id)
            line = json.dumps(recording.finish(settled), ensure_ascii=False)
            _LOGGER.debug("Return to art mode: %s", line)
            try:
                await self._hass.async_add_executor_job(append_line, self._path, line)
            except OSError as err:
                _LOGGER.warning("Could not write the art return log: %s", err)

    def _drop(self, tv_id: str) -> None:
        recording = self._recordings.pop(tv_id, None)
        if recording and recording.unsubscribe:
            recording.unsubscribe()

    def _watch_players(self, recording: _Recording) -> None:
        players = [
            entity.entity_id
            for entity in er.async_get(self._hass).entities.values()
            if entity.platform == "apple_tv" and entity.domain == "media_player"
        ]
        for entity_id in players:
            if state := self._hass.states.get(entity_id):
                age = (dt_util.utcnow() - state.last_changed).total_seconds()
                recording.entry["players"][entity_id] = [
                    state.state, round(age, 1), state.attributes.get("app_name")
                ]

        @callback
        def _changed(event: Any) -> None:
            old, new = event.data["old_state"], event.data["new_state"]
            if new is not None and (old is None or old.state != new.state):
                recording.note(f"{new.entity_id}: {new.state}")

        if players:
            recording.unsubscribe = async_track_state_change_event(self._hass, players, _changed)
