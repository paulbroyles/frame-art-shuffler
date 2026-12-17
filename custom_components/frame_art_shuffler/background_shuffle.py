"""Change the art while the TV is showing something else, so it is new on coming back.

Once the TV has shown TV (the Apple TV, say) for a couple of minutes, the staged image is
selected without being shown.  That happens once per viewing, and the shuffle at the next
screen-off is then skipped, because nobody has seen the new picture yet.  It is skipped
after a shorter viewing too: the art was away too briefly to change.

Whether this model can select an image without leaving TV mode is not documented, so each
run checks.  If the TV jumps to art mode it is sent straight back, and the feature turns
itself off for that TV until its entry in .storage is removed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from . import frame_tv
from .activity import log_activity
from .const import DOMAIN
from .shuffle import async_shuffle_tv

_LOGGER = logging.getLogger(__name__)

_MIN_TV_TIME = 120      # seconds of TV before the art is changed
_MODE_MAX_AGE = 15      # seconds; an older reading may be out of date
_ENDED_MAX_AGE = 30     # seconds after the screen went off that a shuffle belongs to it
_WATCH_CHECKS = 5       # mode checks after the change...
_WATCH_INTERVAL = 1.0   # ...and seconds between them


class BackgroundShuffle:
    """Decides when to change the art behind what the TV is showing."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, recorder: Any) -> None:
        self._hass = hass
        self._entry = entry
        self._recorder = recorder
        self._store: Store = Store(hass, 1, f"{DOMAIN}_background_shuffle")
        self._disabled: set[str] = set()
        self._tried: dict[str, float] = {}     # tv_id -> start of the viewing it was tried in
        self._changed: dict[str, float] = {}   # tv_id -> when the art was last changed

    async def async_load(self) -> None:
        """Read which TVs this was turned off for."""
        self._disabled = set((await self._store.async_load() or {}).get("disabled", []))

    def art_unseen(self, tv_id: str) -> bool:
        """True if the art was changed in the background and has not been on screen since."""
        changed = self._changed.get(tv_id)
        if changed is None:
            return False
        seen = self._recorder.art_seen_at(tv_id)
        return seen is None or seen < changed

    def skip_reason(self, tv_id: str) -> str | None:
        """Why a shuffle at screen-off should not run, or None if it should."""
        if self.art_unseen(tv_id):
            return "the art was already changed while the TV was in use"
        viewing = self._recorder.ended_viewing(tv_id, _ENDED_MAX_AGE)
        if viewing is not None and viewing < _MIN_TV_TIME:
            return "the TV was in use for less than 2 minutes"
        return None

    def check(self, tv_id: str, tv_name: str) -> None:
        """Start a background shuffle if it is time.  Called by each screen check, screen on."""
        data = self._hass.data.get(DOMAIN, {}).get(self._entry.entry_id, {})
        viewing = self._recorder.showing_tv_since(tv_id, _MODE_MAX_AGE)
        if (
            viewing is None
            or time.monotonic() - viewing < _MIN_TV_TIME
            or tv_id in self._disabled
            or self._tried.get(tv_id) == viewing
            or tv_id in data.get("art_mode_return", {})
            or tv_id in data.get("upload_in_progress", set())
            or tv_id not in data.get("staged_images", {})  # staging is retried; so is this
        ):
            return
        self._tried[tv_id] = viewing
        self._entry.async_create_background_task(
            self._hass, self._async_run(tv_id, tv_name, data), f"frame_art_background_{tv_id}"
        )

    async def _async_run(self, tv_id: str, tv_name: str, data: dict[str, Any]) -> None:
        client = data.get("art_clients", {}).get(tv_id)
        if client is None:
            return
        _LOGGER.info("Background shuffle for %s: changing the art behind TV mode", tv_name)
        watch = asyncio.create_task(self._async_left_tv_mode(client))
        started = time.monotonic()
        try:
            changed = await async_shuffle_tv(
                self._hass, self._entry, tv_id, reason="background", screen_on=False,
                background=True,
            )
            jumped = await watch
        finally:
            watch.cancel()
        if changed:
            self._changed[tv_id] = started
        if not jumped:
            _LOGGER.info(
                "Background shuffle for %s: %s, TV mode undisturbed",
                tv_name, "art changed" if changed else "art not changed",
            )
            return

        message = "Background shuffle turned off: it switched the TV to art mode"
        _LOGGER.warning("%s (%s). Sending it back to TV mode", message, tv_name)
        log_activity(self._hass, self._entry.entry_id, tv_id, "shuffle_skipped", message)
        self._disabled.add(tv_id)
        await self._store.async_save({"disabled": sorted(self._disabled)})
        try:
            await client.art.set_artmode("off", timeout=3)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning("Could not send %s back to TV mode: %s", tv_name, err)

    async def _async_left_tv_mode(self, client: Any) -> bool:
        """Watch the TV during and after the change; True as soon as it is in art mode."""
        for _ in range(_WATCH_CHECKS):
            await asyncio.sleep(_WATCH_INTERVAL)
            if await frame_tv.is_art_mode_enabled(client):
                return True
        return False
