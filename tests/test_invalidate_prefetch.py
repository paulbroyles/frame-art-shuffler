"""Tests for _async_invalidate_web_prefetch_for_tv in __init__.py.

After a tagset change the add-on's pre-fetch and our choice of the next image are dropped,
and a new one is chosen (which downloads it).  Errors are not fatal.
"""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.frame_art_shuffler.const import DOMAIN

TV_ID = "tv-abc"
DEVICE_ID = "ha-device-uuid"
ENTRY_ID = "entry-xyz"
MGR_URL = "http://manager:8099"


def _run(*, device=True, delete_raises=None):
    from custom_components.frame_art_shuffler import _async_invalidate_web_prefetch_for_tv

    entry = MagicMock(entry_id=ENTRY_ID)
    entry.data = {"frame_art_manager_url": MGR_URL, "tvs": {TV_ID: {"id": TV_ID, "name": "Living Room"}}}
    entry_data = {"next_choice": {TV_ID: {"image": {"filename": "old.jpg"}}}}
    hass = MagicMock()
    hass.data = {DOMAIN: {ENTRY_ID: entry_data}}

    registry = MagicMock()
    registry.async_get_device_by_identifier.return_value = MagicMock(id=DEVICE_ID) if device else None

    @asynccontextmanager
    async def _delete(url, **kwargs):
        if delete_raises:
            raise delete_raises
        yield MagicMock()

    session = MagicMock(delete=MagicMock(side_effect=_delete))
    choose = AsyncMock()
    with (
        patch("custom_components.frame_art_shuffler.dr.async_get", return_value=registry),
        patch("custom_components.frame_art_shuffler.shuffle._async_choose_next", choose),
        patch("homeassistant.helpers.aiohttp_client.async_get_clientsession", return_value=session),
    ):
        asyncio.run(_async_invalidate_web_prefetch_for_tv(hass, entry, TV_ID, "everyday"))
    return session, choose, entry_data


def test_drops_both_and_chooses_again():
    session, choose, entry_data = _run()
    assert f"prefetch/{DEVICE_ID}" in session.delete.call_args[0][0]
    assert entry_data["next_choice"] == {}
    choose.assert_awaited_once()
    assert choose.await_args.args[2] == TV_ID


def test_no_device_does_nothing():
    session, choose, entry_data = _run(device=False)
    session.delete.assert_not_called()
    choose.assert_not_called()


def test_delete_failure_is_not_fatal():
    _, choose, _ = _run(delete_raises=OSError("connection refused"))
    choose.assert_awaited_once()
