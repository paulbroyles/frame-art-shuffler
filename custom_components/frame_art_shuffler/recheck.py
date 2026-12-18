"""Replace pictures already chosen that no longer fit the tagset, moods or blacklist.

A TV holds up to three pictures chosen in advance of being seen: the one on the TV while
its screen is off (seen at the next wake), the staged one (seen at the next shuffle) and
the choice after that.  After a tagset edit, a mood change or a blacklisting, the add-on
says which still fit (POST /api/shuffle/eligible).  Those that don't are replaced before
they are seen:

- with the screen off, the picture on the TV is replaced by a shuffle, which wakes the TV;
- the staged picture is dropped, and staged again at once if the screen is on (otherwise
  at the next screen-on, before it would be shown);
- the choice after it is dropped and chosen again.

A picture someone is looking at is never replaced.  Changes that only shift the odds of
future picks (weights, mood boosts) keep the pictures.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .activity import log_activity
from .config_entry import get_active_tagset_name, get_tagset_fingerprint, get_tv_config
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_CHECK_TIMEOUT = 5  # seconds


def picture_for_check(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the add-on needs to judge a picture: a staged image, a choice or a display."""
    if not record:
        return None
    if "picture" in record:  # what's on screen (shuffle_cache)
        return record["picture"]
    if "image" in record:  # a choice made ahead (next_choice)
        image = record["image"] or {}
        if image.get("_web_sources"):
            return {
                "type": "web",
                "virtualTagId": image.get("_virtual_tag_id"),
                "selectedTag": record.get("tag"),
            }
        if image.get("filename"):
            return {"type": "library", "filename": image["filename"], "selectedTag": record.get("tag")}
        return None
    if record.get("source_type") == "web_source":  # a staged image
        return web_picture(
            record.get("virtual_tag_id"), record.get("selected_tag"),
            record.get("metadata"), record.get("artwork_metadata"),
        )
    if record.get("filename"):
        return {"type": "library", "filename": record["filename"], "selectedTag": record.get("selected_tag")}
    return None


def web_picture(
    virtual_tag_id: str | None,
    selected_tag: str | None,
    metadata: dict[str, Any] | None,
    artwork_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A web picture as the add-on judges it, from what its send returned."""
    known = {**(artwork_metadata or {}), **(metadata or {})}
    return {
        "type": "web",
        "virtualTagId": virtual_tag_id,
        "selectedTag": selected_tag,
        "artworkUrl": known.get("artworkUrl"),
        "metadata": {
            k: known.get(k) for k in ("title", "description", "creator_name", "artist") if known.get(k)
        },
    }


async def async_check_eligible(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    pictures: dict[str, dict[str, Any] | None],
    moods: list[str],
) -> dict[str, bool] | None:
    """Ask the add-on which pictures still fit this TV's tagset and moods; None if it can't say."""
    pictures = {k: p for k, p in pictures.items() if p}
    if not pictures:
        return {}
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    tagset_cache = entry_data.get("tagset_cache")
    tagsets = (tagset_cache.get_all() or None) if tagset_cache else None
    url = entry.data.get("frame_art_manager_url", "http://localhost:8099")
    try:
        async with asyncio.timeout(_CHECK_TIMEOUT):
            resp = await async_get_clientsession(hass).post(
                f"{url}/api/shuffle/eligible",
                json={
                    "tagsetName": get_active_tagset_name(entry, tv_id, tagsets=tagsets),
                    "activeMoods": moods,
                    "pictures": pictures,
                },
            )
            resp.raise_for_status()
            results = (await resp.json())["results"]
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning("Could not check pictures for %s: %s", tv_id, err)
        return None
    for key, result in results.items():
        if not result.get("eligible", True):
            _LOGGER.info("%s picture for %s no longer fits: %s", key, tv_id, result.get("reason"))
    return {key: bool(results.get(key, {}).get("eligible", True)) for key in pictures}


async def async_recheck_pictures(
    hass: HomeAssistant,
    entry: Any,
    tv_id: str,
    reason: str,
    *,
    include_current: bool = True,
) -> None:
    """Replace this TV's pictures chosen ahead that no longer fit (see the module doc).

    include_current: also judge the picture on the TV if its screen is off.  The tagset
    services shuffle by themselves, so they leave it out.
    """
    from .shuffle import (  # noqa: PLC0415 - shuffle imports this module
        _async_choose_next,
        _async_pre_upload_next,
        _resolve_active_moods,
        async_shuffle_tv,
    )

    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    tv_config = get_tv_config(entry, tv_id)
    if entry_data is None or not tv_config:
        return
    tv_name = tv_config.get("name", tv_id)
    screen_on = entry_data.get("tv_status_cache", {}).get(tv_id, {}).get("screen_on")
    staged_images = entry_data.get("staged_images", {})
    staged = staged_images.get(tv_id)
    choice = entry_data.get("next_choice", {}).get(tv_id)
    current = entry_data.get("shuffle_cache", {}).get(tv_id) if include_current and screen_on is False else None
    moods = _resolve_active_moods(hass, tv_config)

    fits = await async_check_eligible(
        hass, entry, tv_id,
        {
            "on screen": picture_for_check(current),
            "staged": picture_for_check(staged),
            "next": picture_for_check(choice),
        },
        moods,
    )
    if fits is None:
        return

    tagset_cache = entry_data.get("tagset_cache")
    tagsets = (tagset_cache.get_all() or None) if tagset_cache else None
    fingerprint = get_tagset_fingerprint(entry, tv_id, tagsets=tagsets)

    # Read again: a shuffle may have moved things on while we waited for the answer.
    if choice is not None and entry_data.get("next_choice", {}).get(tv_id) is choice:
        if fits.get("next", True):
            choice.update(fingerprint=fingerprint, moods=moods)
        else:
            del entry_data["next_choice"][tv_id]

    staged_dropped = False
    if staged is not None and staged_images.get(tv_id) is staged:
        if fits.get("staged", True):
            if staged.get("tagset_fingerprint") != fingerprint or staged.get("moods") != moods:
                staged_images[tv_id] = {**staged, "tagset_fingerprint": fingerprint, "moods": moods}
        else:
            del staged_images[tv_id]
            staged_dropped = True
            log_activity(
                hass, entry.entry_id, tv_id, "staged_replaced",
                f"Next picture no longer fits ({reason}); choosing another",
            )

    if current is not None and not fits.get("on screen", True):
        message = f"Picture on the TV no longer fits ({reason}); replacing it"
        _LOGGER.info("%s: %s", tv_name, message)
        log_activity(hass, entry.entry_id, tv_id, "shuffle_recheck", message)
        entry_data.setdefault("pending_reshuffles", set()).add(tv_id)
        await async_shuffle_tv(hass, entry, tv_id, reason="recheck", recent_images=None)
        return

    if staged_dropped and screen_on:
        await _async_pre_upload_next(hass, entry, tv_id, entry_data)
    elif tv_id in staged_images and tv_id not in entry_data.get("next_choice", {}):
        await _async_choose_next(hass, entry, tv_id, entry_data, tv_config)
