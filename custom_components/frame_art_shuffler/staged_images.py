"""The next image for each TV, already uploaded to it and ready to show.

Kept on disk as well: the image stays on the TV through a Home Assistant restart, and with
the screen off there is no other way to change the art (see shuffle._async_pre_upload_next).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_MISSING = object()


class StagedImages(dict[str, dict[str, Any]]):
    """tv_id -> staged image.  Adding or removing one saves them all.

    Only item assignment, del and pop() save; nothing uses the other dict methods to change it.
    """

    def __init__(self, hass: Any) -> None:
        super().__init__()
        self._hass = hass
        self._store: Store = Store(hass, 1, f"{DOMAIN}_staged_images")

    async def async_load(self, tv_ids: Iterable[str]) -> None:
        """Read what was staged for these TVs before the restart."""
        try:
            saved = await self._store.async_load() or {}
            known = set(tv_ids)
            self.update({
                tv_id: staged for tv_id, staged in saved.items()
                if tv_id in known and staged.get("content_id")
            })
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Could not read the staged images; they will be staged again")
            return
        for tv_id, staged in self.items():
            _LOGGER.info("Still staged for %s: %s", tv_id, staged["content_id"])

    def __setitem__(self, tv_id: str, staged: dict[str, Any]) -> None:
        super().__setitem__(tv_id, staged)
        self._save()

    def __delitem__(self, tv_id: str) -> None:
        super().__delitem__(tv_id)
        self._save()

    def pop(self, tv_id: str, default: Any = _MISSING) -> Any:
        if tv_id not in self and default is not _MISSING:
            return default
        staged = super().pop(tv_id)
        self._save()
        return staged

    def _save(self) -> None:
        self._hass.async_create_task(
            self._async_save(dict(self)), f"{DOMAIN}_save_staged_images"
        )

    async def _async_save(self, staged: dict[str, Any]) -> None:
        try:
            await self._store.async_save(staged)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Could not save the staged images")
