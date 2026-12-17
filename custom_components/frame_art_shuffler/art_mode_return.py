"""Bring a TV back to art mode: the Art Mode button, and after a CEC power-off.

One attempt per TV runs at a time.  KEY_POWER is a toggle, so two attempts at once (say
the TV's own announcement and an automation pressing the button) could turn it off again.
"""

from __future__ import annotations

import asyncio
import logging
import time
from functools import partial

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .activity import log_activity
from .config_entry import get_tv_config
from .const import DOMAIN
from .frame_tv import FrameArtError, check_rest_state, set_art_mode, tv_on, wake_into_art_mode

_LOGGER = logging.getLogger(__name__)

EVENT_RETURNED_TO_ART = f"{DOMAIN}_returned_to_art"

_SCREEN_OFF_POLL = 0.3       # seconds
_SCREEN_OFF_MAX_WAIT = 15.0  # seconds


async def async_return_to_art_mode(
    hass: HomeAssistant, entry: ConfigEntry, tv_id: str, *, going_to_standby: bool = False
) -> None:
    """Switch the TV to art mode, waking it if needed (see _async_return).

    After a return that followed a standby announcement, fires EVENT_RETURNED_TO_ART: waking
    the TV also woke whatever turned it off, and an automation can put that back to sleep.
    """
    started = time.monotonic()
    if not await _async_return(hass, entry, tv_id, going_to_standby) or not going_to_standby:
        return
    hass.bus.async_fire(EVENT_RETURNED_TO_ART, {
        "tv_id": tv_id,
        "name": (get_tv_config(entry, tv_id) or {}).get("name", tv_id),
        "seconds": round(time.monotonic() - started, 1),  # since the TV announced standby
    })


async def _async_return(
    hass: HomeAssistant, entry: ConfigEntry, tv_id: str, going_to_standby: bool
) -> bool:
    """Returns True if the TV ended up in art mode.

    going_to_standby: the TV has only announced standby, so wait for its screen to go off
    first.  If an attempt is already running, this waits for that one instead.
    """
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    returning = data.setdefault("art_mode_return", {})
    running = returning.get(tv_id)
    if running is not None:
        _LOGGER.debug("Already returning %s to art mode", tv_id)
        await running.wait()
        return data.get("art_mode_returned", {}).get(tv_id, False)

    # Silent shuffles wait for this event (see async_wait_for_art_mode_return): they use
    # the same connection, and the wake sequence is a race against CEC.
    done = returning[tv_id] = asyncio.Event()
    results = data.setdefault("art_mode_returned", {})  # for those waiting on this attempt
    results[tv_id] = False
    return_log = None
    try:
        tv_config = get_tv_config(entry, tv_id) or {}
        tv_name = tv_config.get("name", tv_id)
        tv_ip = tv_config.get("ip")
        if not tv_ip:
            _LOGGER.error("Cannot switch %s to art mode: missing IP address in config", tv_name)
            return False
        if going_to_standby:
            recorder, return_log = data.get("screen_off_recorder"), data.get("return_log")
            if return_log:
                viewing = recorder.ended_viewing(tv_id, _SCREEN_OFF_MAX_WAIT) if recorder else None
                return_log.start(tv_id, tv_name, viewing)
        if client := data.get("art_clients", {}).get(tv_id):
            await client.stop_sleep_upload()
        if going_to_standby and not await _async_screen_went_off(tv_ip):
            _LOGGER.info("%s announced standby but its screen stayed on; leaving it", tv_name)
            return False
        results[tv_id] = await _async_switch_to_art_mode(hass, entry, tv_id, tv_name, tv_ip, tv_config.get("mac"))
        return results[tv_id]
    finally:
        if return_log:
            entry.async_create_background_task(
                hass, return_log.async_finish(tv_id, results[tv_id]), f"frame_art_return_log_{tv_id}"
            )
        done.set()
        if returning.get(tv_id) is done:
            returning.pop(tv_id)


async def _async_screen_went_off(tv_ip: str) -> bool:
    """Wait for the screen to go off.  KEY_POWER before that could cancel the power-off."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SCREEN_OFF_MAX_WAIT
    while loop.time() < deadline:
        _, screen_is_on = await check_rest_state(tv_ip, timeout=2)
        if not screen_is_on:
            return True
        await asyncio.sleep(_SCREEN_OFF_POLL)
    return False


async def _async_switch_to_art_mode(
    hass: HomeAssistant, entry: ConfigEntry, tv_id: str, tv_name: str, tv_ip: str, tv_mac: str | None
) -> bool:
    try:
        data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        client = data.get("art_clients", {}).get(tv_id)
        if client is None:
            raise FrameArtError(f"No art client for {tv_name}")

        # Check if screen is on before connecting.  When the TV is in "screen
        # off, art mode standby" (e.g. turned off by Apple TV CEC), the art
        # WebSocket is still reachable and set_artmode("on") is a no-op — the
        # screen stays dark.  We must wake it first via WoL.
        network_awake, screen_is_on = await check_rest_state(tv_ip, timeout=3)
        if not screen_is_on:
            if not network_awake:
                # TV is in deep sleep — need WoL to wake the network first.
                if not tv_mac:
                    raise FrameArtError(
                        f"{tv_name} is in deep sleep and no MAC address configured for Wake-on-LAN"
                    )
                _LOGGER.info(f"{tv_name} in deep sleep, sending Wake-on-LAN...")
                await tv_on(tv_ip, tv_mac, client=client)
                _LOGGER.info(f"{tv_name} WoL sent, waiting for TV to boot (up to 60s)...")
            else:
                # TV is in light standby (screen off, network already up).
                # DO NOT send WoL — a WoL packet to a network-awake TV acts as
                # the second packet of the two-packet sequence and can put the
                # TV into a broken state for 2+ minutes.
                _LOGGER.info(f"{tv_name} screen off, network up — waking into art mode...")
                return_log = data.get("return_log")
                note = partial(return_log.note, tv_id) if return_log else lambda what: None
                ok = await wake_into_art_mode(tv_ip, client, note)
                if ok:
                    _LOGGER.info(f"{tv_name} in art mode after wake sequence")
                    log_activity(hass, entry.entry_id, tv_id, "screen_on", "Art Mode")
                    return True
                # wake_into_art_mode() failed or timed out — fall through to retry loop

            # Retry ensure_connected + set_art_mode until TV responds (up to 60s).
            # Covers both: post-WoL boot delay, and post-KEY_POWER mode transition.
            deadline = asyncio.get_event_loop().time() + 60
            last_err = None
            while asyncio.get_event_loop().time() < deadline:
                try:
                    await client.ensure_connected(timeout=8)
                    await set_art_mode(client)
                    _LOGGER.info(f"Switched {tv_name} to art mode")
                    log_activity(
                        hass, entry.entry_id, tv_id,
                        "screen_on",
                        "Art Mode",
                    )
                    return True
                except Exception as err:
                    last_err = err
                    _LOGGER.debug(f"{tv_name} not ready yet ({err}), retrying...")
                    await asyncio.sleep(4)

            raise FrameArtError(
                f"{tv_name} did not respond within 60s: {last_err}"
            )

        # TV screen was already on — just connect and switch to art mode
        try:
            await client.ensure_connected(timeout=8)
        except Exception as conn_err:
            raise FrameArtError(f"Could not connect to art channel on {tv_name}: {conn_err}") from conn_err

        await set_art_mode(client)
        _LOGGER.info(f"Switched {tv_name} to art mode")
        log_activity(
            hass, entry.entry_id, tv_id,
            "screen_on",
            "Art Mode",
        )
        return True
    except FrameArtError as err:
        _LOGGER.error(f"Failed to switch {tv_name} to art mode: {err}")
        return False
