"""Decide whether a screen-off should be followed by a return to art mode, and log it.

The Frame turns its own screen off when the room is empty, and the Apple TV turns it
off over CEC.  Only the second should be followed by a return to art mode.  The
rule is "the screen went off while the TV was showing something other than art, and we
did not turn it off".  When the mode is unknown the TV is left alone.

Each line of /config/frame_art/logs/screen_off.log is one JSON object:

- signal: "standby_event" (the TV announced it) or "poll" (the 10 s screen check saw it);
  one screen-off normally produces both
- showing: "art", "tv" or null, as last known before the screen went off
- showing_age: seconds since that was last confirmed
- mode_after: art mode status right after the announcement (standby_event only)
- by_us: we sent a power command just before
- would_return: the rule says to return to art mode (acted on for standby_event only)
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from . import frame_tv

_LOGGER = logging.getLogger(__name__)

_BY_US_WINDOW = 30        # seconds
_MODE_AFTER_TIMEOUT = 2.0  # seconds
# The screen check can still say "on" for a while after the TV announces standby.
_STANDBY_SETTLE = 20       # seconds
_ART_SEEN_AFTER = 60       # seconds on screen before a picture counts as seen


def append_line(path: Path, line: str) -> None:
    """Blocking; run in an executor."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")


class ScreenOffRecorder:
    """Tracks what each TV is showing and logs it when the screen goes off."""

    def __init__(self, hass: Any) -> None:
        self._hass = hass
        self._path = Path(hass.config.path("frame_art/logs/screen_off.log"))
        self._showing: dict[str, tuple[str, float]] = {}
        self._tv_since: dict[str, float] = {}    # tv_id -> start of the current viewing
        self._art_since: dict[str, float] = {}   # tv_id -> start of the current art display
        self._art_seen: dict[str, float] = {}    # tv_id -> when art last counted as seen
        self._in_standby: dict[str, float] = {}  # tv_id -> when it went
        # tv_id -> (when the screen last went off, length of the viewing that ended, if any)
        self._ended: dict[str, tuple[float, float | None]] = {}

    def note_mode(self, tv_id: str, art_mode: bool | None) -> None:
        """Remember the mode.  Ignored in standby, where the TV's answer differs."""
        if art_mode is None or tv_id in self._in_standby:
            return
        now = time.monotonic()
        self._showing[tv_id] = ("art" if art_mode else "tv", now)
        if art_mode:
            if now - self._art_since.setdefault(tv_id, now) >= _ART_SEEN_AFTER:
                self._art_seen[tv_id] = now
            self._tv_since.pop(tv_id, None)
        else:
            self._tv_since.setdefault(tv_id, now)
            self._art_since.pop(tv_id, None)

    def showing_tv_since(self, tv_id: str, max_age: float) -> float | None:
        """When the current viewing began, or None if not (or not recently) seen in TV mode."""
        _, confirmed = self._showing.get(tv_id, (None, None))
        if confirmed is None or time.monotonic() - confirmed > max_age:
            return None
        return self._tv_since.get(tv_id)

    def art_seen_at(self, tv_id: str) -> float | None:
        """When art was last on the screen, not counting displays under a minute."""
        return self._art_seen.get(tv_id)

    def ended_viewing(self, tv_id: str, max_age: float) -> float | None:
        """Seconds of TV before the screen went off, or None if that was art or not recent."""
        when, length = self._ended.get(tv_id, (None, None))
        if when is None or time.monotonic() - when > max_age:
            return None
        return length

    def seconds_since_off(self, tv_id: str) -> float | None:
        """Seconds since the screen last went off, or None if that has not been seen."""
        when, _ = self._ended.get(tv_id, (None, None))
        return None if when is None else time.monotonic() - when

    def _enter_standby(self, tv_id: str) -> None:
        now = time.monotonic()
        if tv_id not in self._in_standby:  # the second signal of a screen-off knows less
            since = self._tv_since.get(tv_id)
            self._ended[tv_id] = (now, None if since is None else now - since)
        self._in_standby[tv_id] = now
        self._tv_since.pop(tv_id, None)
        self._art_since.pop(tv_id, None)

    def note_event(self, tv_id: str, response: Any) -> None:
        """Take the mode from an art_mode_changed event, or leave standby on wakeup."""
        try:
            data = json.loads(response["data"])
        except (KeyError, TypeError, ValueError):
            return
        _LOGGER.debug("TV event for %s: %s %s", tv_id, data.get("event"), data.get("status", ""))
        if data.get("event") == "wakeup":
            self._in_standby.pop(tv_id, None)
        elif data.get("event") == "art_mode_changed":
            status = data.get("status", data.get("value"))
            if status in ("on", "off"):
                self.note_mode(tv_id, status == "on")

    async def async_poll_mode(self, tv_id: str, client: Any) -> None:
        """Refresh the mode.  Call only when the screen has just been seen on."""
        went = self._in_standby.get(tv_id)
        if went is not None:
            if time.monotonic() - went < _STANDBY_SETTLE:
                return
            del self._in_standby[tv_id]
        self.note_mode(tv_id, await frame_tv.is_art_mode_enabled(client))

    async def async_standby_event(
        self, tv_id: str, tv_name: str, client: Any, return_to_art: Callable[[], None]
    ) -> None:
        """The TV announced standby.  Calls return_to_art, which must not block, if it applies."""
        entry = self._entry(tv_id, tv_name, client.ip, "standby_event")
        self._enter_standby(tv_id)
        if entry["would_return"]:
            return_to_art()
        try:
            entry["mode_after"] = await asyncio.wait_for(
                client.art.get_artmode(), _MODE_AFTER_TIMEOUT
            )
        except Exception as err:  # pylint: disable=broad-except
            entry["mode_after"] = f"unknown ({type(err).__name__})"
        await self._async_write(entry)

    async def async_screen_off_polled(self, tv_id: str, tv_name: str, ip: str) -> None:
        """The screen check found the screen off."""
        entry = self._entry(tv_id, tv_name, ip, "poll")
        self._enter_standby(tv_id)
        await self._async_write(entry)

    def _entry(self, tv_id: str, tv_name: str, ip: str, signal: str) -> dict[str, Any]:
        showing, seen = self._showing.get(tv_id, (None, None))
        since_power = frame_tv.seconds_since_power_command(ip)
        by_us = since_power is not None and since_power < _BY_US_WINDOW
        return {
            "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "tv": tv_name,
            "signal": signal,
            "showing": showing,
            "showing_age": None if seen is None else round(time.monotonic() - seen, 1),
            "by_us": by_us,
            "would_return": showing == "tv" and not by_us,
        }

    async def _async_write(self, entry: dict[str, Any]) -> None:
        line = json.dumps(entry, ensure_ascii=False)
        _LOGGER.debug("Screen off: %s", line)
        try:
            await self._hass.async_add_executor_job(append_line, self._path, line)
        except OSError as err:
            _LOGGER.warning("Could not write the screen-off log: %s", err)
