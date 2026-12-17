"""Upload the next image in the seconds between the screen going off and the TV falling asleep.

The TV stays reachable for 20-25 s after its screen goes off, and an upload takes 4-10 s.
That is a race, so this is an extra chance, not the plan: the next image is normally uploaded
while the screen is on, and is again at the next screen-on if this one fails.

- One attempt, given up _END seconds after the screen went off; if it fails, the connection
  is dropped.
- Never sends Wake-on-LAN, which would light the screen.
- Not during a return to art mode, which needs the connection to itself; one that starts
  meanwhile stops the upload.

Each attempt is one JSON line in /config/frame_art/logs/sleep_uploads.log.  started, sent and
ended are seconds after the screen went off: when we set out to upload, when the image was
ready to go to the TV (null: it never was), and when it was over.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import frame_tv
from .screen_off_log import append_line

_LOGGER = logging.getLogger(__name__)

_LATEST_START = 15  # seconds after the screen went off
_END = 30           # seconds after the screen went off
_LEAST_TIME = 3     # seconds; with less left than this, don't begin sending


class SleepUpload:
    """One attempt."""

    def __init__(self, entry_data: dict[str, Any], tv_id: str, tv_name: str, since_off: float) -> None:
        self._entry_data = entry_data
        self._tv_id = tv_id
        self._off_at = time.monotonic() - since_off
        self._entry: dict[str, Any] = {
            "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "tv": tv_name,
            "result": None,
            "started": round(since_off, 1),
            "sent": None,
            "ended": None,
            "error": None,
        }

    def _since_off(self) -> float:
        return round(time.monotonic() - self._off_at, 1)

    async def async_upload(self, client: Any, path: str, mac: str | None, matte: str | None) -> str:
        """Send the image.  Returns its content_id; raises FrameArtError."""
        self._entry["sent"] = self._since_off()
        try:
            if self._tv_id in self._entry_data.get("art_mode_return", {}):
                raise frame_tv.FrameArtUploadError("The TV is being returned to art mode")
            status = self._entry_data.get("tv_status_cache", {}).get(self._tv_id, {})
            if status.get("screen_on") is True:  # somebody came back: nothing to race
                return await frame_tv.upload_to_tv_only(client, path, mac_address=mac, matte=matte)
            left = _END - self._since_off()
            if left < _LEAST_TIME:
                raise frame_tv.FrameArtUploadError("The image was ready too late")
            return await frame_tv.upload_before_sleep(
                client, path, left, mac_address=mac, matte=matte
            )
        except frame_tv.FrameArtError as err:
            self._entry["error"] = str(err)
            raise

    async def async_log(self, hass: Any, ok: bool) -> None:
        """Write the log line."""
        self._entry.update(result="ok" if ok else "failed", ended=self._since_off())
        line = json.dumps(self._entry, ensure_ascii=False)
        _LOGGER.info("Upload before sleep: %s", line)
        path = Path(hass.config.path("frame_art/logs/sleep_uploads.log"))
        try:
            await hass.async_add_executor_job(append_line, path, line)
        except OSError as err:
            _LOGGER.warning("Could not write the sleep upload log: %s", err)


def begin(entry_data: dict[str, Any], tv_id: str, tv_name: str) -> SleepUpload | None:
    """Start an attempt if the screen went off just now, else None."""
    if entry_data.get("tv_status_cache", {}).get(tv_id, {}).get("screen_on") is not False:
        return None
    if tv_id in entry_data.get("art_mode_return", {}):
        return None
    recorder = entry_data.get("screen_off_recorder")
    since_off = recorder.seconds_since_off(tv_id) if recorder else None
    if since_off is None or since_off > _LATEST_START:
        return None
    return SleepUpload(entry_data, tv_id, tv_name, since_off)
