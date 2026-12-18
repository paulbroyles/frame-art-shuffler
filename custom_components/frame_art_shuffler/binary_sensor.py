"""Binary sensor platform for Frame Art Shuffler TVs."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any, Callable, Iterable

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .config_entry import get_active_tagset_name, get_tv_config
from .const import DOMAIN, SIGNAL_ORIENTATION
from . import frame_tv
from .frame_tv import get_tv_orientation
from .shuffle import async_reshuffle_if_pending, async_stage_on_screen_on

_LOGGER = logging.getLogger(__name__)

# Polling interval for TV status checks
TV_STATUS_POLL_INTERVAL = timedelta(seconds=10)
# Timeout for status checks (short to avoid blocking)
TV_STATUS_CHECK_TIMEOUT = 5
# After the TV announces standby, check the screen this often, for this long
_STANDBY_WATCH_INTERVAL = 0.5  # seconds
_STANDBY_WATCH = 12            # seconds


SCREEN_ON_DESCRIPTION = BinarySensorEntityDescription(
    key="screen_on",
    device_class=BinarySensorDeviceClass.POWER,
    icon="mdi:television",
    translation_key="screen_on",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities,
) -> None:
    """Set up Frame Art TV binary sensors for a config entry."""

    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]

    # Initialize the status cache in hass.data
    tv_status_cache: dict[str, dict[str, bool | None]] = {}
    data["tv_status_cache"] = tv_status_cache

    tracked: dict[str, tuple] = {}

    @callback
    def _process_tvs(tvs: Iterable[dict[str, Any]]) -> None:
        new_entities: list[BinarySensorEntity] = []
        for tv in tvs:
            tv_id = tv.get("id")
            if not tv_id or tv_id in tracked:
                continue

            # Initialize status cache for this TV
            tv_status_cache[tv_id] = {
                "screen_on": None,
                "orientation": None,
            }

            # Create binary sensors per TV
            screen_on_entity = FrameArtScreenOnEntity(hass, entry, tv_id)

            tracked[tv_id] = screen_on_entity
            new_entities.append(screen_on_entity)

        if new_entities:
            async_add_entities(new_entities)

    _process_tvs(coordinator.data or [])

    @callback
    def _handle_coordinator_update() -> None:
        _process_tvs(coordinator.data or [])

    unsubscribe = coordinator.async_add_listener(_handle_coordinator_update)
    entry.async_on_unload(unsubscribe)

    orientation_checks: set[str] = set()  # TVs with an orientation check in progress

    # Set up polling for TV status
    async def async_poll_tv_status(_now: Any) -> None:
        """Poll all TVs for their current status."""
        for tv in coordinator.data or []:
            tv_id = tv.get("id")
            if not tv_id:
                continue

            tv_config = get_tv_config(entry, tv_id)
            if not tv_config:
                continue

            ip = tv_config.get("ip")
            if not ip:
                continue

            tv_name = tv_config.get("name", tv_id)
            
            # Check screen status (read-only REST call).  Read the old value after it, so that
            # of two polls at once (see async_poll_until_off) only one sees a change.
            old_screen_on = tv_status_cache[tv_id].get("screen_on")
            try:
                screen_on = await frame_tv.is_screen_on(ip, TV_STATUS_CHECK_TIMEOUT)
                old_screen_on = tv_status_cache[tv_id].get("screen_on")
                tv_status_cache[tv_id]["screen_on"] = screen_on
            except Exception as err:
                _LOGGER.debug(f"Failed to check screen status for {tv_name}: {err}")

            if return_log := data.get("return_log"):
                seen = {True: "on", False: "off"}.get(tv_status_cache[tv_id].get("screen_on"), "unknown")
                return_log.note(tv_id, f"poll: {seen}")

            # Record what the TV was showing when the screen went off.
            # Skipped during a return to art mode: it needs the connection to itself.
            recorder = data.get("screen_off_recorder")
            if recorder and tv_id not in data.get("art_mode_return", {}):
                now_on = tv_status_cache[tv_id].get("screen_on")
                mode_client = data.get("art_clients", {}).get(tv_id)
                if now_on and mode_client:
                    await recorder.async_poll_mode(tv_id, mode_client)
                    if background := data.get("background_shuffle"):
                        background.check(tv_id, tv_name)
                elif old_screen_on and now_on is False:
                    await recorder.async_screen_off_polled(tv_id, tv_name, ip)

            # Check orientation via art WebSocket (retain last known value on failure)
            # One check at a time: with the TV asleep each can outlast the poll interval,
            # and a backlog would all hit the TV at the moment it wakes.
            client = data.get("art_clients", {}).get(tv_id)
            if client and tv_id not in orientation_checks:
                old_orientation = tv_status_cache[tv_id].get("orientation")
                orientation_checks.add(tv_id)
                try:
                    orientation = await get_tv_orientation(client)
                finally:
                    orientation_checks.discard(tv_id)
                if orientation is not None and orientation != old_orientation:
                    tv_status_cache[tv_id]["orientation"] = orientation
                    async_dispatcher_send(
                        hass,
                        f"{SIGNAL_ORIENTATION}_{entry.entry_id}_{tv_id}",
                    )

            # Handle motion control based on screen state
            if tv_status_cache[tv_id]["screen_on"]:
                # Fallback: Start motion off timer if TV is on but no timer exists
                # This catches external power-on (remote, app, etc.)
                if tv_config.get("enable_motion_control", False):
                    motion_off_times = data.get("motion_off_times", {})
                    if tv_id not in motion_off_times:
                        start_motion_off_timer = data.get("start_motion_off_timer")
                        if start_motion_off_timer:
                            start_motion_off_timer(tv_id)
                            _LOGGER.debug(f"Auto motion: Started off timer for {tv_name} (external power-on)")
            else:
                # Screen is off - cancel motion off timer if one exists
                if tv_config.get("enable_motion_control", False):
                    motion_off_times = data.get("motion_off_times", {})
                    if tv_id in motion_off_times:
                        cancel_motion_off_timer = data.get("cancel_motion_off_timer")
                        if cancel_motion_off_timer:
                            cancel_motion_off_timer(tv_id)
                            _LOGGER.info(f"Auto motion: Cancelled off timer for {tv_name} (screen is off)")

            # Only notify HA if state actually changed
            new_screen_on = tv_status_cache[tv_id].get("screen_on")

            # While the screen is on the TV is awake, so this is when to stage the next
            # image if nothing usable is staged (a silent screen-off shuffle defers its
            # staging to here rather than racing the TV into deep sleep).  Staging runs
            # at once when the screen comes on and is retried with backoff if it fails.
            if new_screen_on is True:
                transition = old_screen_on is not True
                if transition:
                    _LOGGER.debug("Screen on detected by poll for %s", tv_name)
                    if tv_id in data.get("pending_reshuffles", set()):
                        hass.async_create_background_task(
                            async_reshuffle_if_pending(hass, entry, tv_id),
                            f"pending-reshuffle-{tv_id}",
                        )
                async_stage_on_screen_on(hass, entry, tv_id, transition=transition)
            
            if tv_id in tracked:
                screen_entity = tracked[tv_id]
                if new_screen_on != old_screen_on and screen_entity.hass is not None:
                    screen_entity.async_write_ha_state()
                    
                    # Update display log when screen state changes
                    display_log = data.get("display_log")
                    if display_log and old_screen_on is not None:
                        if old_screen_on and not new_screen_on:
                            # Screen turned off - close the current display session
                            display_log.note_screen_off(tv_id=tv_id, tv_name=tv_name)
                            _LOGGER.debug(f"Display log: Closed session for {tv_name} (screen off detected by poll)")
                        elif not old_screen_on and new_screen_on:
                            # Screen turned on - start a new session if we know the current image
                            # Get current image from shuffle_cache or config
                            shuffle_cache = data.get("shuffle_cache", {}).get(tv_id, {})
                            current_image = shuffle_cache.get("current_image")
                            if not current_image:
                                current_image = tv_config.get("current_image")
                            
                            if current_image:
                                image_tags: list[str] = []
                                image_cache = data.get("image_cache")
                                if image_cache:
                                    try:
                                        image_meta = await image_cache.get_image(current_image)
                                        if image_meta:
                                            image_tags = list(image_meta.get("tags", []))
                                    except Exception:
                                        pass
                                
                                # Get TV's configured tags for matched_tags computation
                                tv_tags = tv_config.get("include_tags") if tv_config else None
                                
                                # Get matte and filter from shuffle_cache (may be None if not available)
                                current_matte = shuffle_cache.get("current_matte")
                                current_filter = shuffle_cache.get("current_filter")
                                
                                # Get active tagset name
                                tagset_name = get_active_tagset_name(entry, tv_id)
                                
                                display_log.note_screen_on(
                                    tv_id=tv_id,
                                    tv_name=tv_name,
                                    filename=current_image,
                                    tags=image_tags,
                                    tv_tags=tv_tags,
                                    matte=current_matte,
                                    photo_filter=current_filter,
                                    tagset_name=tagset_name,
                                )
                                _LOGGER.debug(f"Display log: Started session for {tv_name} (screen on detected by poll)")

    async def async_poll_until_off(tv_id: str) -> None:
        """The TV announced standby: notice the screen going off without waiting for the poll.

        The TV falls asleep 20-25 s later, and a shuffle and an upload may have to fit in.
        """
        ip = (get_tv_config(entry, tv_id) or {}).get("ip")
        deadline = time.monotonic() + _STANDBY_WATCH
        while ip and time.monotonic() < deadline:
            if not await frame_tv.is_screen_on(ip, TV_STATUS_CHECK_TIMEOUT):
                await async_poll_tv_status(None)
                return
            await asyncio.sleep(_STANDBY_WATCH_INTERVAL)

    data["async_poll_until_off"] = async_poll_until_off

    # Start polling
    cancel_poll = async_track_time_interval(
        hass,
        async_poll_tv_status,
        TV_STATUS_POLL_INTERVAL,
    )
    entry.async_on_unload(cancel_poll)

    # Do an initial poll
    hass.async_create_task(async_poll_tv_status(None))


class FrameArtScreenOnEntity(BinarySensorEntity):
    """Binary sensor for TV screen power state."""

    entity_description = SCREEN_ON_DESCRIPTION
    _attr_has_entity_name = True
    _attr_name = "Screen On"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        tv_id: str,
    ) -> None:
        self._hass = hass
        self._tv_id = tv_id
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{tv_id}_screen_on"

        tv_config = get_tv_config(entry, tv_id)
        tv_name = tv_config.get("name", tv_id) if tv_config else tv_id

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, tv_id)},
            name=tv_name,
            manufacturer="Samsung",
            model="Frame TV",
        )

    @property
    def is_on(self) -> bool | None:
        """Return True if the screen is on."""
        data = self._hass.data.get(DOMAIN, {}).get(self._entry.entry_id, {})
        status_cache = data.get("tv_status_cache", {})
        tv_status = status_cache.get(self._tv_id, {})
        return tv_status.get("screen_on")

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        # Available if we have a TV config
        return get_tv_config(self._entry, self._tv_id) is not None
