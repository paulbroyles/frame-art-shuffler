"""Helper utilities for interacting with Samsung Frame TVs.

This module provides art-focused functions for Frame TV control:
- set_art_on_tv_deleteothers: Upload and select artwork, manage gallery
- upload_to_tv_only: Upload artwork without selecting (pre-upload pipeline)
- select_and_cleanup: Select a pre-uploaded image and clean up old ones
- set_tv_brightness: Adjust art mode brightness (1-10, or 50 for max)
- is_art_mode_enabled: Check if TV is in art mode (screen may be on/off)
- is_screen_on: Check if screen is actually displaying content
- tv_on/tv_off: Screen power control (stays in art mode)
- set_art_mode: Switch TV to art mode (from TV mode or other state)

Power commands use the same KEY_POWER hold behavior as the Samsung Smart TV
integration to turn the screen off while maintaining art mode.

All TV operations use the async samsungframetv library and are native async.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import socket
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import aiohttp

# VENDORING NOTE:
# We import a local vendored copy of samsungframetv (v4.4.0, the successor to
# samsungtvws) to avoid conflicts with Home Assistant's built-in samsungtvws.
# Upstream: https://github.com/NickWaterton/samsung-tv-ws-api — see docs/VENDORING.md
# for the local patches carried on top of it.
try:
    from .samsungframetv import art_commands
    from .samsungframetv.async_art import SamsungTVAsyncArt
    from .samsungframetv.async_connection import SamsungTVWSAsyncConnection
    from .samsungframetv.async_remote import SamsungTVWSAsyncRemote
    from .samsungframetv.async_rest import SamsungTVAsyncRest
    from .samsungframetv.remote import SendRemoteKey
    from .samsungframetv.exceptions import SamsungTVError, UnauthorizedError
except ImportError:
    from samsungframetv import art_commands
    from samsungframetv.async_art import SamsungTVAsyncArt
    from samsungframetv.async_connection import SamsungTVWSAsyncConnection
    from samsungframetv.async_remote import SamsungTVWSAsyncRemote
    from samsungframetv.async_rest import SamsungTVAsyncRest
    from samsungframetv.remote import SendRemoteKey
    from samsungframetv.exceptions import SamsungTVError, UnauthorizedError

from .const import DEFAULT_PORT, DEFAULT_TIMEOUT

_LOGGER = logging.getLogger(__name__)

TOKEN_DIR = Path(__file__).resolve().parent / "tokens"

_ART_MODE_ON = "on"
_UPLOAD_RETRIES = 3
_UPLOAD_RETRY_DELAY = 2

# Poll-based verification ceilings (replace old fixed sleeps).
# Ceilings match the original fixed delays so worst case is unchanged;
# polls return early when the TV responds quickly.
# Upload settle poll removed — upload() already awaits image_added WebSocket
# confirmation, so the content_id is reliably available immediately.
_ART_MODE_MAX_WAIT = 6         # was 6s in _ensure_art_mode, 3s in set_art_mode
_DISPLAY_VERIFY_MAX_WAIT = 8   # was _POST_DISPLAY_VERIFY_DELAY = 8
# Delete settle poll removed — delete_list() already awaits WebSocket
# confirmation, and nothing downstream depends on the gallery state.
_POLL_INTERVAL = 0.5

# Placeholder matte used during upload to enable matte support.
# The actual desired matte is applied via change_matte() after upload.
# This workaround avoids Samsung firmware bug causing Error 40000.
# See docs/MATTE_BEHAVIOR.md for details.
_MATTE_PLACEHOLDER = "flexible_warm"
_DISPLAY_RETRY_DELAYS = (0, 2, 5)
_BRIGHTNESS_VERIFY_DELAY = 1
_VALID_BRIGHTNESS = set(range(1, 11)) | {50}
_WARN_FILE_MB = 10
_LARGE_FILE_MB = 15
_MAX_UPLOAD_BYTES = 20 * 1024 * 1024
_POWER_COMMAND_RETRIES = 4
_POWER_RETRY_DELAY = 2
_POWER_COMMAND_TIMEOUT = 8
_SCREEN_CHECK_TIMEOUT = 6
_WOL_NETWORK_POLL_TIMEOUT = 15  # seconds to poll REST after 1st WoL before sending 2nd
_WOL_SCREEN_POLL_TIMEOUT = 8    # seconds to poll REST for screen-on after 2nd WoL
_WOL_BROADCAST_IP = "255.255.255.255"
_WOL_BROADCAST_PORT = 9

# Deep-sleep detection during upload: poll REST every N seconds; if it goes
# dark for M consecutive checks the TV entered deep sleep — abort immediately.
_DEEP_SLEEP_POLL_SECS = 8
_DEEP_SLEEP_FAIL_THRESHOLD = 2

# Use a dedicated directory for integration data to keep /config clean
# This matches the structure we want for tokens as well
DATA_DIR = Path("/config/frame_art_shuffler")
PROGRESS_LOG_FILE = DATA_DIR / "upload.log"


def _write_progress(msg: str) -> None:
    """Append one line to the progress file. Blocking; never call from the event loop."""
    try:
        # Ensure directory exists
        if not PROGRESS_LOG_FILE.parent.exists():
            # Only try to create if we are in a writable environment like /config
            if str(PROGRESS_LOG_FILE).startswith("/config"):
                PROGRESS_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

        # Only write if parent dir exists
        if PROGRESS_LOG_FILE.parent.exists():
            timestamp = datetime.now().strftime("%H:%M:%S")
            with open(PROGRESS_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(f"[{timestamp}] {msg}\n")
    except Exception:
        pass


def _truncate_progress() -> None:
    """Empty the progress file. Blocking; never call from the event loop."""
    try:
        if PROGRESS_LOG_FILE.parent.exists():
            with open(PROGRESS_LOG_FILE, "w", encoding="utf-8") as f:
                f.write("")
    except Exception:
        pass


def _offload(fn, *args) -> None:
    """Run blocking file I/O off the event loop when one is running.

    _log_progress/_clear_progress are called from async code paths (e.g.
    set_art_on_tv_deleteothers), and synchronous file writes there trip Home
    Assistant's blocking-call detector. Both helpers swallow their own
    exceptions, so the executor future is intentionally not awaited.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        fn(*args)
    else:
        loop.run_in_executor(None, fn, *args)


def _log_progress(msg: str) -> None:
    """Log message to the shared progress file."""
    _LOGGER.info(msg)
    _offload(_write_progress, msg)


def _clear_progress() -> None:
    """Clear the progress log file."""
    _offload(_truncate_progress)


class FrameArtError(Exception):
    """Base error raised by the Frame TV helper."""


class FrameArtConnectionError(FrameArtError):
    """Raised when the TV can't be reached."""


class FrameArtUploadError(FrameArtError):
    """Raised when an upload or art operation fails."""


class FrameArtDeepSleepError(FrameArtUploadError):
    """Raised when the TV is, or goes, into deep sleep during a silent operation.

    Raised mid-upload when REST goes dark, and up front when a silent (screen_on=False)
    operation finds the TV asleep — silent operations never send Wake-on-LAN, because
    any magic packet lights the screen. Retrying immediately is pointless; the caller
    should wait for the screen to come on.
    """


def set_token_directory(path: Path) -> None:
    """Override the token storage directory used by SamsungTVWS."""

    global TOKEN_DIR  # noqa: PLW0603 - module-level configuration mutation is intentional
    TOKEN_DIR = path
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    _LOGGER.info("Token directory set to: %s", TOKEN_DIR)


class _TokenOffLoop:
    """Keeps token file I/O off the event loop (HA flags blocking open() calls).

    samsungframetv reads the token file with plain open() on every connection.  Here
    load_token() reads it in an executor beforehand and it is then served from memory.
    """

    _cached_token: Optional[str] = None
    _token_loaded = False
    _token_write: Optional[asyncio.Future] = None

    async def load_token(self) -> None:
        """Read the token file in an executor so _get_token() needn't touch disk."""
        loop = asyncio.get_running_loop()
        self._cached_token = await loop.run_in_executor(None, super()._get_token)
        self._token_loaded = True

    def _get_token(self) -> Optional[str]:
        if self._token_loaded:
            return self._cached_token
        return super()._get_token()

    def _set_token(self, token: str) -> None:
        self._cached_token = token
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            super()._set_token(token)
            return
        self._token_write = loop.run_in_executor(None, super()._set_token, token)


class _Remote(_TokenOffLoop, SamsungTVWSAsyncRemote):
    """Remote control channel.  Its token file is read before, and saved during, open()."""

    async def open(self):
        if not self.is_alive():
            await self.load_token()
        connection = await super().open()
        if self._token_write is not None:  # _ensure_token()'s caller reads the file next
            write, self._token_write = self._token_write, None
            await write
        return connection


class _FrameArtClient(_TokenOffLoop, SamsungTVAsyncArt):
    """Art client that treats a missing answer to select/delete as a failure.

    samsungframetv sends select_image and delete_image_list as "no_reply" requests
    (some older TVs never answer them) and returns None on timeout.  Our Frames do
    answer, so no answer means the command may not have happened; raise, as the
    pre-4.x vendored copy did, so callers don't record a success (_last_art_ok) or
    report a shuffle that never reached the TV.
    """

    async def select_image(self, content_id, category=None, show=True):
        reply = await self._run(art_commands.select_image(content_id, category, show))
        return self._check_reply(reply)

    async def delete_list(self, content_ids):
        reply = await self._run(art_commands.delete_list(content_ids))
        return self._check_reply(reply)

    # -- one connection, always listened to ----------------------------------------
    # Several tasks share this client (the screen poll, artwork checks, shuffles).  In
    # samsungframetv, two of them reconnecting at once can leave a connection open with
    # nothing listening on it, so every request times out as if the TV were not answering.

    _listening_on: Any = None  # the connection the receive loop belongs to

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._listen_lock = asyncio.Lock()

    def is_listening(self) -> bool:
        """True when the current connection is open and its replies are being read."""
        return (
            self.is_alive()
            and self._recv_loop is not None
            and not self._recv_loop.done()
            and self._listening_on is self.connection
        )

    async def _connect_and_listen(self) -> bool:
        """Open the connection if needed and listen to it.  False if already listening."""
        async with self._listen_lock:
            if self.is_listening():
                return False
            self._recv_loop = None  # finished, or reading a connection we no longer use
            if not self.is_alive():
                await self.open()
            await SamsungTVWSAsyncConnection.start_listening(self, self.process_event)
            self._listening_on = self.connection
            return True

    async def start_listening(self) -> bool:
        if not await self._connect_and_listen():
            return False
        with contextlib.suppress(SamsungTVError, AssertionError):
            await self.get_artmode()
        return True

    async def _reconnect(self) -> None:
        """The connection dropped while sending: replace it, unless another task already has."""
        if not self.is_listening():
            self._closing_internally = True
            try:
                with contextlib.suppress(Exception):
                    await self.close()
            finally:
                self._closing_internally = False
        await self._connect_and_listen()

    # samsungframetv reads local images with plain open(): read them in an executor
    # and upload the bytes.

    async def upload(self, file, *args, **kwargs):
        if isinstance(file, str) and "://" not in file:
            path = Path(file)
            data = await asyncio.get_running_loop().run_in_executor(None, path.read_bytes)
            kwargs.setdefault("file_type", path.suffix[1:] or "png")
            return await super().upload(data, *args, **kwargs)
        return await super().upload(file, *args, **kwargs)


async def _ensure_token(ip: str, timeout: Optional[float] = None) -> None:
    """Ensure a token file exists by performing a handshake via the remote control channel.

    The art channel WebSocket does not support the initial pairing handshake; only the
    remote control channel does. If the token file is missing, this function opens and
    immediately closes a remote control connection to trigger the TV's "Allow connection?"
    prompt and save the resulting token.
    """
    token_path = _token_path(ip)
    if token_path.exists():
        return
    _LOGGER.info(
        "No token found for %s at %s, attempting handshake via remote control channel...",
        ip, token_path,
    )
    try:
        remote = _Remote(
            host=ip,
            port=DEFAULT_PORT,
            timeout=timeout or DEFAULT_TIMEOUT,
            token_file=str(token_path),
            name="FrameArtShuffler",
        )
        await remote.open()
        await remote.close()
        _LOGGER.info("Handshake successful, token saved to %s.", token_path)
    except Exception as err:
        _LOGGER.warning("Handshake attempt failed: %s", err)
        # Continue anyway — art channel open will fail with a clear error if token is truly needed


class TVConnectionManager:
    """Manages a persistent WebSocket connection to one Samsung Frame TV art channel.

    The connection is opened lazily on first use (ensure_connected()) and reused
    across all art operations. If the connection drops (TV enters deep sleep or reboots),
    start_listening() inside _send_art_request() reconnects automatically for subsequent
    operations. Call ensure_connected() explicitly before operations that need a confirmed
    live connection (e.g., at the start of an upload or after a WoL wake).
    """

    # Skip the art-channel probe in ensure_connected if the last successful
    # art operation was within this window.  Avoids a redundant get_artmode()
    # round-trip (~1-2 s) on the fast-path shuffle where the pre-upload just
    # used the connection moments earlier.
    _PROBE_SKIP_WINDOW = 60  # seconds

    def __init__(self, ip: str) -> None:
        self.ip = ip
        self._art = _FrameArtClient(
            host=ip,
            port=DEFAULT_PORT,
            timeout=DEFAULT_TIMEOUT,
            token_file=str(_token_path(ip)),
            name="FrameArtShuffler",
        )
        self._lock = asyncio.Lock()
        self._last_art_ok: float = 0  # monotonic timestamp of last successful art op
        self._stale_since: Optional[float] = None  # monotonic timestamp when stale channel first detected
        self._sleep_upload: Optional[asyncio.Task] = None  # see upload_before_sleep()
        self._on_stale_onset: Optional[callable] = None  # called once when staleness is first detected

    def __repr__(self) -> str:
        return f"TV({self.ip})"

    @property
    def art(self) -> SamsungTVAsyncArt:
        return self._art

    def stale_duration(self) -> float:
        """Return seconds since the art channel was first detected stale, or 0.0 if healthy."""
        if self._stale_since is None:
            return 0.0
        return asyncio.get_event_loop().time() - self._stale_since

    async def ensure_connected(self, timeout: Optional[float] = None) -> None:
        """Open the art channel connection if not already alive.

        When timeout is provided it overrides the connection open_timeout for this
        single attempt only (e.g. 4 s for a fast-fail connectivity check). The
        original timeout is restored afterward.

        Handles stale connections automatically. Samsung's WebSocket SERVER responds
        to ping/pong at the transport layer independently of the art APPLICATION that
        processes art_app_request commands. After a firmware-managed power transition
        (typically overnight), the art app can reset while the WebSocket transport
        remains alive. is_alive() returns True, pings succeed, but art requests time
        out. This method probes the art channel on every call when the connection
        appears alive, and reconnects transparently if the probe fails.

        See docs/STALE_ART_CHANNEL.md for full analysis and community issue references.
        """
        # If the recv loop has stopped without a proper close, the connection is stale.
        # This covers: (a) TV sent a Close frame (art app closed WebSocket) without us
        # calling async_close(), and (b) recv loop Task crashed with an exception (e.g.
        # KeyError in process_event from unexpected TV firmware event format).
        recv_loop = self._art._recv_loop
        recv_loop_dead = recv_loop is None or (recv_loop.done() and not recv_loop.cancelled())
        if self._art.is_alive() and recv_loop_dead:
            _LOGGER.debug("Art recv loop stopped for %s; closing stale connection", self)
            await self.async_close()

        # Probe the art channel whenever the connection appears alive.
        # A healthy connection responds in well under 100 ms; a stale one times out
        # after 2 s, triggering a reconnect below.
        # Skip the probe if we had a successful art operation very recently (e.g.
        # pre-upload just finished) — the connection is known-good.
        if self._art.is_alive():
            now = asyncio.get_event_loop().time()
            # The library closes its connection when it pauses art requests, so a pause
            # while connected was begun by a request on an earlier connection, one that
            # timed out after this one opened (a TV falling asleep and soon woken).  It
            # would fail every request on this one for up to 4 min: check it instead.
            paused_by_old = not self._art.art_service_available
            if paused_by_old:
                _LOGGER.debug("Art requests paused for %s by an earlier connection; checking this one", self)
                self._art.reset_art_service()
            elif now - self._last_art_ok < self._PROBE_SKIP_WINDOW:
                _LOGGER.debug("Art probe skipped for %s (last ok %.1fs ago)", self, now - self._last_art_ok)
                return
            probed = self._art.connection
            try:
                await asyncio.wait_for(self._art.get_artmode(), timeout=2.0)
                self._last_art_ok = now
                self._stale_since = None  # channel is healthy
                return  # Art channel is healthy
            except Exception:
                _LOGGER.debug(
                    "Art channel probe failed for %s; connection is stale — reconnecting",
                    self,
                )
                if self._stale_since is None:
                    self._stale_since = now
                    if self._on_stale_onset is not None:
                        try:
                            self._on_stale_onset()
                        except Exception:  # pylint: disable=broad-except
                            pass
                # Another task may have reconnected meanwhile; don't close its connection.
                if self._art.connection is probed:
                    await self.async_close()

        async with self._lock:
            if self._art.is_alive():
                return
            await _ensure_token(self.ip)
            # We decide staleness ourselves (probe above); a fresh connection gets a
            # clean slate rather than the library's fail-fast cooldown from earlier
            # timeouts on the old one.
            self._art.reset_art_service()
            await self._art.load_token()
            original_timeout = self._art.timeout
            if timeout is not None:
                self._art.timeout = timeout
            try:
                # start_listening() opens the connection and starts the receive loop.
                # It becomes a no-op when the connection is already alive.
                await self._art.start_listening()
            finally:
                if timeout is not None:
                    self._art.timeout = original_timeout

    def set_artwork_change_callback(self, callback) -> None:
        """Register an async callback for art_mode_changed and wakeup events.

        The callback receives (event, response) and is invoked by the existing
        WebSocket receive loop — no extra connection is needed. Pass None to
        unregister. Useful for detecting externally-changed artwork.
        """
        self._art.set_callback("art_mode_changed", callback)
        self._art.set_callback("wakeup", callback)

    async def stop_sleep_upload(self) -> None:
        """Stop an upload_before_sleep() in progress: something else needs the connection."""
        if self._sleep_upload is not None:
            _LOGGER.info("Stopping the upload to %s: the connection is needed", self)
            self._sleep_upload.cancel()
            await asyncio.wait({self._sleep_upload}, timeout=3)

    def set_standby_callback(self, callback) -> None:
        """Register an async callback for the TV announcing that it is going to standby.

        Arrives several seconds before the screen poll notices.  Pass None to unregister.
        """
        self._art.set_callback("go_to_standby", callback)

    def set_wakeup_callback(self, callback) -> None:
        """Register an async callback for the wakeup event only.

        Unlike set_artwork_change_callback, this does not touch the
        art_mode_changed callback — safe to use without disturbing other
        registered callbacks.  Pass None to unregister.
        """
        self._art.set_callback("wakeup", callback)

    async def async_close(self) -> None:
        """Close the persistent connection."""
        try:
            await self._art.close()
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("Error closing art client for %s: %s", self, err)

    async def recover_art_channel(self, mac_address: Optional[str] = None) -> bool:
        """Recover a stale art channel by power-cycling the TV screen.

        Sends KEY_POWER via the remote WebSocket (port 8002, unaffected by the broken
        art channel) to put the TV into standby, then wakes it back into art mode via
        wake_into_art_mode() which handles CEC interference from Apple TV or other devices.

        Returns True if the art channel is healthy and in art mode afterward, False otherwise.
        The caller should stamp a cooldown timestamp regardless of the return value.
        """
        ip = self.ip
        _LOGGER.info("Art channel recovery: starting power-cycle for %s", ip)

        # 1. Check PowerState — determines whether we need to turn the TV off first.
        info = await _rest_device_info(ip, timeout=5.0)
        power_state = (info or {}).get("device", {}).get("PowerState", "")

        if power_state == "standby":
            # Already off (screen-off / art mode standby). Room is unoccupied — wake
            # directly into art mode without a turn-off step.
            _LOGGER.info(
                "Art channel recovery: %s is in standby — waking directly into art mode", ip
            )
        elif power_state == "on":
            # 2. Screen is on — send KEY_POWER to enter standby first, then wake back.
            try:
                await _remote_click(ip, "KEY_POWER")
                _LOGGER.info("Art channel recovery: KEY_POWER sent to %s — waiting for standby", ip)
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("Art channel recovery: failed to send KEY_POWER to %s: %s", ip, err)
                return False

            deadline = asyncio.get_event_loop().time() + 30
            in_standby = False
            while asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(2)
                info = await _rest_device_info(ip, timeout=3.0)
                power = (info or {}).get("device", {}).get("PowerState", "")
                if power == "standby":
                    in_standby = True
                    _LOGGER.info("Art channel recovery: %s entered standby", ip)
                    break

            if not in_standby:
                _LOGGER.warning(
                    "Art channel recovery: %s did not enter standby within 30s — aborting", ip
                )
                return False
        else:
            # Unreachable / deep sleep — cannot recover.
            _LOGGER.warning(
                "Art channel recovery: %s PowerState is '%s' — aborting", ip, power_state
            )
            return False

        # 3. Drop the stale WebSocket, then wake back into art mode.
        # wake_into_art_mode() handles CEC interference: if the TV comes up in TV/HDMI
        # mode instead of art mode, it keeps asking for art mode until the TV takes it.
        await self.async_close()
        ok = await wake_into_art_mode(ip, self)
        if not ok:
            _LOGGER.warning("Art channel recovery: failed to wake %s into art mode", ip)
            return False

        if self._stale_since is not None:
            _LOGGER.warning(
                "Art channel recovery: probe still failing for %s after power-cycle", ip
            )
            return False

        _LOGGER.info("Art channel recovery: %s fully recovered", ip)
        return True


async def _rest_device_info(ip: str, timeout: float) -> Optional[dict]:
    """Fetch TV device info via async REST API. Returns None on any failure."""
    try:
        async with aiohttp.ClientSession() as session:
            rest_api = SamsungTVAsyncRest(
                host=ip, port=DEFAULT_PORT, session=session, timeout=timeout
            )
            return await rest_api.rest_device_info()
    except Exception as err:
        _LOGGER.debug("REST device info failed for %s: %s", ip, err)
        return None


async def _tcp_reachable(ip: str, port: int = DEFAULT_PORT, timeout: float = 1.5) -> bool:
    """Quick TCP reachability check without a full HTTP request.

    Used as a fallback when the REST API fails unexpectedly — if TCP connects,
    the TV's network interface is up, so it is not in deep sleep.
    """
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port), timeout=timeout
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True
    except Exception:
        return False


async def get_tv_model_year(ip: str) -> Optional[int]:
    """Return the TV model year as a 2-digit int (e.g. 24 for 2024) from the REST API.

    Replicates the logic of SamsungTVRest.get_model_year() from the vendored samsungframetv
    library using our async REST helper. The sync-only library version can't be called
    directly from async code without an executor; if samsungframetv adds an async equivalent
    this function can be removed in favour of that.

    The 'device.model' field is a board/firmware identifier like '23_KANTSU2E_FTV_OS80'
    where the 2-digit prefix is the model year. Returns None if the TV is unreachable or
    the model string is unexpected.
    """
    data = await _rest_device_info(ip, timeout=5.0)
    if not data:
        return None
    model = data.get("device", {}).get("model", "")
    try:
        return int(model.split("_")[0])
    except (ValueError, IndexError):
        return None


async def _ensure_tv_reachable(
    client: TVConnectionManager,
    *,
    mac_address: Optional[str] = None,
    screen_on: bool = True,
    pre_network_awake: bool = False,
    connect_timeout: float = 4,
) -> None:
    """Ensure TV is reachable, using WoL only when the screen may be lit.

    Tries a fast connectivity check first. If the TV is unreachable:
    - screen_on=True: wake it with tv_on (needs mac_address); the screen lights.
    - screen_on=False: never send WoL. One magic packet lights a sleeping Frame's
      screen (measured on our TV, see docs/POWER_COMMAND_RELIABILITY.md), so there is
      no silent wake. If REST said the network was awake (pre_network_awake), return
      and let the caller retry the connection; otherwise raise FrameArtDeepSleepError.

    Raises FrameArtConnectionError if the TV cannot be reached.
    """
    ip = client.ip
    try:
        await client.ensure_connected(timeout=connect_timeout)
        return
    except Exception:
        pass

    if not screen_on:
        if pre_network_awake:
            _LOGGER.debug(
                "_ensure_tv_reachable: network awake for %s, retrying without WoL", ip,
            )
            return
        _LOGGER.info(
            "_ensure_tv_reachable: %s is asleep — not waking it for a silent operation", ip,
        )
        raise FrameArtDeepSleepError(
            f"TV {ip} is asleep; silent operations do not wake it"
        )

    if not mac_address:
        raise FrameArtConnectionError(
            f"TV {ip} is unreachable and no MAC address provided for WoL"
        )
    await tv_on(ip, mac_address, client=client)
    await client.ensure_connected()


async def _upload_detecting_deep_sleep(art, file_path: str, matte: str, ip: str, timeout: int = 120):
    """Run art.upload(), aborting immediately if the TV enters deep sleep.

    Polls REST every _DEEP_SLEEP_POLL_SECS seconds while the upload runs.
    If REST (and TCP) go dark for _DEEP_SLEEP_FAIL_THRESHOLD consecutive checks,
    the TV entered deep sleep — cancels the upload and raises FrameArtDeepSleepError
    instead of waiting for the full upload timeout.

    Returns the content_id on success; propagates art.upload() exceptions on failure.
    """
    upload_task = asyncio.create_task(
        art.upload(str(file_path), matte=matte, portrait_matte=matte, timeout=timeout)
    )

    consecutive_dark = 0
    while True:
        try:
            # Wait up to _DEEP_SLEEP_POLL_SECS for the upload to finish.
            # asyncio.shield() keeps the task running if wait_for times out.
            return await asyncio.wait_for(asyncio.shield(upload_task), timeout=_DEEP_SLEEP_POLL_SECS)
        except asyncio.TimeoutError:
            pass  # still running — fall through to REST probe
        except asyncio.CancelledError:
            upload_task.cancel()
            raise
        except Exception:
            raise  # real upload error — propagate as-is

        # Upload still in progress — check whether the TV is still reachable.
        network_awake, _ = await _check_rest_state(ip, timeout=3.0)
        if network_awake:
            consecutive_dark = 0
        else:
            consecutive_dark += 1
            _LOGGER.debug(
                "REST/TCP dark during upload for %s (%s/%s consecutive)",
                ip, consecutive_dark, _DEEP_SLEEP_FAIL_THRESHOLD,
            )
            if consecutive_dark >= _DEEP_SLEEP_FAIL_THRESHOLD:
                _LOGGER.warning(
                    "TV %s entered deep sleep during upload — aborting (REST dark for %ss)",
                    ip, consecutive_dark * _DEEP_SLEEP_POLL_SECS,
                )
                upload_task.cancel()
                try:
                    await upload_task
                except (asyncio.CancelledError, Exception):
                    pass
                raise FrameArtDeepSleepError(
                    f"TV {ip} entered deep sleep mid-upload; "
                    "retry after TV wakes (WoL or user power-on)"
                )


async def set_art_on_tv_deleteothers(
    client: TVConnectionManager,
    artpath: str,
    *,
    mac_address: Optional[str] = None,
    delete_others: bool = False,
    ensure_art_mode: bool = True,
    screen_on: bool = True,
    matte: Optional[str] = None,
    photo_filter: Optional[str] = None,
    brightness: Optional[int] = None,
    debug: bool = False,
) -> str:
    """Upload art to the Frame TV, mirror test script behaviour, and return content_id.

    When screen_on=False the TV screen is left off throughout the operation:
    - No Wake-on-LAN is sent. A TV in deep sleep raises FrameArtDeepSleepError,
      because any magic packet lights the screen.
    - Art mode is not forced on (skips KEY_POWER toggle to avoid waking screen).
    - The uploaded image is selected with show=False so it becomes the active art
      for the next time the screen turns on, without activating the display now.
    """

    ip = client.ip
    _op_start = asyncio.get_event_loop().time()

    _clear_progress()
    _log_progress(f"Starting process for {ip}...")

    file_path = Path(artpath).expanduser().resolve()
    if not file_path.exists():
        raise FrameArtUploadError(f"Art file not found: {file_path}")

    file_size = file_path.stat().st_size
    _log_file_details(file_path, file_size)

    if file_size > _MAX_UPLOAD_BYTES:
        size_mb = file_size / (1024 * 1024)
        raise FrameArtUploadError(
            f"Art file {file_path.name} is {size_mb:.2f} MB; maximum supported size is 5.00 MB"
        )

    # For screen_on=False (silent shuffle): check REST state BEFORE any WebSocket activity.
    # This gives us two pieces of information:
    # 1. pre_network_awake: is the TV's network interface already up? If not, the TV is
    #    in deep sleep and a silent operation gives up rather than waking it.
    # 2. pre_screen_on: was the screen physically on before the upload started?
    #    Used at display time to decide whether to show the art (screen was on) or
    #    stage it silently for the next screen wake (screen was off).
    pre_network_awake = False
    pre_screen_on = False
    if not screen_on:
        pre_network_awake, pre_screen_on = await _check_rest_state(ip)
        if pre_screen_on:
            _log_progress(f"Pre-upload: screen is on, network awake")
        elif pre_network_awake:
            _log_progress(f"Pre-upload: network awake, screen is off")
        else:
            _log_progress(f"Pre-upload: TV is in deep sleep")

    # Fail fast: Check if TV is reachable with a short timeout before starting the heavy upload process.
    # This prevents the UI from hanging for minutes if the TV is off.
    # Skip this check when no token exists yet: the 4-second timeout is far too short for the user
    # to see and accept the TV's "Allow connection?" permission prompt.  The upload session below
    # uses a 120-second timeout which gives enough time for first-time pairing to complete.
    token_exists = _token_path(ip).exists()
    if token_exists:
        try:
            _log_progress(f"Checking connectivity to {ip}...")
            # Use a short timeout for the fast-fail connectivity check.
            # ensure_connected() probes the art channel internally and reconnects
            # automatically if the connection is stale (see docs/STALE_ART_CHANNEL.md).
            await client.ensure_connected(timeout=4)
        except UnauthorizedError as err:
            # TV is reachable but rejecting the stored token. WoL is not relevant here.
            # Clear the stale token so the next attempt can trigger a fresh pairing prompt.
            token_path = _token_path(ip)
            if token_path.exists():
                token_path.unlink()
                _log_progress(f"Token rejected by TV — stale token deleted. Please retry to re-pair.")
            else:
                _log_progress(f"Token rejected by TV — please retry to trigger a new pairing prompt.")
            _log_progress(f"***** CONNECTION FAILED *****")
            raise FrameArtConnectionError(
                f"TV {ip} rejected the saved token (ms.channel.unauthorized). "
                f"The stale token has been deleted — please try again to re-pair."
            ) from err
        except Exception as err:
            if not screen_on:
                # Silent operation: never wake the TV, since any magic packet lights
                # the screen. If REST said the network is up, let the upload loop
                # retry the connection; otherwise give up now.
                if pre_network_awake:
                    _log_progress(f"Art WebSocket unreachable but network awake — retrying without WoL.")
                else:
                    _log_progress(f"TV is asleep — not waking it for a silent operation.")
                    _log_progress(f"***** CONNECTION FAILED *****")
                    raise FrameArtDeepSleepError(
                        f"TV {ip} is asleep; silent operations do not wake it"
                    ) from err
            elif mac_address:
                _log_progress(f"Art WebSocket unreachable. Waking TV...")
                # The connectivity check can stall for a long time against a TV that
                # is falling asleep; by then the requester (e.g. the manager add-on)
                # may have given up and deleted the file. Don't light the screen for
                # an upload that can no longer happen.
                if not file_path.exists():
                    raise FrameArtUploadError(
                        f"Art file {file_path.name} was removed while waiting for the TV; not waking it"
                    ) from err
                try:
                    await tv_on(ip, mac_address, client=client)
                    _log_progress(f"Wake sequence complete. Retrying connection...")
                    # Retry connectivity check after full wake using the persistent connection
                    await client.ensure_connected()
                    await client.art.get_artmode()
                except Exception as wake_err:
                    # If wake or retry failed, fall through to error
                    _log_progress(f"Wake attempt failed or TV still unreachable: {wake_err}")
                    _log_progress(f"***** CONNECTION FAILED *****")
                    raise FrameArtConnectionError(f"TV {ip} is unreachable after wake attempt: {wake_err}") from wake_err
            else:
                _log_progress(f"TV appears to be off or unreachable.")
                _log_progress(f"***** CONNECTION FAILED *****")
                raise FrameArtConnectionError(f"TV {ip} is unreachable (timeout): {err}") from err
    else:
        _log_progress(f"No token found for {ip} — skipping fast connectivity check to allow pairing.")

    # Upload with retries - recreate session on each attempt since connection may be broken
    response = None
    last_error: Optional[Exception] = None
    content_id: Optional[str] = None

    for attempt in range(_UPLOAD_RETRIES):
        if attempt:
            _LOGGER.info("Retrying upload attempt %s/%s", attempt + 1, _UPLOAD_RETRIES)
            await asyncio.sleep(_UPLOAD_RETRY_DELAY)

        try:
            # Ensure the persistent connection is alive before each upload attempt.
            await client.ensure_connected()
            art = client.art

            if ensure_art_mode and screen_on and attempt == 0:  # Only check on first attempt
                # Skip when screen_on=False — KEY_POWER toggle could wake the screen
                await _ensure_art_mode(art, debug=debug)

            if brightness is not None and attempt == 0:  # Only set on first attempt
                await _set_brightness(art, brightness, debug=debug)

            # Get current image count before upload
            images_before = None
            try:
                _log_progress("Checking Art Mode connection and listing current images...")
                images_before = await art.available()
                ids = [img.get('content_id') for img in images_before] if images_before else []
                count = len(images_before) if images_before else 0

                # TV firmware often reports the active image twice (once as active, once as available).
                # If we see exactly 2 identical IDs, report it as 1 image to avoid user confusion.
                if count == 2 and len(ids) == 2 and ids[0] == ids[1]:
                    count = 1

                _log_progress(f"Art Mode connection OK. Images on TV: {count} {ids}")
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("Could not list images (Art Mode connection issue?): %s", err)

            # Matte workaround: Samsung firmware has a bug where uploading with a matte
            # causes Error 40000 when selecting the image. Workaround is to upload with
            # a placeholder matte, then use change_matte() to apply the desired matte.
            # See docs/MATTE_BEHAVIOR.md for details.
            desired_matte = matte
            upload_matte = _MATTE_PLACEHOLDER if desired_matte and desired_matte != "none" else "none"

            try:
                _log_progress(f"Uploading image to {ip} (attempt {attempt + 1}/{_UPLOAD_RETRIES})...")
                if desired_matte and desired_matte != "none":
                    _log_progress(f"Uploading with placeholder matte (will apply '{desired_matte}' after)")

                upload_result = await _upload_detecting_deep_sleep(
                    art, str(file_path), upload_matte, ip
                )

                if upload_result:
                    content_id = upload_result
                    if desired_matte and desired_matte != "none":
                        _log_progress(f"Applying matte: {desired_matte}")
                        await art.change_matte(content_id, desired_matte)
                    _log_progress(f"Upload successful, content_id={content_id}")
                    client._last_art_ok = asyncio.get_event_loop().time()
                    if debug:
                        _LOGGER.debug("Upload returned content_id=%s", content_id)
                    break  # Success, exit retry loop

                else:
                    # art.upload() returned None — timed out waiting for image_added confirmation.
                    # Check if the image actually appeared on the TV despite the timeout.
                    _LOGGER.info(
                        "Upload attempt %s timed out - checking if image appeared on TV...",
                        attempt + 1,
                    )

                    timeout_recovered = False
                    try:
                        await asyncio.sleep(6)  # Give TV more time to finish processing
                        images_after = await art.available()

                        if images_after and images_before is not None:
                            # Check if a new image appeared by comparing counts
                            count_before = len(images_before)
                            count_after = len(images_after)

                            if count_after > count_before:
                                # New image(s) appeared! Find the new one by comparing lists
                                before_ids = {img.get('content_id') for img in images_before}
                                new_images = [img for img in images_after if img.get('content_id') not in before_ids]

                                if new_images:
                                    # Found new image(s), take the first one
                                    content_id = new_images[0].get('content_id')
                                    _LOGGER.info("Upload timed out but new image appeared on TV (content_id=%s)", content_id)
                                    if content_id and desired_matte and desired_matte != "none":
                                        await art.change_matte(content_id, desired_matte)
                                    timeout_recovered = bool(content_id)
                                else:
                                    # Fallback: if count increased but can't identify which, use newest
                                    _LOGGER.warning("Count increased but couldn't identify new image, using newest")
                                    content_id = images_after[-1].get('content_id')
                                    if content_id:
                                        if desired_matte and desired_matte != "none":
                                            await art.change_matte(content_id, desired_matte)
                                        timeout_recovered = True
                            else:
                                _LOGGER.warning("Upload timed out and no new image appeared - upload actually failed")

                        # If we don't have before count, try to find by comparing with after
                        elif images_after:
                            _LOGGER.info("Upload timed out, no before count available, using newest image...")
                            content_id = images_after[-1].get('content_id')
                            _LOGGER.warning("Upload timed out, using newest image as best guess (content_id=%s)", content_id)
                            if content_id:
                                timeout_recovered = True
                        else:
                            _LOGGER.warning("Upload timed out and TV has no images")

                    except Exception as check_err:  # pylint: disable=broad-except
                        _LOGGER.warning("Could not check TV gallery after timeout: %s", check_err)

                    if timeout_recovered:
                        break

                    # If timeout recovery failed, this was a real failure - will retry
                    last_error = FrameArtUploadError(
                        f"Upload attempt {attempt + 1} timed out and no new image confirmed on TV"
                    )
                    if attempt < _UPLOAD_RETRIES - 1:
                        _LOGGER.info("Upload actually failed (not just timeout), will retry...")
                    else:
                        raise last_error

            except FrameArtDeepSleepError:
                raise  # TV is in deep sleep — retrying immediately is pointless
            except Exception as upload_err:  # pylint: disable=broad-except
                last_error = upload_err
                if attempt < _UPLOAD_RETRIES - 1:
                    _LOGGER.warning("Upload attempt %s failed: %s", attempt + 1, upload_err)
                else:
                    raise

        except Exception as err:  # pylint: disable=broad-except
            last_error = err
            if attempt == _UPLOAD_RETRIES - 1:
                # Last attempt failed
                break

    # Check if we got a content_id (either from successful upload or timeout recovery)
    if not content_id:
        raise FrameArtUploadError(f"Upload failed after {_UPLOAD_RETRIES} attempts: {last_error}")

    # We have a content_id, continue with display using the persistent connection.
    try:
        await client.ensure_connected()
        art = client.art

        if screen_on:
            displayed = await _select_uploaded_art(
                art,
                content_id,
                debug=debug,
            )
            if not displayed:
                _LOGGER.warning("Uploaded art %s but could not verify display; check TV manually", content_id)
            else:
                _log_progress(f"Art {content_id} successfully displayed on {ip}")
        else:
            # screen_on=False (Shuffle Silently): don't wake the screen if it's off.
            # Use pre_screen_on (checked via REST before any WoL) to decide:
            # - Screen was on  → display the art visibly (it's already showing, no waking needed)
            # - Screen was off → stage silently so it shows on the next screen wake
            if pre_screen_on:
                displayed = await _select_uploaded_art(
                    art,
                    content_id,
                    debug=debug,
                )
                if not displayed:
                    _LOGGER.warning("Uploaded art %s but could not verify display; check TV manually", content_id)
                else:
                    _log_progress(f"Art {content_id} successfully displayed on {ip} (screen was already on)")
            else:
                await _select_uploaded_art_silent(art, content_id)
                _log_progress(f"Art {content_id} staged on {ip} (screen off — will show on wake)")

        # Apply photo filter if specified
        if photo_filter is not None and photo_filter.lower() not in ("none", ""):
            try:
                _log_progress(f"Applying photo filter '{photo_filter}' to {ip}")
                if debug:
                    _LOGGER.debug("Applying photo filter '%s' to content_id=%s", photo_filter, content_id)
                await art.set_photo_filter(content_id, photo_filter)
                _log_progress(f"Photo filter '{photo_filter}' applied successfully")
                if debug:
                    _LOGGER.debug("Successfully applied photo filter '%s'", photo_filter)
            except Exception as filter_err:  # pylint: disable=broad-except
                _LOGGER.warning("Failed to apply photo filter '%s': %s", photo_filter, filter_err)

        if delete_others:
            _log_progress("Cleaning up old images from TV memory...")
            try:
                await _delete_other_images(art, {content_id}, debug=debug)
            except Exception as cleanup_err:  # pylint: disable=broad-except
                # Cleanup is non-critical — the upload and selection succeeded.
                # Log and continue so the artwork sensor and activity log still update.
                _LOGGER.warning(
                    "Cleanup failed for %s (non-fatal, upload succeeded): %s",
                    content_id, cleanup_err,
                )

        _op_elapsed = asyncio.get_event_loop().time() - _op_start
        _log_progress(f"Upload complete for {ip} (content_id={content_id})")
        _LOGGER.info("set_art_on_tv_deleteothers completed in %.1fs for %s", _op_elapsed, ip)

        return content_id
    except Exception as err:  # pylint: disable=broad-except
        # Upload worked but post-processing failed
        _LOGGER.error("Upload succeeded (content_id=%s) but post-processing failed: %s", content_id, err)
        raise FrameArtUploadError(f"Upload succeeded but failed to display/cleanup: {err}") from err


async def upload_to_tv_only(
    client: TVConnectionManager,
    artpath: str,
    *,
    mac_address: Optional[str] = None,
    matte: Optional[str] = None,
    debug: bool = False,
    attempts: int = _UPLOAD_RETRIES,
) -> str:
    """Upload art to the Frame TV without selecting or displaying it.

    This is the "stage" half of the pre-upload pipeline.  It uploads the image
    and applies the matte, but does NOT call select_image, does NOT delete other
    images, and does NOT apply photo filters (filter is applied at select time).

    Never wakes the TV: if it is in deep sleep this raises FrameArtDeepSleepError,
    because any Wake-on-LAN packet lights the screen.  With the screen off, use
    upload_before_sleep() instead.

    Returns the content_id of the uploaded image.
    Raises FrameArtConnectionError if the TV cannot be reached.
    Raises FrameArtUploadError if the upload fails after retries.
    """
    ip = client.ip
    _op_start = asyncio.get_event_loop().time()
    _LOGGER.info("upload_to_tv_only: starting for %s", ip)

    file_path = Path(artpath).expanduser().resolve()
    if not file_path.exists():
        raise FrameArtUploadError(f"Art file not found: {file_path}")

    file_size = file_path.stat().st_size
    if file_size > _MAX_UPLOAD_BYTES:
        size_mb = file_size / (1024 * 1024)
        raise FrameArtUploadError(
            f"Art file {file_path.name} is {size_mb:.2f} MB; maximum supported size is 5.00 MB"
        )

    # --- Connectivity / Wake ---
    token_exists = _token_path(ip).exists()
    if token_exists:
        pre_network_awake, _ = await _check_rest_state(ip) if mac_address else (False, False)
        await _ensure_tv_reachable(
            client,
            mac_address=mac_address,
            screen_on=False,
            pre_network_awake=pre_network_awake,
        )

    # --- Upload with retries ---
    content_id: Optional[str] = None
    last_error: Optional[Exception] = None

    desired_matte = matte
    upload_matte = _MATTE_PLACEHOLDER if desired_matte and desired_matte != "none" else "none"

    for attempt in range(attempts):
        if attempt:
            _LOGGER.info("upload_to_tv_only: retry %s/%s", attempt + 1, attempts)
            await asyncio.sleep(_UPLOAD_RETRY_DELAY)
        try:
            await client.ensure_connected()
            art = client.art

            upload_result = await art.upload(
                str(file_path),
                matte=upload_matte,
                portrait_matte=upload_matte,
                timeout=120,
            )

            if upload_result:
                content_id = upload_result
                if desired_matte and desired_matte != "none":
                    await art.change_matte(content_id, desired_matte)
                _LOGGER.info(
                    "upload_to_tv_only: uploaded %s to %s (content_id=%s)",
                    file_path.name, ip, content_id,
                )
                client._last_art_ok = asyncio.get_event_loop().time()
                break
            else:
                last_error = FrameArtUploadError(
                    f"Upload attempt {attempt + 1} returned None (timeout)"
                )
        except Exception as err:
            last_error = err
            if attempt < attempts - 1:
                _LOGGER.warning("upload_to_tv_only: attempt %s failed: %s", attempt + 1, err)
            else:
                raise FrameArtUploadError(
                    f"Upload failed after {attempts} attempts: {last_error}"
                ) from err

    if not content_id:
        raise FrameArtUploadError(
            f"Upload failed after {attempts} attempts: {last_error}"
        )

    elapsed = asyncio.get_event_loop().time() - _op_start
    _LOGGER.info("upload_to_tv_only: completed in %.1fs for %s", elapsed, ip)
    return content_id


async def upload_before_sleep(
    client: TVConnectionManager, artpath: str, time_left: float, **kwargs: Any
) -> str:
    """upload_to_tv_only() while the TV is falling asleep: one attempt, within time_left seconds.

    After a failure the connection is dropped.  The TV may have fallen asleep in the middle,
    and the next use should start with a new connection rather than have to find that out.
    Stopped by stop_sleep_upload(), whose caller gets the connection as it is.
    """
    task = asyncio.create_task(upload_to_tv_only(client, artpath, attempts=1, **kwargs))
    client._sleep_upload = task
    stopped = False
    try:
        done, _ = await asyncio.wait({task}, timeout=time_left)
        if not done:
            raise FrameArtUploadError(f"TV {client.ip} did not take the image before falling asleep")
        if task.cancelled():
            stopped = True
            raise FrameArtUploadError("Stopped: the connection was needed")
        return task.result()
    except BaseException:
        if not stopped:
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=3)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.async_close(), 5)
        raise
    finally:
        client._sleep_upload = None


async def select_and_cleanup(
    client: TVConnectionManager,
    content_id: str,
    *,
    screen_on: bool = True,
    mac_address: Optional[str] = None,
    photo_filter: Optional[str] = None,
    keep_content_ids: Optional[set[str]] = None,
    blocking_cleanup: bool = False,
    pre_screen_on: Optional[bool] = None,
    background: bool = False,
    debug: bool = False,
) -> bool:
    """Select a previously uploaded image and clean up old images from the TV.

    This is the "select" half of the pre-upload pipeline.  The image
    identified by content_id must already exist on the TV (from a prior
    upload_to_tv_only call).

    When screen_on=False the TV is never woken: if it is in deep sleep this raises
    FrameArtDeepSleepError; otherwise select_image is called with show=False
    (or show=True if the screen was already on).

    keep_content_ids specifies which content_ids to keep during cleanup.
    If not provided, only the selected content_id is kept.

    blocking_cleanup: when True, await the delete instead of backgrounding it.
    pre_screen_on: if the caller already checked screen state, pass it here
        to skip the redundant REST check.
    background: the TV is showing something else, so never show the image, and fail
        if the TV does not report it as selected.

    Returns True if the image was successfully selected.
    """
    ip = client.ip
    _op_start = asyncio.get_event_loop().time()
    _LOGGER.info("select_and_cleanup: selecting %s on %s (screen_on=%s)", content_id, ip, screen_on)

    if keep_content_ids is None:
        keep_content_ids = {content_id}
    else:
        keep_content_ids = keep_content_ids | {content_id}

    # art is assigned inside the try block but referenced outside for cleanup.
    art = client.art

    try:
        # Hard cap on the select phase.  WoL can take up to 45s, reconnect up to
        # 30s, select_image 2s, verify up to 8s — theoretical max ~85s.  90s gives
        # a small buffer while ensuring upload_in_progress is never held indefinitely
        # when the TV is unreachable or the art channel hangs.
        async with asyncio.timeout(90):
            # --- Check screen state (before any WoL) ---
            # When screen_on=False, check actual screen state so we can show the image
            # if the screen happens to be on, without waking it if it's off.
            pre_network_awake = False
            if pre_screen_on is None:
                pre_screen_on = False
                if not screen_on:
                    pre_network_awake, pre_screen_on = await _check_rest_state(ip)
            else:
                # Caller provided pre_screen_on; derive pre_network_awake from it
                pre_network_awake = pre_screen_on  # if screen was on, network is awake

            # --- Connectivity / Wake ---
            await _ensure_tv_reachable(
                client,
                mac_address=mac_address,
                screen_on=screen_on,
                pre_network_awake=pre_network_awake if not screen_on else False,
            )

            # --- Select image ---
            await client.ensure_connected()
            art = client.art

            # Determine show flag: if caller says screen_on, always show.
            # If screen_on=False, show only if the screen was already on before we started.
            show = (screen_on or pre_screen_on) and not background

            try:
                await art.select_image(content_id, show=show)
                client._last_art_ok = asyncio.get_event_loop().time()
            except Exception as err:
                _LOGGER.warning("select_and_cleanup: select_image failed for %s: %s", content_id, err)
                return False

            # Verify selection for screen-on displays
            if show:
                verified = await _poll_until(
                    lambda: _verify_current_art(art, content_id, debug=debug),
                    max_wait=_DISPLAY_VERIFY_MAX_WAIT,
                    label="verify staged display",
                )
                if not verified:
                    _LOGGER.warning("select_and_cleanup: could not verify %s is displayed", content_id)
            elif background:
                if not await _poll_until(
                    lambda: _verify_current_art(art, content_id, debug=debug),
                    max_wait=_DISPLAY_VERIFY_MAX_WAIT,
                    label="verify background selection",
                ):
                    _LOGGER.warning("select_and_cleanup: %s was not selected in TV mode", content_id)
                    return False
            else:
                _LOGGER.info("select_and_cleanup: %s selected silently (screen off)", content_id)

            # Apply photo filter if specified
            if photo_filter is not None and photo_filter.lower() not in ("none", ""):
                try:
                    await art.set_photo_filter(content_id, photo_filter)
                    if debug:
                        _LOGGER.debug("Applied photo filter '%s' to %s", photo_filter, content_id)
                except Exception as filter_err:
                    _LOGGER.warning("Failed to apply photo filter '%s': %s", photo_filter, filter_err)

            elapsed = asyncio.get_event_loop().time() - _op_start
            _LOGGER.info("select_and_cleanup: selected in %.1fs for %s", elapsed, ip)

    except TimeoutError:
        elapsed = asyncio.get_event_loop().time() - _op_start
        _LOGGER.warning(
            "select_and_cleanup: timed out after %.1fs for %s — upload guard released",
            elapsed, ip,
        )
        return False

    # --- Cleanup old images (outside timeout — non-critical, background-safe) ---
    if blocking_cleanup:
        await _delete_other_images(art, keep_content_ids, debug=debug)
    else:
        async def _background_cleanup() -> None:
            try:
                await _delete_other_images(art, keep_content_ids, debug=debug)
            except Exception as err:
                _LOGGER.warning("select_and_cleanup: cleanup failed (non-fatal): %s", err)

        asyncio.get_event_loop().create_task(_background_cleanup())
    return True


async def set_tv_brightness(client: TVConnectionManager, brightness: int) -> None:
    """Set the art-mode brightness following the reference script behaviour."""

    if brightness not in _VALID_BRIGHTNESS:
        raise ValueError("Brightness must be 1-10 for normal or 50 for max")

    await client.ensure_connected()
    art = client.art

    # Set brightness directly without pre-checking current value
    # (TV can be slow/unresponsive to brightness queries)
    await _set_brightness_value(art, brightness)
    await asyncio.sleep(_BRIGHTNESS_VERIFY_DELAY)

    # Try to verify, but don't fail if verification times out
    try:
        confirmed = await _get_brightness_value(art)
        if confirmed != brightness:
            _LOGGER.warning(
                "TV reported brightness %s after setting %s (may be stale)",
                confirmed, brightness
            )
        else:
            _LOGGER.info("Brightness set to %s on %s", confirmed, client)
    except Exception:  # pylint: disable=broad-except
        # Verification failed but set command was sent
        _LOGGER.info("Brightness command sent to %s (verification timed out)", client)


async def get_tv_brightness(client: TVConnectionManager) -> Optional[int]:
    """Query the TV's current brightness value.

    Returns the brightness (1-10) or None if the query fails.
    """
    try:
        await client.ensure_connected()
        return await _get_brightness_value(client.art)
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Failed to get brightness from %s: %s", client, err)
        return None


async def is_art_mode_enabled(client: TVConnectionManager) -> Optional[bool]:
    """Return True when the TV reports art mode is active, False if not, None if unknown.

    Returns None if the Art WebSocket connection times out or fails, indicating
    the state could not be determined. This allows callers to distinguish between
    "art mode is definitely off" (False) and "we couldn't check" (None).
    """
    try:
        await client.ensure_connected()
        status = await client.art.get_artmode()
        _LOGGER.debug("Art mode status for %s: %s", client, status)
        return status == _ART_MODE_ON
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Art mode check failed for %s: %s", client, err)
        return None  # Unknown state - couldn't connect to check


async def get_tv_orientation(client: TVConnectionManager) -> Optional[str]:
    """Return 'portrait', 'landscape', or None if orientation cannot be determined.

    Uses the art WebSocket API's get_current_rotation request. Returns None if
    the connection fails or the TV is unreachable.

    current_rotation_status values: 1 = landscape, 2 = portrait.
    """
    try:
        await client.ensure_connected()
        rotation = await client.art.get_rotation()
        if rotation == 2:
            return "portrait"
        elif rotation == 1:
            return "landscape"
        return None
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Orientation check failed for %s: %s", client, err)
        return None


async def is_screen_on(ip: str, timeout: Optional[float] = None) -> bool:
    """Return True when the TV screen is actually on and displaying content.

    This checks the TV's power state via the async REST API, not WebSocket.
    REST API is faster and more reliable for status checks since it doesn't
    require opening a WebSocket connection.

    Note: May return False if the TV is in a deep sleep state where REST
    API is also unresponsive.
    """
    data = await _rest_device_info(ip, timeout or _SCREEN_CHECK_TIMEOUT)
    if data is None:
        _LOGGER.debug("Screen status check failed for %s (no REST response)", ip)
        return False
    return data.get("device", {}).get("PowerState", "off") == "on"


async def check_rest_state(ip: str, timeout: float = 3.0) -> tuple:
    """Public alias for _check_rest_state — see that function for full docs."""
    return await _check_rest_state(ip, timeout)


async def _check_rest_state(ip: str, timeout: float = 3.0) -> tuple:
    """Check TV network and screen state via async REST API.

    Returns (network_awake, screen_on) where:
    - network_awake: True if the REST API responded at all (network interface is up,
      regardless of whether the screen is on or off)
    - screen_on: True if the TV reports PowerState='on' (screen is physically on)

    Unlike is_screen_on(), this distinguishes between:
    - "REST responded but screen off" → (True, False): network awake, screen dark
    - "REST did not respond"          → (False, False): TV in deep sleep

    Silent operations use this to tell a TV that is only in standby (which they can
    still reach) from one in deep sleep (which they will not wake, since any
    Wake-on-LAN packet lights the screen).
    """
    data = await _rest_device_info(ip, timeout)
    if data is None:
        # REST failed — fall back to a raw TCP probe to detect whether the
        # network interface is actually up. This prevents a false-negative
        # (thinking the TV is in deep sleep when it is merely not responding
        # to HTTP) from causing a WoL packet that would wake the screen.
        network_awake = await _tcp_reachable(ip)
        if network_awake:
            _LOGGER.debug(
                "_check_rest_state: REST failed for %s but TCP reachable — "
                "treating as network-awake, screen-off",
                ip,
            )
        return network_awake, False
    power_on = data.get("device", {}).get("PowerState", "off") == "on"
    return True, power_on


async def tv_on(ip: str, mac_address: str, *, client: Optional["TVConnectionManager"] = None) -> bool:
    """Wake Frame TV via Wake-on-LAN.

    Samsung Frame TVs require a two-stage Wake-on-LAN approach:

    1. First WoL wakes the network interface, putting the TV into "network awake,
       screen off" standby.

    2. Second WoL (sent once the network interface responds) turns on the screen.

    Rather than sleeping a fixed duration between packets, this function polls the
    REST API after the first WoL and sends the second packet as soon as the TV's
    network interface comes up (typically 8–12s). This is more adaptive than a
    fixed delay and avoids unnecessary waiting.

    Returns True when both WoL packets were sent successfully.
    If you need to ensure the TV is in art mode after waking, call set_art_mode()
    separately.
    """

    # First WoL: Wake network interface
    _send_wake_on_lan(mac_address)
    _LOGGER.info("Wake-on-LAN packet sent to %s (first — waking network interface)", mac_address)

    # Poll REST until the network interface responds, then send the second WoL.
    loop = asyncio.get_event_loop()
    deadline = loop.time() + _WOL_NETWORK_POLL_TIMEOUT
    network_awake = False
    while loop.time() < deadline:
        await asyncio.sleep(2)
        network_awake, _ = await _check_rest_state(ip)
        if network_awake:
            _LOGGER.info("TV %s network interface responded — sending screen-on WoL", ip)
            break
    if not network_awake:
        _LOGGER.warning(
            "TV %s REST did not respond within %ss — sending second WoL anyway",
            ip, _WOL_NETWORK_POLL_TIMEOUT,
        )

    # Second WoL: Turn on screen
    _send_wake_on_lan(mac_address)
    _LOGGER.info("Wake-on-LAN packet sent to %s (second — turning on screen)", mac_address)

    # Poll for screen-on confirmation.
    deadline = loop.time() + _WOL_SCREEN_POLL_TIMEOUT
    screen_on = False
    while loop.time() < deadline:
        await asyncio.sleep(2)
        _, screen_on = await _check_rest_state(ip)
        if screen_on:
            break

    try:
        art_enabled = await is_art_mode_enabled(client) if client else None
        _LOGGER.info(
            "TV %s state after Wake-on-LAN: screen_on=%s, art_mode=%s",
            ip, screen_on, art_enabled,
        )
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Could not check TV art mode after Wake-on-LAN: %s", err)

    return True


async def set_art_mode(client: TVConnectionManager) -> None:
    """Switch TV to art mode using the art channel set_artmode command.

    Unlike KEY_POWER (a toggle requiring known current state), set_artmode is an
    explicit mode request that is safe to send regardless of current state. If the
    TV is already in art mode, the command is a no-op.
    """

    await client.ensure_connected()
    try:
        status = await client.art.get_artmode()
        _LOGGER.debug("Current art mode status for %s: %s", client, status)

        if status == _ART_MODE_ON:
            _LOGGER.info("%s already in art mode", client)
            return

        await client.art.set_artmode(_ART_MODE_ON)
        _LOGGER.info("set_artmode sent to %s", client)

        # Poll for art mode confirmation instead of fixed 3s sleep.
        async def _art_mode_is_on() -> bool:
            return await client.art.get_artmode() == _ART_MODE_ON

        if await _poll_until(_art_mode_is_on, max_wait=_ART_MODE_MAX_WAIT, label="set art mode"):
            _LOGGER.info("%s successfully switched to art mode", client)
        else:
            _LOGGER.warning("%s may not have switched to art mode after %.0fs", client, _ART_MODE_MAX_WAIT)

    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Failed to switch {client} to art mode: {err}") from err


# When we last sent each TV a power key (other than to wake it into art mode), so a screen-off can be told apart from one the
# TV or the Apple TV caused.
_last_power_command: dict[str, float] = {}


def _note_power_command(ip: str) -> None:
    _last_power_command[ip] = time.monotonic()


def seconds_since_power_command(ip: str) -> Optional[float]:
    """Seconds since we last sent this TV a power key, or None if we never have."""
    sent = _last_power_command.get(ip)
    return None if sent is None else time.monotonic() - sent


def _make_remote(ip: str) -> _Remote:
    return _Remote(
        host=ip,
        port=DEFAULT_PORT,
        timeout=_POWER_COMMAND_TIMEOUT,
        token_file=str(_token_path(ip)),
        name="FrameArtShuffler",
    )


async def _remote_click(ip: str, key: str) -> None:
    """Send a single remote-key click to the TV via the WebSocket remote channel (port 8002).

    Uses a short-lived connection so it works even when the art channel is stale.
    Raises on connection failure or send error.
    """
    remote = _make_remote(ip)
    try:
        if key == "KEY_POWER":
            _note_power_command(ip)
        await remote.send_commands([SendRemoteKey.click(key)])
    finally:
        await remote.close()


class _RemoteSession:
    """A remote channel opened ahead of time, so a key goes out the moment it is needed.

    _remote_click() opens a connection (~1.5 s) and the library then sleeps 1 s after
    the key.  wake_into_art_mode() races CEC from the moment its key lands, so it opens
    the connection first, and click() returns as soon as the key is sent.
    """

    def __init__(self, ip: str) -> None:
        self._remote = _make_remote(ip)

    async def open(self) -> None:
        self._remote.connection = await self._remote.open()

    async def click(self, key: str) -> None:
        # Not noted as a power command: this wakes the TV, and if it goes off soon
        # after, somebody else turned it off.
        await self._remote.send_commands([SendRemoteKey.click(key)], key_press_delay=0)

    async def close(self) -> None:
        try:
            await self._remote.close()
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("Error closing remote session: %s", err)


async def wake_into_art_mode(
    ip: str, client: "TVConnectionManager", note: Callable[[str], None] = lambda what: None
) -> bool:
    """Wake a Frame TV from standby into art mode, even if it wakes in TV/HDMI mode.

    After a CEC power-off (the Apple TV turns off and drags the Frame with it) the TV
    wakes in TV mode, which turns the Apple TV back on.  So: one KEY_POWER to wake it,
    then ask for art mode over and over until the TV takes it.  It ignores the request
    while it is in standby or still starting, and unlike KEY_POWER the request is not a
    toggle, so repeating it cannot turn art mode off again.

    A second KEY_POWER during startup, which works by hand with the remote, had no effect
    in any of the three logged attempts.  See docs/POWER_COMMAND_RELIABILITY.md.

    The Apple TV usually wakes too and may take the screen back, more than once, so this
    keeps watching and asks again at once until art mode has lasted _HOLD seconds.

    note is called with "press", "art", "lost" and "settled" as they happen.

    Returns True once art mode has lasted that long with the screen on, else False.
    """
    session = _RemoteSession(ip)
    try:
        return await _wake_into_art_mode(ip, client, session, note)
    finally:
        await session.close()


async def _wake_into_art_mode(
    ip: str, client: "TVConnectionManager", session: _RemoteSession, note: Callable[[str], None]
) -> bool:
    _STANDBY_READ_TIMEOUT = 2.5  # seconds for the standby mode read (diagnostic)
    _REQUEST_TIMEOUT = 0.2       # seconds between requests.  Keep it short: when the TV takes
                                 # one decides whether the Apple TV gets the screen.  A late
                                 # answer still counts, for the request then waiting.
    _STEP_TIMEOUT = 2.5          # seconds for one round, reconnecting included
    _READ_TIMEOUT = 0.6          # seconds to wait for the mode
    _READ_INTERVAL = 1.0         # seconds between reads while asking
    _ERROR_INTERVAL = 0.1        # seconds to pause after a failed request
    _WATCH_INTERVAL = 0.2        # seconds between checks while art mode is on
    _SCREEN_CHECK_AFTER = 6.0    # seconds without art mode before checking the screen,
                                 # which slows the requests down
    _HOLD = 7.0                  # seconds art mode must last.  The Apple TV took over at most
                                 # 5.4 s after art came up (4 takeovers, December 2026)
    _MAX_WAIT = 45.0             # seconds after the click before giving up
    _MAX_PRESSES = 2

    def _now() -> float:
        return asyncio.get_event_loop().time()

    async def _standby_mode():
        async def _read():
            await client.ensure_connected(timeout=2)
            mode = await client.art.get_artmode()
            # The channel just answered.  Without this, ensure_connected() may decide to
            # probe it in the middle of the race below, which can cost 2 s.
            client._last_art_ok = _now()
            return mode
        try:
            return await asyncio.wait_for(_read(), _STANDBY_READ_TIMEOUT)
        except Exception as err:  # pylint: disable=broad-except
            return f"unknown ({type(err).__name__})"

    async def _ask() -> bool:
        """Ask for art mode.  False also when it was on already: the TV may not answer then."""
        await client.ensure_connected(timeout=2)
        return await client.art.set_artmode(_ART_MODE_ON, timeout=_REQUEST_TIMEOUT)

    async def _read() -> Optional[bool]:
        """Whether art mode is on, or None if the TV doesn't say."""
        try:
            await asyncio.wait_for(client.ensure_connected(timeout=2), _STEP_TIMEOUT)
            mode = await asyncio.wait_for(client.art.get_artmode(), _READ_TIMEOUT)
        except Exception:  # pylint: disable=broad-except
            return None
        return mode == _ART_MODE_ON

    # Connect everything before the click: once the TV starts waking, the clock is running.
    try:
        standby_mode, _ = await asyncio.gather(_standby_mode(), session.open())
        await session.click("KEY_POWER")
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning("wake_into_art_mode: KEY_POWER failed for %s: %s", ip, err)
        return False
    click = _now()
    note("press")
    _LOGGER.info(
        "wake_into_art_mode: KEY_POWER sent to %s (art mode in standby: %s)", ip, standby_mode
    )

    requests = 0
    presses = 1
    not_on_since = click
    on_since = None       # start of the current stretch of art mode
    had_art = False       # art mode has been on since the click
    last_read = click
    was_on = False        # the screen has come on since the last press
    off_reads = 0
    while _now() - click < _MAX_WAIT:
        is_on = None if on_since is None else await _read()
        if is_on is None:
            # Not on yet, or no answer.  No answer is not proof that art mode is gone, but it
            # is usual while the Apple TV takes over, so ask (harmless if it is still on).
            requests += 1
            try:
                is_on = await asyncio.wait_for(_ask(), _STEP_TIMEOUT) or None
            except Exception:  # pylint: disable=broad-except
                await asyncio.sleep(_ERROR_INTERVAL)  # usual while the TV starts up
            # The TV may not answer a request for the mode it is already in, so look as well.
            # Not while it starts up: that would only slow the requests down.
            if (
                is_on is None and on_since is None
                and (had_art or _now() - click >= _SCREEN_CHECK_AFTER)
                and _now() - last_read >= _READ_INTERVAL
            ):
                is_on = await _read()
                last_read = _now()

        if is_on is False and on_since is not None:
            note("lost")
            _LOGGER.info(
                "wake_into_art_mode: %s left art mode after %.1fs (+%.1fs), asking again",
                ip, _now() - on_since, _now() - click,
            )
            on_since, not_on_since, last_read = None, _now(), _now()
            continue
        if on_since is None and not is_on and _now() - not_on_since < _SCREEN_CHECK_AFTER:
            continue
        awake, screen_on = await _check_rest_state(ip, timeout=1)

        if not is_on:
            pass
        elif on_since is None:
            on_since, had_art = _now(), True
            note("art")
            _LOGGER.info(
                "wake_into_art_mode: %s reports art mode (+%.1fs, request %d)",
                ip, on_since - click, requests,
            )
        elif screen_on and _now() - on_since >= _HOLD:
            note("settled")
            _LOGGER.info(
                "wake_into_art_mode: %s settled in art mode (+%.1fs)", ip, _now() - click
            )
            return True

        # Turned off again during this (the Apple TV took over and was then turned off).
        # Only after the screen has been on: while the TV starts, a press would undo ours.
        if screen_on:
            was_on = True
        off_reads = off_reads + 1 if was_on and awake and not screen_on else 0
        if off_reads >= 2 and presses < _MAX_PRESSES:
            _LOGGER.info(
                "wake_into_art_mode: %s went off again (+%.1fs), waking it", ip, _now() - click
            )
            try:
                await session.click("KEY_POWER")
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("wake_into_art_mode: KEY_POWER failed for %s: %s", ip, err)
                return False
            note("press")
            presses += 1
            on_since, was_on, off_reads, not_on_since = None, False, 0, _now()
        if is_on:
            await asyncio.sleep(_WATCH_INTERVAL)

    _LOGGER.warning(
        "wake_into_art_mode: art mode did not settle for %s (+%.1fs, %d requests)",
        ip, _now() - click, requests,
    )
    return False


async def tv_screen_on(ip: str, client: Optional["TVConnectionManager"] = None) -> bool:
    """Wake a Frame TV from light standby into art mode.

    Uses wake_into_art_mode() which handles CEC interference from Apple TV and
    other devices.  If client is None, only the first KEY_POWER click is sent
    (legacy behaviour — nothing then asks for art mode).

    Returns True if art mode was confirmed, False otherwise.
    Previously this function sent a single KEY_POWER click; callers that were
    relying on that and then calling set_art_mode() separately can now use this
    directly — the CEC-aware sequence subsumes both steps.
    """
    if client is not None:
        return await wake_into_art_mode(ip, client)
    # Fallback: no client — send a single click (legacy callers, no art-mode confirmation).
    try:
        await _remote_click(ip, "KEY_POWER")
        _LOGGER.info("KEY_POWER click sent to %s (screen on, no client for art-mode check)", ip)
        return True
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning("tv_screen_on: KEY_POWER failed for %s: %s", ip, err)
        return False


async def tv_off(ip: str) -> None:
    """Power off Frame TV screen while staying in art mode (hold KEY_POWER for 3 seconds).

    This operation is idempotent - if the TV screen is already off (or unreachable),
    the function returns successfully without attempting to send a power command.
    """
    # Check if screen is already off before attempting power command
    # is_screen_on() returns False if screen is off OR if TV is unreachable
    if not await is_screen_on(ip, timeout=_SCREEN_CHECK_TIMEOUT):
        _LOGGER.info("TV %s screen is already off or unreachable, skipping power command", ip)
        return

    token_path = _token_path(ip)
    last_error: Optional[Exception] = None

    for attempt in range(_POWER_COMMAND_RETRIES):
        if attempt > 0:
            _LOGGER.debug("Retrying tv_off attempt %s/%s", attempt + 1, _POWER_COMMAND_RETRIES)
            await asyncio.sleep(_POWER_RETRY_DELAY)

        try:
            remote = _Remote(
                host=ip,
                port=DEFAULT_PORT,
                timeout=_POWER_COMMAND_TIMEOUT,
                token_file=str(token_path),
                name="FrameArtShuffler",
            )
            # For Frame TVs, hold KEY_POWER for 3 seconds to turn screen off while staying in art mode
            # This mimics the Samsung Smart TV integration's Frame-specific behavior
            _note_power_command(ip)
            await remote.send_commands(SendRemoteKey.hold("KEY_POWER", 3))
            await remote.close()
            return
        except Exception as err:  # pylint: disable=broad-except
            last_error = err
            _LOGGER.debug("tv_off attempt %s failed: %s", attempt + 1, err)

    # All retries exhausted - but don't raise an exception
    # If we can't reach the TV to turn it off, it's effectively already off or will
    # turn itself off. Raising here would break automation scripts unnecessarily.
    _LOGGER.warning(
        "Could not send power-off command to TV %s after %s attempts (%s), "
        "treating as already off",
        ip, _POWER_COMMAND_RETRIES, last_error
    )


async def toggle_tv_orientation(ip: str, is_2024: bool = False) -> None:
    """Toggle TV orientation by sending a long press of the rotation key.

    On 2024 Frame TVs, sends KEY_HOME long press.
    On 2023 and earlier Frame TVs, sends KEY_MUTI_VIEW long press.

    NOTE: Whether this actually works is unconfirmed. Per samsungtvws examples,
    these are the documented keys for rotation toggle, but testing on a 2023
    Frame TV produced no response. This feature may be intended for motorized
    rotating mounts rather than manual orientation changes, or the hold duration
    or key may differ by firmware version.
    """
    key = "KEY_HOME" if is_2024 else "KEY_MUTI_VIEW"
    token_path = _token_path(ip)

    remote = _Remote(
        host=ip,
        port=DEFAULT_PORT,
        timeout=_POWER_COMMAND_TIMEOUT,
        token_file=str(token_path),
        name="FrameArtShuffler",
    )
    try:
        await remote.send_commands(SendRemoteKey.hold(key, 3))
        _LOGGER.info("Sent orientation toggle (%s) to %s", key, ip)
    finally:
        await remote.close()


def _send_wake_on_lan(mac_address: str) -> None:
    """Broadcast a Wake-on-LAN packet to wake the Frame TV network interface."""

    cleaned = re.sub(r"[^0-9A-Fa-f]", "", mac_address)
    if len(cleaned) != 12:
        raise FrameArtConnectionError(f"Invalid MAC address for Wake-on-LAN: {mac_address}")

    wol_payload = bytes.fromhex("FF" * 6 + cleaned * 16)

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.sendto(wol_payload, (_WOL_BROADCAST_IP, _WOL_BROADCAST_PORT))
    except OSError as err:
        raise FrameArtConnectionError(f"Failed to send Wake-on-LAN packet to {mac_address}: {err}") from err


async def _select_uploaded_art(art: SamsungTVAsyncArt, content_id: str, *, debug: bool) -> bool:
    # Method 1: try direct selection with retries
    for attempt, delay in enumerate(_DISPLAY_RETRY_DELAYS):
        if attempt and delay:
            _LOGGER.debug("Waiting %ss before retrying display", delay)
            await asyncio.sleep(delay)
        try:
            await art.select_image(content_id, show=True)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("select_image failed on attempt %s: %s", attempt + 1, err)
            continue

        # Poll for verification instead of fixed delay — select_image already
        # awaited a WebSocket ACK, so the TV usually updates immediately.
        verified = await _poll_until(
            lambda: _verify_current_art(art, content_id, debug=debug),
            max_wait=_DISPLAY_VERIFY_MAX_WAIT,
            label="verify display",
        )
        if verified:
            return True

    # Method 2: fallback to selecting the newest image from the gallery
    try:
        gallery = await art.available() or []
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Fetching available art failed: %s", err)
        gallery = []

    if gallery:
        newest = gallery[-1].get("content_id")
        if newest:
            try:
                await art.select_image(newest, show=True)
                verified = await _poll_until(
                    lambda: _verify_current_art(art, newest, debug=debug),
                    max_wait=_DISPLAY_VERIFY_MAX_WAIT,
                    label="verify fallback display",
                )
                return verified
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.debug("Fallback select_image failed: %s", err)

    return False


async def _select_uploaded_art_silent(art: SamsungTVAsyncArt, content_id: str) -> None:
    """Select uploaded art as the current image without activating the display.

    Uses select_image(show=False) so the image becomes the active art the TV
    will show next time the screen turns on, without lighting up the screen now.
    """
    try:
        await art.select_image(content_id, show=False)
        _LOGGER.info("Art %s selected silently (screen off — will display on wake)", content_id)
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning("Failed to silently select art %s: %s", content_id, err)


async def _verify_current_art(art: SamsungTVAsyncArt, expected_content_id: str, *, debug: bool) -> bool:
    try:
        current = await art.get_current()
        current_id = current.get("content_id", "unknown")
        if debug:
            _LOGGER.debug("Current art: %s (expected %s)", current_id, expected_content_id)
        return current_id == expected_content_id
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Could not verify current art: %s", err)
        return False


async def _delete_other_images(art: SamsungTVAsyncArt, keep_content_ids: set[str], *, debug: bool) -> None:
    try:
        available = await art.available() or []
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Could not enumerate TV gallery: {err}") from err

    deletions = [item.get("content_id") for item in available if item.get("content_id") and item.get("content_id") not in keep_content_ids]

    # Log what we are keeping to help debug duplicate issues
    for keep_id in keep_content_ids:
        kept = [item.get("content_id") for item in available if item.get("content_id") == keep_id]
        if len(kept) > 1:
            _log_progress(f"Warning: Found {len(kept)} copies of image {keep_id}. Keeping all to avoid accidental deletion.")

    if not deletions:
        _LOGGER.debug("No other images to delete")
        return

    _log_progress(f"Deleting {len(deletions)} old images: {deletions}")
    await art.delete_list(deletions)
    if debug:
        _LOGGER.debug("Deleted %s old images", len(deletions))

    # No post-delete settle needed — delete_list() already awaited a WebSocket
    # ACK, and nothing downstream queries the gallery.


async def _set_brightness(art: SamsungTVAsyncArt, brightness: int, *, debug: bool) -> None:
    try:
        current = await _get_brightness_value(art)
        if debug:
            _LOGGER.debug("Current brightness before set: %s", current)
    except Exception:
        current = None

    await _set_brightness_value(art, brightness)
    await asyncio.sleep(_BRIGHTNESS_VERIFY_DELAY)

    try:
        confirmed = await _get_brightness_value(art)
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Unable to verify brightness after setting {brightness}: {err}") from err

    if confirmed != brightness:
        raise FrameArtUploadError(
            f"Expected brightness {brightness} but TV reported {confirmed}"
        )

    _LOGGER.info("Brightness set to %s", confirmed)


async def _ensure_art_mode(art: SamsungTVAsyncArt, *, debug: bool) -> None:
    try:
        status = await art.get_artmode()
        if debug:
            _LOGGER.debug("Art mode status: %s", status)
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Unable to read art mode status: %s", err)
        return

    if status == _ART_MODE_ON:
        return

    try:
        await art.set_artmode(_ART_MODE_ON)
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Unable to enable art mode: {err}") from err

    # Poll until art mode is confirmed instead of a fixed 6s sleep.
    # set_artmode already awaited a WebSocket ACK.
    async def _art_mode_is_on() -> bool:
        return await art.get_artmode() == _ART_MODE_ON

    if not await _poll_until(_art_mode_is_on, max_wait=_ART_MODE_MAX_WAIT, label="ensure art mode"):
        raise FrameArtUploadError(f"TV art mode not confirmed after {_ART_MODE_MAX_WAIT}s")


def _log_file_details(file_path: Path, file_size: int) -> None:
    size_mb = file_size / (1024 * 1024)
    _LOGGER.info("Preparing upload of %s (%.2f MB)", file_path.name, size_mb)

    if size_mb > _LARGE_FILE_MB:
        _LOGGER.warning(
            "File %.2f MB is large; Samsung Frame TVs may timeout. Consider resizing to < %.1f MB",
            size_mb,
            _WARN_FILE_MB,
        )
    elif size_mb > _WARN_FILE_MB:
        _LOGGER.info("File %.2f MB; expect longer upload times", size_mb)



def _token_path(ip: str) -> Path:
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    # Match flow_utils.safe_token_filename behavior: replace all non-alphanumeric with _
    safe_ip = re.sub(r"[^A-Za-z0-9]+", "_", ip)
    return TOKEN_DIR / f"{safe_ip}.token"


async def _get_brightness_value(art: SamsungTVAsyncArt) -> int:
    try:
        data = await art.get_brightness()
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Unable to read brightness: {err}") from err

    if not data:
        raise FrameArtUploadError("TV did not return a brightness response")

    # get_brightness() returns the parsed response data dict.
    # The brightness value is in data["value"].
    value = data.get("value")
    if value is None:
        _LOGGER.debug(f"Brightness response missing 'value' key. Response: {data}")
        raise FrameArtUploadError(f"Brightness response missing 'value' field")

    return int(value)


async def _set_brightness_value(art: SamsungTVAsyncArt, brightness: int) -> None:
    try:
        await art.set_brightness(brightness)
    except Exception as err:  # pylint: disable=broad-except
        raise FrameArtUploadError(f"Unable to set brightness {brightness}: {err}") from err


def delete_token(ip: str) -> None:
    """Delete the token file for the given IP address."""
    token_path = _token_path(ip)
    if token_path.exists():
        try:
            token_path.unlink()
            _LOGGER.info("Deleted token file for %s", ip)
        except OSError as err:
            raise FrameArtError(f"Failed to delete token file for {ip}: {err}") from err
    else:
        _LOGGER.info("No token file found for %s", ip)


async def _poll_until(
    check: Callable[[], Awaitable[bool]],
    *,
    max_wait: float,
    interval: float = _POLL_INTERVAL,
    label: str = "",
) -> bool:
    """Poll check() until it returns True or max_wait elapses.

    Checks immediately, then every `interval` seconds.  Returns True if the
    check passed, False on timeout.  Logs timing for diagnostics.
    """
    loop = asyncio.get_event_loop()
    start = loop.time()
    attempt = 0
    while True:
        attempt += 1
        try:
            if await check():
                elapsed = loop.time() - start
                _LOGGER.debug(
                    "Poll '%s' succeeded on attempt %d after %.1fs",
                    label, attempt, elapsed,
                )
                return True
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("Poll '%s' attempt %d error: %s", label, attempt, err)

        elapsed = loop.time() - start
        if elapsed >= max_wait:
            _LOGGER.debug(
                "Poll '%s' timed out after %d attempts (%.1fs)",
                label, attempt, elapsed,
            )
            return False
        await asyncio.sleep(min(interval, max_wait - elapsed))


async def _wait_with_countdown(seconds: float, msg: str) -> None:
    """Wait for specified seconds while logging a countdown inline."""
    _LOGGER.info(f"{msg} ({seconds}s)")

    # Ensure directory exists
    try:
        if not PROGRESS_LOG_FILE.parent.exists():
            if str(PROGRESS_LOG_FILE).startswith("/config"):
                PROGRESS_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    # If we can't write to file, just sleep
    if not PROGRESS_LOG_FILE.parent.exists():
        await asyncio.sleep(seconds)
        return

    try:
        timestamp = datetime.now().strftime("%H:%M:%S")
        with open(PROGRESS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{timestamp}] {msg} ")
            f.flush()

            remaining = int(seconds)
            while remaining > 0:
                f.write(f"{remaining}... ")
                f.flush()
                await asyncio.sleep(1)
                remaining -= 1

            f.write("Done.\n")
    except Exception:
        # Fallback if file operations fail
        await asyncio.sleep(seconds)
