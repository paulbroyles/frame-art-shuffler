"""Bring a TV back to art mode: the Art Mode button, and after a CEC power-off.

One attempt per TV runs at a time.  KEY_POWER is a toggle, so two attempts at once (say
the TV's own announcement and an automation pressing the button) could turn it off again.
"""

from __future__ import annotations

import asyncio
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .activity import log_activity
from .config_entry import get_tv_config
from .const import DOMAIN
from .frame_tv import FrameArtError, check_rest_state, set_art_mode, tv_on, wake_into_art_mode

_LOGGER = logging.getLogger(__name__)

_SCREEN_OFF_POLL = 0.3       # seconds
_SCREEN_OFF_MAX_WAIT = 15.0  # seconds


async def async_return_to_art_mode(
    hass: HomeAssistant, entry: ConfigEntry, tv_id: str, *, going_to_standby: bool = False
) -> None:
    """Switch the TV to art mode, waking it if needed.

    going_to_standby: the TV has only announced standby, so wait for its screen to go off
    first.  If an attempt is already running, this waits for that one instead.
    """
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    returning = data.setdefault("art_mode_return", {})
    running = returning.get(tv_id)
    if running is not None:
        _LOGGER.debug("Already returning %s to art mode", tv_id)
        await running.wait()
        return

    # Silent shuffles wait for this event (see async_wait_for_art_mode_return): they use
    # the same connection, and the wake sequence is a race against CEC.
    done = returning[tv_id] = asyncio.Event()
    try:
        tv_config = get_tv_config(entry, tv_id) or {}
        tv_name = tv_config.get("name", tv_id)
        tv_ip = tv_config.get("ip")
        if not tv_ip:
            _LOGGER.error("Cannot switch %s to art mode: missing IP address in config", tv_name)
            return
        if going_to_standby and not await _async_screen_went_off(tv_ip):
            _LOGGER.info("%s announced standby but its screen stayed on; leaving it", tv_name)
            return
        await _async_switch_to_art_mode(hass, entry, tv_id, tv_name, tv_ip, tv_config.get("mac"))
    finally:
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
) -> None:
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
                ok = await wake_into_art_mode(tv_ip, client)
                if ok:
                    _LOGGER.info(f"{tv_name} in art mode after wake sequence")
                    log_activity(hass, entry.entry_id, tv_id, "screen_on", "Art Mode")
                    return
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
                    return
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
    except FrameArtError as err:
        _LOGGER.error(f"Failed to switch {tv_name} to art mode: {err}")
