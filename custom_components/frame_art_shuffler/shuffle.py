"""Shuffle and upload helpers for Frame Art Shuffler.

This module centralizes all artwork uploads so we can enforce a per-TV
"only one upload at a time" guarantee. Any future feature that uploads an
image to a Frame TV **must** call :func:`async_guarded_upload` (either
directly or indirectly via :func:`async_shuffle_tv`) to ensure we never
run overlapping transfers for the same device.
"""
from __future__ import annotations

import asyncio
import time
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .activity import log_activity
from .config_entry import (
    get_tv_device,
    get_active_tagset_name,
    get_effective_tags,
    get_tagset_fingerprint,
    get_tv_config,
)
from .const import (
    CONF_WAKE_TO_STAGE,
    CONF_CALENDAR_SUPPRESS_MOODS,
    CONF_MOOD_OVERRIDES,
    CONF_MOOD_OVERRIDE_EXPIRY,
    CONF_MOOD_SENSOR,
    DOMAIN,
)
from .recheck import async_check_eligible, picture_for_check, web_picture
from .sleep_upload import begin as begin_sleep_upload
from .frame_tv import (
    FrameArtError,
    select_and_cleanup,
    set_art_on_tv_deleteothers,
    upload_to_tv_only,
)

_LOGGER = logging.getLogger(__name__)

UploadWork = Callable[[], Awaitable[Any]]


def _resolve_active_moods(hass: HomeAssistant, tv_config: dict[str, Any]) -> list[str]:
    """Return the list of active mood IDs for a TV at the current moment.

    Merges two sources:
    - Sensor moods: read from the HA entity bound as mood_sensor (if any).
      Supports comma-separated string state or attribute 'moods' list.
    - Override moods: manually activated via the activate_mood service,
      subject to optional expiry.
    """
    if tv_config.get(CONF_CALENDAR_SUPPRESS_MOODS):
        return []

    mood_sensor = tv_config.get(CONF_MOOD_SENSOR, "")
    sensor_moods: list[str] = []
    if mood_sensor:
        state = hass.states.get(mood_sensor)
        if state and state.state not in ("unavailable", "unknown", ""):
            mood_attr = state.attributes.get("moods")
            if isinstance(mood_attr, list):
                sensor_moods = [str(m).strip() for m in mood_attr if m]
            else:
                sensor_moods = [m.strip() for m in state.state.split(",") if m.strip()]

    override_moods: list[str] = list(tv_config.get(CONF_MOOD_OVERRIDES) or [])
    expiry_str = tv_config.get(CONF_MOOD_OVERRIDE_EXPIRY)
    if expiry_str and override_moods:
        try:
            expiry = datetime.fromisoformat(expiry_str)
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > expiry:
                override_moods = []
        except Exception:
            override_moods = []

    seen: set[str] = set()
    result: list[str] = []
    for m in sensor_moods + override_moods:
        if m not in seen:
            seen.add(m)
            result.append(m)
    return result


def _write_artwork_sensor_log(log_path: Path, tv_name: str, content_id: str, source_type: str, metadata: dict) -> None:
    """Append one line to the artwork sensor update log (blocking; run via executor)."""
    import os
    os.makedirs(log_path.parent, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    title = metadata.get("title", "")
    creator = metadata.get("creator_name", metadata.get("creator", ""))
    keys = [k for k, v in metadata.items() if v not in (None, "", [])]
    line = f"{ts} | {tv_name} | {content_id[:8]} | {source_type} | title={title!r} creator={creator!r} keys={keys}\n"
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(line)


async def _build_local_sensor_meta(
    entry_data: dict[str, Any],
    filename: str,
    tags: list[str],
) -> dict[str, Any]:
    """Build sensor metadata for a local image.

    Starts with filename + tags, then augments with any custom attributes
    (title, artist, year, medium, etc.) from the image cache.
    """
    meta: dict[str, Any] = {"filename": filename, "tags": tags}
    cache = entry_data.get("image_cache")
    if cache:
        try:
            image_meta = await cache.get_image(filename)
            if image_meta:
                for k, v in (image_meta.get("attributes") or {}).items():
                    if v is not None and v != "":
                        meta[k] = v
                for k, v in (image_meta.get("resolvedEntityAttributes") or {}).items():
                    if v is not None and v != "":
                        meta[k] = v
        except Exception:
            pass
    return meta
SkipCallback = Callable[[], None]
StatusCallback = Callable[[str, str], None]


# WoL ~45s + 3 retries × ~30s = ~135s worst case for a healthy upload; cap at 150s.
_GUARDED_UPLOAD_TIMEOUT = 150


async def async_guarded_upload(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    action: str,
    work: UploadWork,
    on_skip: SkipCallback | None = None,
) -> Any:
    """Run an upload while preventing concurrent uploads for the same TV."""
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if not data:
        return await work()

    upload_flags: set[str] = data.setdefault("upload_in_progress", set())

    if tv_id in upload_flags:
        tv_config = get_tv_config(entry, tv_id) or {}
        tv_name = tv_config.get("name", tv_id)
        _LOGGER.info(
            "Skipping %s for %s: another upload is still running", action, tv_name
        )
        if on_skip:
            on_skip()
        return None

    upload_flags.add(tv_id)
    try:
        try:
            async with asyncio.timeout(_GUARDED_UPLOAD_TIMEOUT):
                return await work()
        except TimeoutError as err:
            tv_config = get_tv_config(entry, tv_id) or {}
            tv_name = tv_config.get("name", tv_id)
            _LOGGER.warning(
                "Upload for %s (%s) timed out after %ss — art channel may be stale",
                tv_name, tv_id, _GUARDED_UPLOAD_TIMEOUT,
            )
            raise FrameArtError(
                f"Upload for {tv_name} timed out after {_GUARDED_UPLOAD_TIMEOUT}s "
                "— art channel may be stale; try again"
            ) from err
    finally:
        upload_flags.discard(tv_id)
        data["last_upload_cleared_at"] = asyncio.get_event_loop().time()


async def _async_select_image(
    hass: HomeAssistant,
    manager_url: str,
    tagset_name: str | None,
    current_image: str | None,
    tv_name: str,
    recent_images: set[str] | None = None,
    active_moods: list[str] | None = None,
) -> tuple[dict[str, Any] | None, int, str | None, int, bool]:
    """Call the manager add-on to select a random image.

    Returns the same 5-tuple as the old _select_random_image:
        (image_dict, eligible_count, selected_tag, fresh_count, used_fallback)
    image_dict is None when no eligible images exist.
    image_dict has {"_web_sources": True, "_virtual_tag_id": ...} for web sources.
    active_moods is the list of mood IDs currently active for this TV.
    """
    session = async_get_clientsession(hass)
    payload: dict[str, Any] = {
        "tagsetName": tagset_name,
        "currentImage": current_image,
        "recentImages": list(recent_images) if recent_images else [],
        "activeMoods": active_moods or [],
    }
    try:
        async with asyncio.timeout(10):
            resp = await session.post(
                f"{manager_url}/api/shuffle/select", json=payload
            )
            data = await resp.json()
    except Exception as err:
        raise FrameArtError(f"Shuffle select API call failed for {tv_name}: {err}") from err

    result_type = data.get("type")
    eligible_count = data.get("eligibleCount", 0)

    if result_type == "none":
        _LOGGER.warning("No eligible images for %s (eligibleCount=0)", tv_name)
        return None, eligible_count, None, 0, False

    if result_type == "web_source":
        return (
            {
                "_web_sources": True,
                "_virtual_tag_id": data.get("virtualTagId"),
                "_mood_keyword": data.get("moodKeyword"),
            },
            eligible_count,
            data.get("selectedTag"),
            0,
            False,
        )

    # Library image
    return (
        data,
        eligible_count,
        data.get("selectedTag"),
        data.get("freshCount", 0),
        data.get("usedFallback", False),
    )




async def _async_trigger_prefetch(
    hass: HomeAssistant,
    manager_url: str,
    device_id: str,
    virtual_tag_id: str | None = None,
    tv_orientation: str | None = None,
    active_moods: list[str] | None = None,
) -> None:
    """Fire-and-forget: ask the add-on to pre-fetch the next image for a device."""
    session = async_get_clientsession(hass)
    payload: dict[str, Any] = {}
    if virtual_tag_id:
        payload["virtualTagId"] = virtual_tag_id
    if tv_orientation:
        payload["tvOrientation"] = tv_orientation
    if active_moods:
        payload["activeMoods"] = active_moods
    try:
        async with asyncio.timeout(10):
            await session.post(
                f"{manager_url}/api/web-sources/prefetch/{device_id}",
                json=payload,
            )
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("Pre-fetch trigger failed for device %s (non-fatal): %s", device_id, err)


def _web_source_failure(
    entry_data: dict[str, Any], tv_id: str, tv_name: str, default: str, detail: Any,
) -> str:
    """Describe a failed fetch-and-send call, blaming the TV when the TV failed.

    The add-on fetches the image and then calls our send_image service to upload
    it.  If that upload failed, send_image recorded the real error; report it
    instead of the add-on's generic HTTP 500.  If the TV upload is still running
    when our call times out, say so rather than blaming the web source.
    """
    detail_text = str(detail) or type(detail).__name__
    tv_error = entry_data.get("send_image_errors", {}).pop(tv_id, None)
    if tv_error:
        return f"TV upload failed for {tv_name}: {tv_error}"
    if tv_id in entry_data.get("upload_in_progress", set()):
        return f"TV upload still running for {tv_name} when the web source call gave up ({detail_text})"
    return f"{default} for {tv_name}: {detail_text}"


async def _async_web_source_send(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    tv_name: str,
    entry_data: dict[str, Any],
    *,
    select: bool = True,
    screen_on: bool = True,
    virtual_tag_id: str | None = None,
    matte: str | None = None,
    matching_count: int = 0,
    selected_tag: str | None = None,
    active_moods: list[str] | None = None,
    mood_keyword: str | None = None,
    _notify: Callable[[str, str], None] | None = None,
) -> dict[str, Any] | None:
    """Call the Frame Art Manager add-on to fetch and send a web source image.

    When select=True: fetches, uploads, selects on TV, updates activity/cache/signals.
    When select=False: fetches, uploads only. Returns metadata for staging.

    Returns a dict with response data, or None on failure (select=False only).
    Raises FrameArtError on failure when select=True.
    """
    device = get_tv_device(hass, entry.entry_id, tv_id)
    if not device:
        if select:
            raise FrameArtError(f"Could not find HA device for TV '{tv_name}' (id: {tv_id})")
        _LOGGER.warning("pre-upload: no HA device for TV '%s'", tv_name)
        return None

    frame_art_manager_url = entry.data.get("frame_art_manager_url", "http://localhost:8099")
    session = async_get_clientsession(hass)

    payload: dict[str, Any] = {"deviceId": device.id, "select": select}
    if select:
        payload["screenOn"] = screen_on
    if virtual_tag_id:
        payload["virtualTagId"] = virtual_tag_id
    if active_moods:
        payload["activeMoods"] = active_moods
    if mood_keyword:
        payload["moodKeyword"] = mood_keyword
    if matte:
        payload["matte"] = matte

    # NOTE: Do NOT set upload_in_progress here.  The add-on calls back into
    # the send_image service, which runs under async_guarded_upload and sets
    # the flag for the actual TV WebSocket operation.  Setting it here would
    # cause send_image to see the flag already set and immediately 500.
    # send_image (called back by the add-on) records its failure here; see
    # _web_source_failure.  Clear any stale one from an earlier call.
    send_image_errors = entry_data.setdefault("send_image_errors", {})
    send_image_errors.pop(tv_id, None)
    try:
        async with asyncio.timeout(65 if select else 120):
            resp = await session.post(
                f"{frame_art_manager_url}/api/web-sources/fetch-and-send",
                json=payload,
            )
            data = await resp.json()
    except Exception as err:
        message = _web_source_failure(entry_data, tv_id, tv_name, "Web source API call failed", err)
        if select:
            raise FrameArtError(message) from err
        _LOGGER.warning("pre-upload: %s", message)
        return None

    if not data.get("success"):
        error_msg = data.get("error", "Unknown error")
        message = _web_source_failure(entry_data, tv_id, tv_name, "Web source fetch failed", error_msg)
        if select:
            raise FrameArtError(message)
        _LOGGER.warning("pre-upload: %s", message)
        return None

    if select:
        # Update activity, cache, signals
        art_metadata = data.get("metadata", {})
        title = art_metadata.get("title") or "Unknown"
        source = art_metadata.get("source") or "web source"
        log_activity(hass, entry.entry_id, tv_id, "shuffle", f"Web source selected: \"{title}\" from {source}")

        display_log = entry_data.get("display_log")
        if display_log:
            now_log = datetime.now(timezone.utc)
            display_log.note_display_start(
                tv_id=tv_id,
                tv_name=tv_name,
                filename=f"web:{source}/{title}",
                tags=[selected_tag] if selected_tag else [],
                source="shuffle",
                shuffle_mode=None,
                started_at=now_log,
                tagset_name=get_active_tagset_name(entry, tv_id),
                source_url=art_metadata.get("artworkUrl"),
            )

        now = datetime.now(timezone.utc)
        shuffle_cache = entry_data.setdefault("shuffle_cache", {})
        shuffle_cache[tv_id] = {
            "current_image": None,
            "current_matte": None,
            "current_filter": None,
            "matching_image_count": matching_count,
            "last_shuffle_timestamp": now.isoformat(),
            "selected_tag": selected_tag,
            "web_source": True,
            "picture": web_picture(
                data.get("virtualTagId") or virtual_tag_id, selected_tag,
                art_metadata, data.get("artworkMetadata"),
            ),
        }

        signal = f"{DOMAIN}_shuffle_{entry.entry_id}_{tv_id}"
        async_dispatcher_send(hass, signal)

        if coordinator := entry_data.get("coordinator"):
            await coordinator.async_set_active_image(tv_id, None, is_shuffle=True)

        # Augment the artwork sensor with cache_file so entity_picture works
        artwork_sensor = entry_data.get("artwork_sensors", {}).get(tv_id)
        cache_file = data.get("cacheFile")
        if artwork_sensor and cache_file:
            artwork_sensor.set_cache_file(cache_file)
            artwork_sensor.async_write_ha_state()

        if _notify:
            _notify("success", f"Web source selected: {title}")

        # Kick off background pre-fetch so the NEXT shuffle can skip the
        # fetch+process overhead.  Fire-and-forget.
        # The add-on stores the pre-fetch keyed by (config fingerprint + activeMoods);
        # at use-time only the moods are checked, not the specific keyword.
        used_virtual_tag_id = data.get("virtualTagId") or virtual_tag_id
        if used_virtual_tag_id or active_moods:
            hass.async_create_background_task(
                _async_trigger_prefetch(
                    hass, frame_art_manager_url, device.id,
                    used_virtual_tag_id,
                    active_moods=active_moods,
                ),
                name=f"prefetch_{tv_id}",
            )

    return {
        "content_id": data.get("contentId"),
        "metadata": data.get("metadata", {}),
        "artwork_metadata": data.get("artworkMetadata", {}),
        "source_id": data.get("sourceId"),
        "virtual_tag_id": data.get("virtualTagId"),
        "cache_file": data.get("cacheFile"),
    }


async def _async_fast_path_shuffle(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    tv_name: str,
    staged: dict[str, Any],
    entry_data: dict[str, Any],
    _notify: Callable[[str, str], None],
    *,
    screen_on: bool = True,
    reason: str = "manual",
    recent_images: set[str] | None = None,
    background: bool = False,
) -> bool:
    """Execute a fast-path shuffle using a pre-uploaded staged image.

    Calls select_and_cleanup to display the staged image without re-uploading.
    Updates sensors, activity, display log — same as a full shuffle.
    Returns True on success, False if the staged image could not be selected.
    """
    content_id = staged["content_id"]
    tv_config = get_tv_config(entry, tv_id)
    tv_mac = tv_config.get("mac") if tv_config else None

    client = entry_data.get("art_clients", {}).get(tv_id)
    if client is None:
        _LOGGER.warning("fast-path: no art client for %s", tv_name)
        return False

    photo_filter = staged.get("photo_filter")

    # Guard against concurrent TV WebSocket operations (e.g. two rapid button
    # presses).  Two concurrent select_and_cleanup calls share the same WebSocket
    # connection and produce interleaved responses that confuse the art channel.
    async def _do_select() -> bool:
        try:
            return await select_and_cleanup(
                client,
                content_id,
                screen_on=screen_on,
                mac_address=tv_mac,
                photo_filter=photo_filter,
                background=background,
                debug=False,
            )
        except Exception as err:
            _LOGGER.warning("fast-path: select_and_cleanup failed for %s: %s", tv_name, err)
            return False

    def _on_skip() -> None:
        _LOGGER.info(
            "fast-path: skipping %s for %s — another upload already in progress",
            content_id, tv_name,
        )

    result = await async_guarded_upload(
        hass, entry, tv_id, "fast-path shuffle", _do_select, on_skip=_on_skip,
    )
    if not result:
        return False

    # --- Update sensors, cache, activity (mirrors full-path _perform_upload) ---
    now = datetime.now(timezone.utc)
    shuffle_cache = entry_data.setdefault("shuffle_cache", {})
    tagset_cache = entry_data.get("tagset_cache")
    tagsets = (tagset_cache.get_all() or None) if tagset_cache else None
    include_tags, _ = get_effective_tags(entry, tv_id, tagsets=tagsets)

    if staged.get("source_type") == "web_source":
        # Promote staged cache → display cache on the add-on so the artwork
        # page serves the correct image for what's now on the TV.
        promote_cache_file = None
        device = get_tv_device(hass, entry.entry_id, tv_id)
        if device:
            frame_art_manager_url = entry.data.get(
                "frame_art_manager_url", "http://localhost:8099",
            )
            session = async_get_clientsession(hass)
            try:
                async with asyncio.timeout(10):
                    promote_resp = await session.post(
                        f"{frame_art_manager_url}/api/web-sources/cache/{device.id}/promote",
                    )
                    promote_data = await promote_resp.json()
                    promote_cache_file = promote_data.get("cacheFile")
            except Exception as err:
                _LOGGER.warning("fast-path: cache promote failed for %s: %s", tv_name, err)

        art_metadata = staged.get("metadata", {})
        title = art_metadata.get("title") or "Unknown"
        source = art_metadata.get("source") or "web source"
        activity_msg = f"Web source displayed (fast): \"{title}\" from {source}"
        log_activity(hass, entry.entry_id, tv_id, "shuffle", activity_msg)

        # Update artwork info sensor with mapped HA metadata (rich fields)
        artwork_metadata = staged.get("artwork_metadata", {})
        artwork_sensor = entry_data.get("artwork_sensors", {}).get(tv_id)
        if artwork_sensor and content_id:
            _meta = artwork_metadata or art_metadata
            _LOGGER.debug(
                "Artwork sensor update [%s] content_id=%s source=web_source(fast) title=%r creator=%r keys=%s",
                tv_id, content_id[:8],
                _meta.get("title", ""),
                _meta.get("creator_name", _meta.get("creator", "")),
                [k for k, v in _meta.items() if v not in (None, "", [])],
            )
            artwork_sensor.set_artwork(content_id, _meta, source_type="web_source")
            if promote_cache_file:
                artwork_sensor.set_cache_file(promote_cache_file)
            artwork_sensor.async_write_ha_state()
            log_path = Path(hass.config.path("frame_art/logs/artwork_sensor.log"))
            await hass.async_add_executor_job(
                _write_artwork_sensor_log, log_path, tv_id, content_id, "web_source(fast)", _meta
            )

        shuffle_cache[tv_id] = {
            "current_image": None,
            "current_matte": None,
            "current_filter": None,
            "matching_image_count": 0,
            "last_shuffle_timestamp": now.isoformat(),
            "selected_tag": staged.get("selected_tag"),
            "web_source": True,
            "picture": picture_for_check(staged),
        }

        signal = f"{DOMAIN}_shuffle_{entry.entry_id}_{tv_id}"
        async_dispatcher_send(hass, signal)

        if coordinator := entry_data.get("coordinator"):
            await coordinator.async_set_active_image(tv_id, None, is_shuffle=True)

        display_log = entry_data.get("display_log")
        if display_log:
            art_meta = staged.get("artwork_metadata") or staged.get("metadata", {})
            display_log.note_display_start(
                tv_id=tv_id,
                tv_name=tv_name,
                filename=f"web:{source}/{title}",
                tags=[staged.get("selected_tag")] if staged.get("selected_tag") else [],
                source="shuffle",
                shuffle_mode=reason,
                started_at=now,
                tagset_name=get_active_tagset_name(entry, tv_id),
                source_url=art_meta.get("artworkUrl"),
            )

        _notify("success", f"Web source displayed (fast): {title}")
    else:
        image_filename = staged.get("filename", "unknown")
        image_data = staged.get("image_data", {})
        image_matte = staged.get("matte")
        image_filter = staged.get("photo_filter")
        selected_tag = staged.get("selected_tag")

        # Update artwork info sensor
        artwork_sensor = entry_data.get("artwork_sensors", {}).get(tv_id)
        if artwork_sensor and content_id:
            sensor_meta = await _build_local_sensor_meta(
                entry_data, image_filename, list(image_data.get("tags", []))
            )
            _LOGGER.debug(
                "Artwork sensor update [%s] content_id=%s source=local(staged) filename=%r",
                tv_id, content_id[:8], image_filename,
            )
            artwork_sensor.set_artwork(content_id, sensor_meta, source_type="local")
            artwork_sensor.async_write_ha_state()
            log_path = Path(hass.config.path("frame_art/logs/artwork_sensor.log"))
            await hass.async_add_executor_job(
                _write_artwork_sensor_log, log_path, tv_id, content_id, "local(staged)", sensor_meta
            )

        shuffle_cache[tv_id] = {
            "current_image": image_filename,
            "current_matte": image_matte,
            "current_filter": image_filter,
            "matching_image_count": 0,
            "last_shuffle_timestamp": now.isoformat(),
            "selected_tag": selected_tag,
            "picture": picture_for_check(staged),
        }

        activity_msg = f"Shuffled to {image_filename} (fast path)"
        log_activity(hass, entry.entry_id, tv_id, "shuffle", activity_msg)

        signal = f"{DOMAIN}_shuffle_{entry.entry_id}_{tv_id}"
        async_dispatcher_send(hass, signal)

        if coordinator := entry_data.get("coordinator"):
            await coordinator.async_set_active_image(tv_id, image_filename, is_shuffle=True)

        display_log = entry_data.get("display_log")
        if display_log:
            tagset_name = get_active_tagset_name(entry, tv_id, tagsets=tagsets)
            display_log.note_display_start(
                tv_id=tv_id,
                tv_name=tv_name,
                filename=image_filename,
                tags=list(image_data.get("tags", [])),
                source="shuffle",
                shuffle_mode=reason,
                started_at=now,
                tv_tags=include_tags if include_tags else None,
                matte=image_matte,
                photo_filter=image_filter,
                tagset_name=tagset_name,
            )

        _notify("success", f"Shuffled to {image_filename} (fast)")

    # Sync brightness (same as full path)
    if screen_on:
        async_sync_brightness = entry_data.get("async_sync_brightness_after_shuffle")
        if async_sync_brightness:
            try:
                await async_sync_brightness(tv_id)
            except Exception as err:
                _LOGGER.warning("Post-shuffle brightness sync failed for %s: %s", tv_name, err)

    # Clear any pending-reshuffle flag — this shuffle counts as the retry.
    entry_data.get("pending_reshuffles", set()).discard(tv_id)
    return True


def _screen_known_on(entry_data: dict[str, Any], tv_id: str) -> bool:
    """True only when the last screen poll saw the screen on (REST PowerState 'on').

    The TV goes from screen-off to deep sleep in roughly 20-25 s, and no Wake-on-LAN
    packet can bring it back without lighting the screen (see
    docs/POWER_COMMAND_RELIABILITY.md).  Anything that needs to upload therefore only
    runs while the screen is known to be on.
    """
    status = entry_data.get("tv_status_cache", {}).get(tv_id, {})
    return status.get("screen_on") is True


async def _async_pre_upload_next(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    entry_data: dict[str, Any],
) -> None:
    """Background task: select and pre-upload the next image for fast-path shuffle.

    Runs after each shuffle completes, and again when the screen comes on if nothing
    is staged (see async_stage_on_screen_on).  Stores the result in
    entry_data["staged_images"][tv_id] for use by the next shuffle.

    Staging happens while the screen is on.  After a shuffle that runs at screen-off (the
    Shuffle button, pressed by an automation as the screen turns off) there is one try at
    beating the TV into deep sleep (sleep_upload.py); failing that, it waits for the next
    screen-on.
    """
    tv_config = get_tv_config(entry, tv_id)
    if not tv_config:
        return
    tv_name = tv_config.get("name", tv_id)

    # Abort if a full upload is already running for this TV.  Pre-upload uses the
    # same TVConnectionManager as the full-path shuffle — concurrent WebSocket
    # operations on the same connection cause interleaved responses and failures.
    if tv_id in entry_data.get("upload_in_progress", set()):
        _LOGGER.debug("pre-upload: skipping for %s — upload already in progress", tv_name)
        return

    sleep_upload = None
    if not _screen_known_on(entry_data, tv_id):
        sleep_upload = begin_sleep_upload(entry_data, tv_id, tv_name)
    if not sleep_upload and not _screen_known_on(entry_data, tv_id):
        _LOGGER.debug("pre-upload: deferred for %s until the screen is on", tv_name)
        return

    # One pre-upload per TV at a time: a reshuffle's own pre-upload and the
    # screen-on staging hook can otherwise start together on the same connection.
    running = entry_data.setdefault("pre_upload_running", set())
    if tv_id in running:
        _LOGGER.debug("pre-upload: skipping for %s — a pre-upload is already running", tv_name)
        return
    running.add(tv_id)
    if sleep_upload:
        entry_data.setdefault("sleep_uploads", {})[tv_id] = sleep_upload
    try:
        await _async_pre_upload_next_inner(hass, entry, tv_id, entry_data, tv_config)
    finally:
        running.discard(tv_id)
        if sleep_upload:
            entry_data["sleep_uploads"].pop(tv_id, None)
    staged = tv_id in entry_data.get("staged_images", {})
    if sleep_upload:
        await sleep_upload.async_log(hass, staged)
        if not staged and _screen_known_on(entry_data, tv_id):
            # Somebody came back meanwhile, and the staging due then was held off by this.
            await _async_pre_upload_next(hass, entry, tv_id, entry_data)
            return
    if staged:
        hass.async_create_background_task(
            _async_choose_next(hass, entry, tv_id, entry_data, tv_config),
            f"choose-next-{tv_id}",
        )


async def _async_choose_next(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    entry_data: dict[str, Any],
    tv_config: dict[str, Any],
) -> None:
    """Choose the image after the staged one, and have the add-on download it if need be.

    The next pre-upload then starts sending at once, which is what lets one at screen-off
    beat the TV falling asleep (see sleep_upload.py).
    """
    tv_name = tv_config.get("name", tv_id)
    staged = entry_data.get("staged_images", {}).get(tv_id) or {}
    try:
        chosen = await _async_select_next(
            hass, entry, tv_id, entry_data, tv_config, staged.get("filename")
        )
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.debug("pre-upload: could not choose ahead for %s: %s", tv_name, err)
        return
    image = chosen["image"]
    if not image:
        return
    entry_data.setdefault("next_choice", {})[tv_id] = chosen
    if image.get("_web_sources") and (image.get("_virtual_tag_id") or chosen["moods"]):
        device = get_tv_device(hass, entry.entry_id, tv_id)
        if device:
            await _async_trigger_prefetch(
                hass,
                entry.data.get("frame_art_manager_url", "http://localhost:8099"),
                device.id,
                image.get("_virtual_tag_id"),
                active_moods=chosen["moods"],
            )


async def _async_select_next(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    entry_data: dict[str, Any],
    tv_config: dict[str, Any],
    current_image: str | None,
) -> dict[str, Any]:
    """Select an image for staging, with what it was selected for."""
    # Ensure loaded first: handles startup race where the manager add-on starts
    # after HA and the initial TagsetCache fetch failed silently.
    tagset_cache = entry_data.get("tagset_cache")
    if tagset_cache:
        await tagset_cache.async_ensure_loaded()
    tagsets = (tagset_cache.get_all() or None) if tagset_cache else None
    # Moods mirror _async_shuffle_tv_inner.
    moods = _resolve_active_moods(hass, tv_config)
    fingerprint = get_tagset_fingerprint(entry, tv_id, tagsets=tagsets)

    ahead = entry_data.get("next_choice", {}).pop(tv_id, None)
    if ahead and ahead["fingerprint"] == fingerprint and ahead["moods"] == moods:
        return ahead

    image, _count, tag, _fresh, _fallback = await _async_select_image(
        hass,
        entry.data.get("frame_art_manager_url", "http://localhost:8099"),
        get_active_tagset_name(entry, tv_id, tagsets=tagsets),
        current_image,
        tv_config.get("name", tv_id),
        None,  # No recency filtering for pre-upload
        active_moods=moods,
    )
    return {"image": image, "tag": tag, "fingerprint": fingerprint, "moods": moods}


# Staging retry while the screen stays on: first retry after this long, doubling
# up to the maximum.  Covers a pre-upload that failed (e.g. HA's API not ready
# right after a restart, a TV upload error) while the screen never turned off.
_STAGE_RETRY_START = 60   # seconds
_STAGE_RETRY_MAX = 900    # seconds


_PENDING_RESHUFFLE_DELAY = 5  # seconds: let a shuffle that woke the TV finish first


async def async_reshuffle_if_pending(hass: HomeAssistant, entry: Any, tv_id: str) -> None:
    """The screen came on, and a change meant for it while it was off never reached the TV.

    For example the TV could not be reached when a tagset change or recheck.py tried to
    replace the picture on it.  Replace it now: late, but as soon as possible.  A shuffle
    that is itself waking the TV clears the flag first.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    if tv_id not in entry_data.get("pending_reshuffles", set()):
        return
    await asyncio.sleep(_PENDING_RESHUFFLE_DELAY)
    pending = entry_data.get("pending_reshuffles", set())
    busy = tv_id in entry_data.get("upload_in_progress", set()) or tv_id in entry_data.get(
        "pre_upload_running", set()
    )
    if tv_id not in pending or busy:
        return
    pending.discard(tv_id)
    tv_name = (get_tv_config(entry, tv_id) or {}).get("name", tv_id)
    _LOGGER.info("Screen on: shuffling %s for a change made while it was unreachable", tv_name)
    await async_shuffle_tv(hass, entry, tv_id, reason="pending_reshuffle", recent_images=None)


def async_stage_on_screen_on(
    hass: HomeAssistant, entry: Any, tv_id: str, *, transition: bool = True,
) -> None:
    """Make sure an image is staged while the screen is on.

    Called by the screen poll on every cycle while the screen is on, with
    transition=True on the cycle where it turned on.  If nothing usable is
    staged (deferred at screen-off, an earlier pre-upload failed, or the tagset
    changed), stage the next image while the TV is awake: at once on the
    transition, otherwise on a backoff so a failure is retried without hammering
    the TV or the add-on.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    retries = entry_data.setdefault("stage_retry", {})
    staged = entry_data.get("staged_images", {}).get(tv_id)
    if staged:
        tagset_cache = entry_data.get("tagset_cache")
        tagsets = (tagset_cache.get_all() or None) if tagset_cache else None
        if staged.get("tagset_fingerprint") == get_tagset_fingerprint(entry, tv_id, tagsets=tagsets):
            retries.pop(tv_id, None)
            return

    # Staging or an upload already under way: let it finish before judging.
    if tv_id in entry_data.get("pre_upload_running", set()) or tv_id in entry_data.get(
        "upload_in_progress", set()
    ):
        return

    now = time.monotonic()
    state = retries.get(tv_id)
    if transition:
        delay = _STAGE_RETRY_START
    elif state is None:
        # Nothing staged but no attempt seen yet (e.g. a shuffle's own pre-upload
        # is about to start): give it one interval before stepping in.
        retries[tv_id] = {"delay": _STAGE_RETRY_START, "next": now + _STAGE_RETRY_START}
        return
    elif now < state["next"]:
        return
    else:
        delay = min(state["delay"] * 2, _STAGE_RETRY_MAX)
        tv_config = get_tv_config(entry, tv_id) or {}
        _LOGGER.info(
            "pre-upload: nothing staged for %s while the screen is on; retrying (next retry in %ss)",
            tv_config.get("name", tv_id), delay,
        )
    retries[tv_id] = {"delay": delay, "next": now + delay}
    hass.async_create_task(
        _async_pre_upload_next(hass, entry, tv_id, entry_data),
        f"pre-upload-screen-on-{tv_id}",
    )


async def _async_pre_upload_next_inner(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    entry_data: dict[str, Any],
    tv_config: dict[str, Any],
) -> None:
    """Body of _async_pre_upload_next, run once its guards have passed."""
    tv_name = tv_config.get("name", tv_id)
    tv_mac = tv_config.get("mac")

    _LOGGER.debug("pre-upload: starting for %s", tv_name)

    library_path = Path(entry.data.get("metadata_path", "")).parent / "library"
    current_image = entry_data.setdefault("shuffle_cache", {}).get(tv_id, {}).get("current_image")

    try:
        chosen = await _async_select_next(hass, entry, tv_id, entry_data, tv_config, current_image)
    except Exception as err:
        _LOGGER.debug("pre-upload: image selection failed for %s: %s", tv_name, err)
        return
    selected_image, selected_tag = chosen["image"], chosen["tag"]
    fingerprint, pre_upload_moods = chosen["fingerprint"], chosen["moods"]

    if not selected_image:
        _LOGGER.debug("pre-upload: no eligible image for %s", tv_name)
        return

    staged_images = entry_data.setdefault("staged_images", {})

    try:
        if selected_image.get("_web_sources"):
            # Web source pre-upload
            result = await _async_web_source_send(
                hass, entry, tv_id, tv_name, entry_data,
                select=False,
                virtual_tag_id=selected_image.get("_virtual_tag_id"),
                active_moods=pre_upload_moods,
                mood_keyword=selected_image.get("_mood_keyword"),
            )
            if not result or not result.get("content_id"):
                _LOGGER.debug("pre-upload: web source upload failed for %s", tv_name)
                return

            staged_images[tv_id] = {
                "content_id": result["content_id"],
                "tagset_fingerprint": fingerprint,
                "moods": pre_upload_moods,
                "source_type": "web_source",
                "metadata": result.get("metadata", {}),
                "artwork_metadata": result.get("artwork_metadata", {}),
                "virtual_tag_id": result.get("virtual_tag_id"),
                "selected_tag": selected_tag,
                "matte": None,
                "photo_filter": None,
                "staged_at": datetime.now(timezone.utc).isoformat(),
            }
        else:
            # Local library image pre-upload
            image_filename = selected_image["filename"]
            image_path = library_path / image_filename
            if not image_path.exists():
                _LOGGER.debug("pre-upload: image file missing: %s", image_filename)
                return

            image_matte = selected_image.get("matte")
            image_filter = selected_image.get("filter")
            if image_filter and isinstance(image_filter, str) and image_filter.lower() == "none":
                image_filter = None

            client = entry_data.get("art_clients", {}).get(tv_id)
            if client is None:
                _LOGGER.debug("pre-upload: no art client for %s", tv_name)
                return

            if sleep_upload := entry_data.get("sleep_uploads", {}).get(tv_id):
                content_id = await sleep_upload.async_upload(
                    client, str(image_path), tv_mac, image_matte
                )
            else:
                content_id = await upload_to_tv_only(
                    client,
                    str(image_path),
                    mac_address=tv_mac,
                    matte=image_matte,
                )

            staged_images[tv_id] = {
                "content_id": content_id,
                "tagset_fingerprint": fingerprint,
                "moods": pre_upload_moods,
                "source_type": "local",
                "image_data": selected_image,
                "filename": image_filename,
                "selected_tag": selected_tag,
                "matte": image_matte,
                "photo_filter": image_filter,
                "staged_at": datetime.now(timezone.utc).isoformat(),
            }

        _LOGGER.info(
            "pre-upload: staged next image for %s (content_id=%s)",
            tv_name, staged_images[tv_id]["content_id"],
        )
    except Exception as err:
        _LOGGER.warning("pre-upload: failed for %s: %s", tv_name, err)
        # Non-fatal — next shuffle will use full path


# When the screen turns off, HA may press Shuffle and Art Mode in the same instant,
# in either order.  Give Art Mode this long to start before looking for it.
_ART_MODE_RETURN_GRACE = 0.5   # seconds
_ART_MODE_RETURN_MAX_WAIT = 55  # seconds; longer than the whole wake sequence


async def async_wait_for_art_mode_return(
    entry_data: dict[str, Any], tv_id: str, tv_name: str
) -> None:
    """Hold a silent shuffle while the Art Mode button is bringing the TV back.

    The wake sequence has to beat the Apple TV (CEC) by a second or so, and a shuffle
    running on the same art connection slows its mode checks down.
    """
    if entry_data.get("tv_status_cache", {}).get(tv_id, {}).get("screen_on") is not False:
        return
    await asyncio.sleep(_ART_MODE_RETURN_GRACE)
    done = entry_data.get("art_mode_return", {}).get(tv_id)
    if done is None:
        return
    _LOGGER.info("Holding shuffle for %s until it is back in art mode", tv_name)
    try:
        await asyncio.wait_for(done.wait(), _ART_MODE_RETURN_MAX_WAIT)
    except TimeoutError:
        _LOGGER.warning("%s is still not back in art mode; shuffling anyway", tv_name)


async def async_shuffle_tv(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    *,
    reason: str = "manual",
    skip_if_screen_off: bool = False,
    screen_on: bool = True,
    status_callback: StatusCallback | None = None,
    recent_images: set[str] | None = None,
    background: bool = False,
) -> bool:
    """Shuffle a TV's artwork selection, enforcing the upload guard.

    background: the TV is showing something else.  Only a staged image is used, and it
    is never shown (see background_shuffle.py).
    """
    def _notify(status: str, message: str) -> None:
        if status_callback:
            status_callback(status, message)

    # Get TV name early for error logging (fallback to tv_id if not available)
    tv_config = get_tv_config(entry, tv_id)
    tv_name = tv_config.get("name", tv_id) if tv_config else tv_id

    try:
        if not screen_on and not background:
            entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
            # Decide before waiting: once the return is done the art has been on screen.
            screen_off = entry_data.get("tv_status_cache", {}).get(tv_id, {}).get("screen_on") is False
            background_shuffle = entry_data.get("background_shuffle")
            skip = background_shuffle.skip_reason(tv_id) if screen_off and background_shuffle else None
            if skip:
                message = f"Shuffle skipped: {skip}"
                _LOGGER.info("%s (%s)", message, tv_name)
                log_activity(hass, entry.entry_id, tv_id, "shuffle_skipped", message)
                _notify("skipped", message)
                return False
            await async_wait_for_art_mode_return(entry_data, tv_id, tv_name)
        return await _async_shuffle_tv_inner(
            hass, entry, tv_id, tv_config, tv_name, reason, skip_if_screen_off, _notify,
            recent_images, screen_on=screen_on, background=background,
        )
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.error("Shuffle failed for %s: %s", tv_name, err)
        log_activity(
            hass,
            entry.entry_id,
            tv_id,
            "shuffle_failed",
            f"Shuffle failed: {err}",
        )
        _notify("error", f"Shuffle failed: {err}")
        # If the art channel is stale and auto-recovery is opt-in, flag for watchdog.
        if tv_config and tv_config.get("auto_recover_art_channel", False):
            entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
            client = entry_data.get("art_clients", {}).get(tv_id)
            if client and client.stale_duration() > 0:
                entry_data.setdefault("recovery_pending", {})[tv_id] = {
                    "pending_since": asyncio.get_event_loop().time(),
                    "reason": reason,
                }
                _LOGGER.info(
                    "Stale art channel flagged for %s (reason=%s) — watchdog will recover",
                    tv_name, reason,
                )
        return False


async def _async_shuffle_tv_inner(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    tv_config: dict[str, Any] | None,
    tv_name: str,
    reason: str,
    skip_if_screen_off: bool,
    _notify: Callable[[str, str], None],
    recent_images: set[str] | None = None,
    *,
    screen_on: bool = True,
    background: bool = False,
    last_chance: bool = True,
) -> bool:
    """Inner implementation of shuffle - exceptions bubble up to caller."""
    if not tv_config:
        raise FrameArtError(f"TV config not found for {tv_id}")

    tv_ip = tv_config.get("ip")
    if not tv_ip:
        raise FrameArtError(f"Missing IP address in config for {tv_name}")
    tv_mac = tv_config.get("mac")

    library_path = Path(entry.data.get("metadata_path", "")).parent / "library"
    manager_url = entry.data.get("frame_art_manager_url", "http://localhost:8099")

    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})

    # Read tagsets from cache for tagset resolution / fingerprinting.
    # Ensure loaded first: handles startup race where the manager add-on starts
    # after HA and the initial TagsetCache fetch failed silently.
    tagset_cache = entry_data.get("tagset_cache")
    if tagset_cache:
        await tagset_cache.async_ensure_loaded()
    tagsets = (tagset_cache.get_all() or None) if tagset_cache else None
    tagset_name = get_active_tagset_name(entry, tv_id, tagsets=tagsets)
    include_tags, _ = get_effective_tags(entry, tv_id, tagsets=tagsets)

    # Resolve active moods for this TV (sensor + service overrides)
    active_moods = _resolve_active_moods(hass, tv_config)
    if active_moods:
        _LOGGER.debug("Active moods for %s: %s", tv_name, active_moods)

    shuffle_cache = entry_data.setdefault("shuffle_cache", {})
    runtime_state = shuffle_cache.get(tv_id, {})
    current_image = runtime_state.get("current_image") or tv_config.get("current_image")
    tv_name = tv_config.get("name", tv_id)

    # --- Fast path: use pre-uploaded staged image ---
    staged_images = entry_data.get("staged_images", {})
    staged = staged_images.get(tv_id)
    if staged:
        current_fingerprint = get_tagset_fingerprint(entry, tv_id, tagsets=tagsets)
        if (
            staged.get("tagset_fingerprint") != current_fingerprint
            or staged.get("moods", []) != active_moods
        ):
            # Chosen under other rules: keep it if it still fits them (an edit that only
            # widened the tagset, a mood that doesn't rule it out).
            fits = await async_check_eligible(
                hass, entry, tv_id, {"staged": picture_for_check(staged)}, active_moods
            )
            if fits and fits.get("staged") and staged_images.get(tv_id) is staged:
                staged = {**staged, "tagset_fingerprint": current_fingerprint, "moods": active_moods}
                staged_images[tv_id] = staged
        if staged.get("tagset_fingerprint") == current_fingerprint and staged.get("moods", []) == active_moods:
            _LOGGER.info(
                "Fast-path shuffle for %s: using staged content_id=%s",
                tv_name, staged["content_id"],
            )
            fast_ok = await _async_fast_path_shuffle(
                hass, entry, tv_id, tv_name, staged, entry_data,
                _notify, screen_on=screen_on, reason=reason,
                recent_images=recent_images, background=background,
            )
            if fast_ok:
                # Clear staged image and kick off background pre-upload for N+2
                staged_images.pop(tv_id, None)
                hass.async_create_task(
                    _async_pre_upload_next(hass, entry, tv_id, entry_data),
                    f"pre-upload-{tv_id}",
                )
                return True
            elif background:
                return False  # still staged, for the next ordinary shuffle
            else:
                # Fast path failed (e.g. content_id gone) — fall through to full path
                _LOGGER.info("Fast-path failed for %s, falling through to full path", tv_name)
                staged_images.pop(tv_id, None)
        else:
            _LOGGER.info(
                "Staged image for %s no longer fits the tagset or moods; not using it", tv_name,
            )
            staged_images.pop(tv_id, None)

    if background:
        return False

    # Nothing staged, and the screen went off just now: one quick try before giving up.
    if not screen_on and last_chance and begin_sleep_upload(entry_data, tv_id, tv_name):
        await _async_pre_upload_next(hass, entry, tv_id, entry_data)
        if tv_id in staged_images:
            return await _async_shuffle_tv_inner(
                hass, entry, tv_id, tv_config, tv_name, reason, skip_if_screen_off, _notify,
                recent_images, screen_on=screen_on, last_chance=False,
            )

    # A silent shuffle with nothing staged would need a full fetch and upload. With the
    # screen off that races the TV into deep sleep and can only be won by waking it,
    # which lights the screen.  By default, skip; the next image is staged when the
    # screen comes on, so the next silent shuffle takes the fast path.  With the
    # per-TV "Wake to Stage" switch on, wake the TV visibly and do the full upload
    # instead, so the right image is ready even if the TV is next turned on by hand.
    if not screen_on and not _screen_known_on(entry_data, tv_id):
        if tv_config.get(CONF_WAKE_TO_STAGE, False):
            message = "Waking TV to shuffle: screen is off and no image is staged"
            _LOGGER.info("%s for %s (Wake to Stage is on)", message, tv_name)
            log_activity(hass, entry.entry_id, tv_id, "shuffle_wake", message)
            screen_on = True
        else:
            message = "Shuffle skipped: screen is off and no image is staged"
            _LOGGER.info("%s for %s (will stage when the screen comes on)", message, tv_name)
            log_activity(hass, entry.entry_id, tv_id, "shuffle_skipped", message)
            _notify("skipped", message)
            return False

    if skip_if_screen_off:
        status_cache = entry_data.get("tv_status_cache", {})
        screen_state = status_cache.get(tv_id, {}).get("screen_on")
        if screen_state is not True:
            if screen_state is False:
                message = "Shuffle skipped: screen is off"
            else:
                message = "Shuffle skipped: screen state unknown"
            log_activity(
                hass,
                entry.entry_id,
                tv_id,
                "shuffle_skipped",
                message,
            )
            _notify("skipped", message)
            return False

    selected_image, matching_count, selected_tag, fresh_count, used_fallback = await _async_select_image(
        hass,
        manager_url,
        tagset_name,
        current_image,
        tv_name,
        recent_images,
        active_moods=active_moods,
    )

    if not selected_image:
        # No eligible images - this is not an error, just nothing to do
        return False

    # Web sources sentinel — call add-on API instead of uploading a library image
    if selected_image.get("_web_sources"):
        ws_result = await _async_web_source_send(
            hass, entry, tv_id, tv_name, entry_data,
            select=True,
            screen_on=screen_on,
            matching_count=matching_count,
            selected_tag=selected_tag,
            _notify=_notify,
            virtual_tag_id=selected_image.get("_virtual_tag_id"),
            active_moods=active_moods,
            mood_keyword=selected_image.get("_mood_keyword"),
        )
        if ws_result:
            hass.async_create_task(
                _async_pre_upload_next(hass, entry, tv_id, entry_data),
                f"pre-upload-{tv_id}",
            )
            entry_data.get("pending_reshuffles", set()).discard(tv_id)
        return ws_result

    image_filename = selected_image["filename"]
    image_path = library_path / image_filename
    if not image_path.exists():
        raise FrameArtError(f"Image file missing: {image_filename}")

    image_matte = selected_image.get("matte")
    image_filter = selected_image.get("filter")
    if image_filter and isinstance(image_filter, str) and image_filter.lower() == "none":
        image_filter = None

    async def _perform_upload() -> bool:
        client = entry_data.get("art_clients", {}).get(tv_id)
        if client is None:
            raise FrameArtError(f"No art client found for TV {tv_id}")

        content_id = await set_art_on_tv_deleteothers(
            client,
            str(image_path),
            delete_others=True,
            matte=image_matte,
            photo_filter=image_filter,
            mac_address=tv_mac,
            screen_on=screen_on,
        )

        # Update artwork info sensor
        artwork_sensor = entry_data.get("artwork_sensors", {}).get(tv_id)
        if artwork_sensor and content_id:
            sensor_meta = await _build_local_sensor_meta(
                entry_data, image_filename, list(selected_image.get("tags", []))
            )
            _LOGGER.debug(
                "Artwork sensor update [%s] content_id=%s source=local filename=%r",
                tv_id, content_id[:8], image_filename,
            )
            artwork_sensor.set_artwork(content_id, sensor_meta, source_type="local")
            artwork_sensor.async_write_ha_state()
            log_path = Path(hass.config.path("frame_art/logs/artwork_sensor.log"))
            await hass.async_add_executor_job(
                _write_artwork_sensor_log, log_path, tv_id, content_id, "local", sensor_meta
            )

        now = datetime.now(timezone.utc)
        timestamp = now.isoformat()
        shuffle_cache[tv_id] = {
            "current_image": image_filename,
            "current_matte": image_matte,
            "current_filter": image_filter,
            "matching_image_count": matching_count,
            "last_shuffle_timestamp": timestamp,
            "selected_tag": selected_tag,
            "picture": {"type": "library", "filename": image_filename, "selectedTag": selected_tag},
        }

        # Build activity message with recency and tag info
        if selected_tag:
            if used_fallback:
                activity_msg = f"Shuffled to {image_filename} (tag: {selected_tag}, all in tag were recent)"
            elif fresh_count > 0:
                activity_msg = f"Shuffled to {image_filename} (tag: {selected_tag}, from {fresh_count} fresh in tag)"
            else:
                activity_msg = f"Shuffled to {image_filename} (tag: {selected_tag})"
        else:
            if used_fallback:
                activity_msg = f"Shuffled to {image_filename} (all {matching_count} eligible were recent, picked randomly)"
            elif fresh_count > 0:
                activity_msg = f"Shuffled to {image_filename} (from {fresh_count} fresh of {matching_count} eligible)"
            else:
                activity_msg = f"Shuffled to {image_filename}"

        log_activity(
            hass,
            entry.entry_id,
            tv_id,
            "shuffle",
            activity_msg,
        )

        signal = f"{DOMAIN}_shuffle_{entry.entry_id}_{tv_id}"
        async_dispatcher_send(hass, signal)

        if coordinator := entry_data.get("coordinator"):
            await coordinator.async_set_active_image(tv_id, image_filename, is_shuffle=True)

        display_log = entry_data.get("display_log")
        if display_log:
            # Pass pool stats for sparkline history (only for auto-shuffle with recency enabled)
            # Skip recording when recent_images is None (e.g., during tagset overrides)
            pool_size_arg = matching_count if reason == "auto" and recent_images is not None else None
            pool_available_arg = fresh_count if reason == "auto" and recent_images is not None else None
            display_log.note_display_start(
                tv_id=tv_id,
                tv_name=tv_name,
                filename=image_filename,
                tags=list(selected_image.get("tags", [])),
                source="shuffle",
                shuffle_mode=reason,
                started_at=now,
                tv_tags=include_tags if include_tags else None,
                matte=image_matte,
                photo_filter=image_filter,
                tagset_name=tagset_name,
                pool_size=pool_size_arg,
                pool_available=pool_available_arg,
            )

        _notify("success", f"Shuffled to {image_filename}")
        
        # Sync brightness after shuffle to ensure TV has correct brightness
        # This helps recover from cases where brightness was set but TV didn't apply it.
        # Skip when screen_on=False: the TV screen is off and a new WebSocket connection
        # for brightness could wake it.
        if screen_on:
            async_sync_brightness = entry_data.get("async_sync_brightness_after_shuffle")
            if async_sync_brightness:
                try:
                    await async_sync_brightness(tv_id)
                except Exception as err:
                    # Don't fail the shuffle if brightness sync fails - it's logged separately
                    _LOGGER.warning(f"Post-shuffle brightness sync failed for {tv_name}: {err}")

        # Clear any pending-reshuffle flag — this shuffle counts as the retry.
        entry_data.get("pending_reshuffles", set()).discard(tv_id)
        return True

    def _on_skip() -> None:
        log_activity(
            hass,
            entry.entry_id,
            tv_id,
            "shuffle_skipped",
            "Shuffle skipped: upload already running",
        )
        _notify("skipped", "Another upload already running")

    max_attempts = 2
    retry_delay_seconds = 60

    for attempt in range(1, max_attempts + 1):
        try:
            result = await async_guarded_upload(
                hass,
                entry,
                tv_id,
                "shuffle",
                _perform_upload,
                _on_skip,
            )
            if result:
                # Full-path succeeded — kick off background pre-upload for N+1
                hass.async_create_task(
                    _async_pre_upload_next(hass, entry, tv_id, entry_data),
                    f"pre-upload-{tv_id}",
                )
            return bool(result)
        except (FrameArtError, Exception) as err:  # pylint: disable=broad-except
            if attempt < max_attempts:
                _LOGGER.warning(
                    "Shuffle attempt %d/%d failed for %s to %s: %s. Retrying in %ds...",
                    attempt,
                    max_attempts,
                    image_filename,
                    tv_name,
                    err,
                    retry_delay_seconds,
                )
                await asyncio.sleep(retry_delay_seconds)
            else:
                # Re-raise so outer handler logs it
                raise FrameArtError(
                    f"Upload failed for {image_filename} after {max_attempts} attempts: {err}"
                ) from err

    return False
