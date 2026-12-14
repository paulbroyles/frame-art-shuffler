"""Tests for shuffle.py — TagsetCache startup race, web source routing, fast path.

Key scenarios covered:

1. TagsetCache startup race (regression for 2026-03-20 bug):
   After a power loss + HA restart, the manager add-on may start after HA,
   leaving TagsetCache._ever_loaded=False.  If a shuffle or pre-upload fires
   before the coordinator runs async_ensure_loaded(), get_active_tagset_name()
   receives an empty tagsets dict and returns None.  The manager then receives
   tagsetName=null and returns a random local library image instead of the
   configured web source virtual tag.

   Fix: both _async_pre_upload_next and _async_shuffle_tv_inner call
   tagset_cache.async_ensure_loaded() before reading tagsets.

2. Web source routing:
   When the manager returns type=web_source, the shuffle must call
   _async_web_source_send (not the local library path), both for full-path
   shuffles and for the pre-upload pipeline.

3. Fast-path fingerprint validation:
   A staged image whose tagset_fingerprint matches the current fingerprint is
   used immediately (fast path).  A stale fingerprint causes the staged image
   to be discarded and the full path to run.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from custom_components.frame_art_shuffler.const import DOMAIN


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

_TAGSETS = {
    "google-wallpaper": {
        "tags": ["ws:google-wallpaper"],
        "exclude_tags": [],
        "weighting_type": "image",
        "tag_weights": {},
    }
}

_WEB_SOURCE_SELECT_RESULT = (
    {"_web_sources": True, "_virtual_tag_id": "google-wallpaper"},
    1,               # eligibleCount
    "ws:google-wallpaper",  # selectedTag
    0,               # freshCount
    False,           # usedFallback
)

_WEB_SOURCE_SEND_RESULT = {
    "content_id": "MY_F0001",
    "virtual_tag_id": "google-wallpaper",
    "metadata": {"source": "google_art_wallpaper"},
    "artwork_metadata": {"title": "Test Wallpaper"},
}

_LOCAL_SELECT_RESULT = (
    {
        "filename": "nighthawks-1942-f5ff1784.jpg",
        "tags": ["night"],
        "matte": "none",
        "filter": "None",
    },
    14,     # eligibleCount
    "night",
    0,
    False,
)


class _LazyTagsetCache:
    """Simulates TagsetCache that hasn't been loaded yet.

    get_all() returns {} until async_ensure_loaded() is called, mimicking the
    startup race where the manager add-on starts after HA.
    """

    def __init__(self, tagsets_to_load: dict):
        self._tagsets: dict = {}
        self._tagsets_to_load = tagsets_to_load
        self._ever_loaded = False
        self.ensure_loaded_call_count = 0

    async def async_ensure_loaded(self) -> None:
        self.ensure_loaded_call_count += 1
        self._tagsets = self._tagsets_to_load
        self._ever_loaded = True

    def get_all(self) -> dict:
        return self._tagsets


class _LoadedTagsetCache:
    """Simulates TagsetCache that is already populated."""

    def __init__(self, tagsets: dict):
        self._tagsets = tagsets
        self._ever_loaded = True
        self.ensure_loaded_call_count = 0

    async def async_ensure_loaded(self) -> None:
        self.ensure_loaded_call_count += 1
        # Already loaded — no-op (mirrors real behavior)

    def get_all(self) -> dict:
        return self._tagsets


def _make_entry(selected_tagset: str = "google-wallpaper") -> MagicMock:
    entry = MagicMock()
    entry.entry_id = "entry123"
    entry.data = {
        "tvs": {
            "tv1": {
                "id": "tv1",
                "name": "Test TV",
                "ip": "192.168.1.1",
                "mac": "aa:bb:cc:dd:ee:ff",
                "selected_tagset": selected_tagset,
            }
        },
        "tagsets": {},   # empty — tagsets live in manager after migration
        "frame_art_manager_url": "http://mock-manager:8099",
        "metadata_path": "/fake/gallery.json",
    }
    return entry


def _make_hass(entry_id: str = "entry123", entry_data: dict | None = None) -> MagicMock:
    hass = MagicMock()
    hass.config.path = MagicMock(return_value="/tmp/test_shuffle.log")
    hass.async_add_executor_job = AsyncMock(return_value=None)
    hass.async_create_task = MagicMock()
    hass.data = {
        DOMAIN: {entry_id: entry_data or {}}
    }
    return hass


# ---------------------------------------------------------------------------
# 1. TagsetCache startup race regression tests
# ---------------------------------------------------------------------------

class TestTagsetCacheStartupRace:
    """Regression tests for the bug where TagsetCache was not loaded before
    tagset resolution, causing tagset_name=None and local art being shuffled
    instead of the configured web source virtual tag."""

    def test_pre_upload_calls_ensure_loaded_when_cache_empty(self):
        """_async_pre_upload_next calls async_ensure_loaded() before selecting.

        When the cache starts empty (_ever_loaded=False), ensure_loaded must be
        called so that get_active_tagset_name() receives the populated tagsets
        dict and returns the correct tagset name instead of None.
        """
        from custom_components.frame_art_shuffler.shuffle import _async_pre_upload_next

        tagset_cache = _LazyTagsetCache(_TAGSETS)
        entry = _make_entry()
        hass = _make_hass()

        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "tv_status_cache": {"tv1": {"screen_on": True}},  # staging needs the screen on
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
        }

        captured_tagset_name = []

        async def _capture_select(hass, manager_url, tagset_name, *args, **kwargs):
            captured_tagset_name.append(tagset_name)
            return (None, 0, None, 0, False)  # no eligible image — clean exit

        async def _run():
            with patch(
                "custom_components.frame_art_shuffler.shuffle._async_select_image",
                side_effect=_capture_select,
            ):
                await _async_pre_upload_next(hass, entry, "tv1", entry_data)

        asyncio.run(_run())

        assert tagset_cache.ensure_loaded_call_count == 1, (
            "async_ensure_loaded() must be called exactly once before image selection"
        )
        assert captured_tagset_name == ["google-wallpaper"], (
            f"Expected tagset_name='google-wallpaper', got {captured_tagset_name!r}. "
            "If None, TagsetCache was not loaded before get_active_tagset_name() ran."
        )

    def test_pre_upload_without_fix_would_send_null_tagset(self):
        """Documents the pre-fix behavior: empty cache → tagset_name=None → local art.

        This test shows what WOULD happen without async_ensure_loaded() — the
        cache stays empty, get_active_tagset_name() returns None, and the manager
        receives tagsetName=null.
        """
        # Simulate: cache exists but never loaded (no async_ensure_loaded call)
        class _NeverLoadedCache:
            def get_all(self):
                return {}  # always empty
            async def async_ensure_loaded(self):
                pass  # no-op (does not populate)
            _ever_loaded = False

        from custom_components.frame_art_shuffler.config_entry import get_active_tagset_name

        entry = _make_entry(selected_tagset="google-wallpaper")
        # entry.data["tagsets"] is {} — mirrors post-migration state

        # With empty tagsets from an unloaded cache, get_active_tagset_name returns None
        tagsets = _NeverLoadedCache().get_all()   # {}
        tagsets_or_none = tagsets or None         # mirrors shuffle.py: `get_all() or None`
        name = get_active_tagset_name(entry, "tv1", tagsets=tagsets_or_none)
        assert name is None, (
            "Pre-fix: empty tagsets + no async_ensure_loaded → tagset_name=None → "
            "manager receives tagsetName=null → local library art selected"
        )

    def test_shuffle_calls_ensure_loaded_when_cache_empty(self):
        """_async_shuffle_tv_inner calls async_ensure_loaded() before selecting.

        Same startup-race guard as pre-upload, applied to the full shuffle path.
        """
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        tagset_cache = _LazyTagsetCache(_TAGSETS)
        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]
        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "tv_status_cache": {},
        }
        hass = _make_hass(entry_data=entry_data)

        captured_tagset_name = []

        async def _capture_select(hass, manager_url, tagset_name, *args, **kwargs):
            captured_tagset_name.append(tagset_name)
            return (None, 0, None, 0, False)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    side_effect=_capture_select,
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
            ):
                return await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "manual", False, lambda s, m: None,
                )

        result = asyncio.run(_run())

        assert tagset_cache.ensure_loaded_call_count == 1, (
            "async_ensure_loaded() must be called once in _async_shuffle_tv_inner"
        )
        assert captured_tagset_name == ["google-wallpaper"], (
            f"Expected tagset_name='google-wallpaper', got {captured_tagset_name!r}"
        )


# ---------------------------------------------------------------------------
# 2. Pre-upload pipeline tests
# ---------------------------------------------------------------------------

class TestPreUploadPipeline:
    """Tests for _async_pre_upload_next behavior."""

    def test_pre_upload_stages_web_source_image(self):
        """When tagset resolves to a web source virtual tag, staged image is web_source."""
        from custom_components.frame_art_shuffler.shuffle import _async_pre_upload_next

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        hass = _make_hass()

        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "tv_status_cache": {"tv1": {"screen_on": True}},  # staging needs the screen on
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
        }

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT),
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_web_source_send",
                    new=AsyncMock(return_value=_WEB_SOURCE_SEND_RESULT),
                ),
            ):
                await _async_pre_upload_next(hass, entry, "tv1", entry_data)

        asyncio.run(_run())

        staged = entry_data["staged_images"].get("tv1")
        assert staged is not None, "A staged image should have been stored"
        assert staged["source_type"] == "web_source"
        assert staged["content_id"] == "MY_F0001"
        assert staged["virtual_tag_id"] == "google-wallpaper"
        assert "tagset_fingerprint" in staged

    def test_pre_upload_web_source_send_called_with_select_false(self):
        """Pre-upload calls _async_web_source_send with select=False (upload only)."""
        from custom_components.frame_art_shuffler.shuffle import _async_pre_upload_next

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        hass = _make_hass()
        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "tv_status_cache": {"tv1": {"screen_on": True}},  # staging needs the screen on
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
        }

        mock_send = AsyncMock(return_value=_WEB_SOURCE_SEND_RESULT)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT),
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_web_source_send",
                    new=mock_send,
                ),
            ):
                await _async_pre_upload_next(hass, entry, "tv1", entry_data)

        asyncio.run(_run())

        mock_send.assert_called_once()
        _, kwargs = mock_send.call_args
        assert kwargs.get("select") is False, (
            "Pre-upload must use select=False (upload-only, not select-as-current)"
        )
        assert kwargs.get("virtual_tag_id") == "google-wallpaper"

    def test_pre_upload_skips_if_no_eligible_image(self):
        """Pre-upload does nothing when the manager returns no eligible image."""
        from custom_components.frame_art_shuffler.shuffle import _async_pre_upload_next

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        hass = _make_hass()
        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "tv_status_cache": {"tv1": {"screen_on": True}},  # staging needs the screen on
            "shuffle_cache": {},
        }

        async def _run():
            with patch(
                "custom_components.frame_art_shuffler.shuffle._async_select_image",
                new=AsyncMock(return_value=(None, 0, None, 0, False)),
            ):
                await _async_pre_upload_next(hass, entry, "tv1", entry_data)

        asyncio.run(_run())

        assert "tv1" not in entry_data["staged_images"], (
            "No staged image should be stored when the manager returns no eligible image"
        )


# ---------------------------------------------------------------------------
# 3. Full shuffle path — web source routing
# ---------------------------------------------------------------------------

class TestShuffleWebSourceRouting:
    """Tests for _async_shuffle_tv_inner web source routing."""

    def test_full_path_routes_to_web_source_send(self):
        """Full shuffle path calls _async_web_source_send when manager returns web_source."""
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]
        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "tv_status_cache": {},
        }
        hass = _make_hass(entry_data=entry_data)

        mock_send = AsyncMock(return_value=_WEB_SOURCE_SEND_RESULT)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT),
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_web_source_send",
                    new=mock_send,
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_pre_upload_next",
                    new=AsyncMock(),
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
            ):
                return await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "manual", False, lambda s, m: None,
                )

        result = asyncio.run(_run())

        assert result, "Shuffle should succeed (ws_result is truthy)"
        mock_send.assert_called_once()
        _, kwargs = mock_send.call_args
        assert kwargs.get("select") is True, (
            "Full-path shuffle must use select=True (upload + select as current)"
        )
        assert kwargs.get("virtual_tag_id") == "google-wallpaper"

    def test_full_path_does_not_call_select_and_cleanup_for_web_source(self):
        """Web source shuffle must NOT call select_and_cleanup (local path)."""
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]
        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "tv_status_cache": {},
        }
        hass = _make_hass(entry_data=entry_data)

        mock_select_and_cleanup = AsyncMock(return_value=True)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT),
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_web_source_send",
                    new=AsyncMock(return_value=_WEB_SOURCE_SEND_RESULT),
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle.select_and_cleanup",
                    new=mock_select_and_cleanup,
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_pre_upload_next",
                    new=AsyncMock(),
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
            ):
                return await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "manual", False, lambda s, m: None,
                )

        asyncio.run(_run())

        mock_select_and_cleanup.assert_not_called()


# ---------------------------------------------------------------------------
# 4. Fast-path fingerprint tests
# ---------------------------------------------------------------------------

class TestFastPathFingerprint:
    """Tests for staged-image fingerprint validation in the fast path."""

    def _compute_fingerprint(self, entry, tv_id, tagsets):
        from custom_components.frame_art_shuffler.config_entry import get_tagset_fingerprint
        return get_tagset_fingerprint(entry, tv_id, tagsets=tagsets)

    def test_fast_path_used_when_fingerprint_matches(self):
        """A staged image with a matching fingerprint triggers the fast path."""
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]

        # Compute the fingerprint that the shuffle will also compute
        fp = self._compute_fingerprint(entry, "tv1", tagsets=_TAGSETS)

        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {
                "tv1": {
                    "content_id": "MY_F0001",
                    "source_type": "web_source",
                    "metadata": {},
                    "artwork_metadata": {},
                    "tagset_fingerprint": fp,
                    "virtual_tag_id": "google-wallpaper",
                    "selected_tag": "ws:google-wallpaper",
                }
            },
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "tv_status_cache": {},
        }
        hass = _make_hass(entry_data=entry_data)

        mock_select_image = AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT)
        mock_fast_path = AsyncMock(return_value=True)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=mock_select_image,
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_fast_path_shuffle",
                    new=mock_fast_path,
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_pre_upload_next",
                    new=AsyncMock(),
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
            ):
                return await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "manual", False, lambda s, m: None,
                )

        result = asyncio.run(_run())

        assert result is True
        mock_fast_path.assert_called_once(), "Fast path should be taken for matching fingerprint"
        mock_select_image.assert_not_called(), "_async_select_image should not run on fast path"

    def test_fast_path_discards_stale_fingerprint(self):
        """A staged image whose fingerprint no longer matches is discarded."""
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]

        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {
                "tv1": {
                    "content_id": "MY_F0001",
                    "source_type": "web_source",
                    "metadata": {},
                    "artwork_metadata": {},
                    "tagset_fingerprint": "stale_fp_000000",  # wrong fingerprint
                    "virtual_tag_id": "google-wallpaper",
                    "selected_tag": "ws:google-wallpaper",
                }
            },
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "tv_status_cache": {},
        }
        hass = _make_hass(entry_data=entry_data)

        mock_select_image = AsyncMock(return_value=(None, 0, None, 0, False))
        mock_fast_path = AsyncMock(return_value=True)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=mock_select_image,
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_fast_path_shuffle",
                    new=mock_fast_path,
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
            ):
                return await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "manual", False, lambda s, m: None,
                )

        asyncio.run(_run())

        mock_fast_path.assert_not_called(), "Stale fingerprint must discard staged image"
        mock_select_image.assert_called_once(), "Full path must run after stale staged image discarded"
        assert "tv1" not in entry_data["staged_images"], (
            "Stale staged image must be removed from staged_images"
        )

    def test_fast_path_fingerprint_changes_when_tagset_changes(self):
        """Changing the active tagset produces a different fingerprint.

        This is what causes a pre-uploaded image staged for tagset A to be
        discarded when the TV is switched to tagset B.
        """
        from custom_components.frame_art_shuffler.config_entry import get_tagset_fingerprint

        tagsets = {
            "google-wallpaper": {
                "tags": ["ws:google-wallpaper"],
                "exclude_tags": [],
                "weighting_type": "image",
                "tag_weights": {},
            },
            "night": {
                "tags": ["night"],
                "exclude_tags": [],
                "weighting_type": "image",
                "tag_weights": {},
            },
        }

        entry_a = _make_entry(selected_tagset="google-wallpaper")
        entry_b = _make_entry(selected_tagset="night")

        fp_a = get_tagset_fingerprint(entry_a, "tv1", tagsets=tagsets)
        fp_b = get_tagset_fingerprint(entry_b, "tv1", tagsets=tagsets)

        assert fp_a != fp_b, (
            "Different active tagsets must produce different fingerprints so "
            "staged images are invalidated on tagset switch"
        )


# ---------------------------------------------------------------------------
# 5. Local library full shuffle path
# ---------------------------------------------------------------------------

class TestLocalLibraryShuffle:
    """Tests for the full shuffle path when the manager returns a local library image."""

    def test_full_path_local_calls_guarded_upload(self):
        """Local library shuffle calls async_guarded_upload (not web source path)."""
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]
        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "tv_status_cache": {},
        }
        hass = _make_hass(entry_data=entry_data)

        mock_guarded = AsyncMock(return_value=True)
        mock_ws_send = AsyncMock(return_value=_WEB_SOURCE_SEND_RESULT)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=AsyncMock(return_value=_LOCAL_SELECT_RESULT),
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_web_source_send",
                    new=mock_ws_send,
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle.async_guarded_upload",
                    new=mock_guarded,
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_pre_upload_next",
                    new=AsyncMock(),
                ),
                patch("pathlib.Path.exists", return_value=True),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
            ):
                return await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "manual", False, lambda s, m: None,
                )

        result = asyncio.run(_run())

        assert result is True
        mock_guarded.assert_called_once()
        mock_ws_send.assert_not_called()

    def test_full_path_local_does_not_call_web_source_send(self):
        """Local library shuffle must never call _async_web_source_send."""
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]
        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "tv_status_cache": {},
        }
        hass = _make_hass(entry_data=entry_data)

        mock_ws_send = AsyncMock()

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=AsyncMock(return_value=_LOCAL_SELECT_RESULT),
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_web_source_send",
                    new=mock_ws_send,
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle.async_guarded_upload",
                    new=AsyncMock(return_value=True),
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_pre_upload_next",
                    new=AsyncMock(),
                ),
                patch("pathlib.Path.exists", return_value=True),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
            ):
                return await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "manual", False, lambda s, m: None,
                )

        asyncio.run(_run())
        mock_ws_send.assert_not_called()


# ---------------------------------------------------------------------------
# 6. Local art fast path
# ---------------------------------------------------------------------------

class TestLocalFastPath:
    """Tests for _async_fast_path_shuffle with source_type='local'."""

    def _make_local_staged(self, fingerprint: str) -> dict:
        return {
            "content_id": "MY_F0042",
            "source_type": "local",
            "filename": "nighthawks-1942-f5ff1784.jpg",
            "image_data": {"tags": ["night"]},
            "matte": "none",
            "photo_filter": None,
            "selected_tag": "night",
            "tagset_fingerprint": fingerprint,
        }

    def test_local_fast_path_calls_select_and_cleanup(self):
        """Fast path for local art calls select_and_cleanup with the staged content_id."""
        from custom_components.frame_art_shuffler.shuffle import _async_fast_path_shuffle

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry(selected_tagset="night")
        hass = _make_hass()
        hass.config.path = MagicMock(return_value="/tmp/test_local_fast.log")

        entry_data = {
            "tagset_cache": tagset_cache,
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "shuffle_cache": {},
        }

        staged = self._make_local_staged("fp_local")
        mock_select = AsyncMock(return_value=True)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle.select_and_cleanup",
                    new=mock_select,
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
            ):
                return await _async_fast_path_shuffle(
                    hass, entry, "tv1", "Test TV", staged, entry_data,
                    lambda s, m: None,
                )

        result = asyncio.run(_run())

        assert result is True
        mock_select.assert_called_once()
        args, kwargs = mock_select.call_args
        assert args[0] is entry_data["art_clients"]["tv1"]
        assert args[1] == "MY_F0042"

    def test_local_fast_path_updates_shuffle_cache(self):
        """Fast path for local art sets current_image in shuffle_cache."""
        from custom_components.frame_art_shuffler.shuffle import _async_fast_path_shuffle

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry(selected_tagset="night")
        hass = _make_hass()
        hass.config.path = MagicMock(return_value="/tmp/test_local_fast.log")

        entry_data = {
            "tagset_cache": tagset_cache,
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "shuffle_cache": {},
        }
        staged = self._make_local_staged("fp_local")

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle.select_and_cleanup",
                    new=AsyncMock(return_value=True),
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
            ):
                return await _async_fast_path_shuffle(
                    hass, entry, "tv1", "Test TV", staged, entry_data,
                    lambda s, m: None,
                )

        asyncio.run(_run())

        cache = entry_data["shuffle_cache"].get("tv1", {})
        assert cache.get("current_image") == "nighthawks-1942-f5ff1784.jpg"
        assert cache.get("selected_tag") == "night"

    def test_local_fast_path_updates_artwork_sensor(self):
        """Fast path for local art calls set_artwork with source_type='local'."""
        from custom_components.frame_art_shuffler.shuffle import _async_fast_path_shuffle

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry(selected_tagset="night")
        hass = _make_hass()
        hass.config.path = MagicMock(return_value="/tmp/test_local_fast.log")

        artwork_sensor = MagicMock()
        entry_data = {
            "tagset_cache": tagset_cache,
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": artwork_sensor},
            "shuffle_cache": {},
        }
        staged = self._make_local_staged("fp_local")

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle.select_and_cleanup",
                    new=AsyncMock(return_value=True),
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
            ):
                return await _async_fast_path_shuffle(
                    hass, entry, "tv1", "Test TV", staged, entry_data,
                    lambda s, m: None,
                )

        asyncio.run(_run())

        artwork_sensor.set_artwork.assert_called_once()
        _, kwargs = artwork_sensor.set_artwork.call_args
        assert kwargs.get("source_type") == "local"

    def test_local_fast_path_returns_false_when_select_fails(self):
        """Fast path returns False (and doesn't update sensors) when select_and_cleanup fails."""
        from custom_components.frame_art_shuffler.shuffle import _async_fast_path_shuffle

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry(selected_tagset="night")
        hass = _make_hass()

        artwork_sensor = MagicMock()
        entry_data = {
            "tagset_cache": tagset_cache,
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": artwork_sensor},
            "shuffle_cache": {},
        }
        staged = self._make_local_staged("fp_local")

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle.select_and_cleanup",
                    new=AsyncMock(return_value=False),
                ),
            ):
                return await _async_fast_path_shuffle(
                    hass, entry, "tv1", "Test TV", staged, entry_data,
                    lambda s, m: None,
                )

        result = asyncio.run(_run())

        assert result is False


# ---------------------------------------------------------------------------
# 6. Mood keyword routing
# ---------------------------------------------------------------------------

_MOOD_KEYWORD_SELECT_RESULT = (
    {"_web_sources": True, "_virtual_tag_id": None, "_mood_keyword": "night snow"},
    1,
    None,       # selectedTag (mood search, no virtual tag)
    0,
    False,
)

_MOOD_KEYWORD_SEND_RESULT = {
    "content_id": "MY_F0002",
    "virtual_tag_id": None,
    "metadata": {"source": "google_arts"},
    "artwork_metadata": {"title": "Snowy Night"},
}


class TestMoodKeywordRouting:
    """Tests for moodKeyword routing through the shuffle pipeline.

    When the manager returns type=web_source with a moodKeyword (from a mood-derived
    composed keyword search winning the pool), the keyword must be forwarded to
    _async_web_source_send so it reaches fetch-and-send for the actual search.
    """

    def test_full_path_passes_mood_keyword_to_web_source_send(self):
        """mood_keyword from the /select response is forwarded to _async_web_source_send."""
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]
        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "tv_status_cache": {},
        }
        hass = _make_hass(entry_data=entry_data)

        mock_send = AsyncMock(return_value=_MOOD_KEYWORD_SEND_RESULT)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=AsyncMock(return_value=_MOOD_KEYWORD_SELECT_RESULT),
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_web_source_send",
                    new=mock_send,
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_pre_upload_next",
                    new=AsyncMock(),
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
            ):
                return await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "manual", False, lambda s, m: None,
                )

        asyncio.run(_run())

        mock_send.assert_called_once()
        _, kwargs = mock_send.call_args
        assert kwargs.get("mood_keyword") == "night snow", (
            "mood_keyword from the /select response must be forwarded to _async_web_source_send"
        )
        assert kwargs.get("virtual_tag_id") is None, (
            "virtual_tag_id is None for mood keyword searches (no real virtual tag)"
        )

    def test_mood_keyword_select_result_captured_by_select_image(self):
        """_async_select_image correctly captures moodKeyword from the manager response."""
        from custom_components.frame_art_shuffler.shuffle import _async_select_image

        # _async_select_image uses `await session.post(...)` (not context manager),
        # then `await resp.json()`.
        mock_resp = MagicMock()
        mock_resp.json = AsyncMock(return_value={
            "type": "web_source",
            "moodKeyword": "night snow",
            "virtualTagId": None,
            "selectedTag": None,
            "eligibleCount": 1,
            "freshCount": 0,
            "usedFallback": False,
        })

        mock_session = MagicMock()
        mock_session.post = AsyncMock(return_value=mock_resp)

        hass = MagicMock()

        async def _run():
            with patch(
                "custom_components.frame_art_shuffler.shuffle.async_get_clientsession",
                return_value=mock_session,
            ):
                return await _async_select_image(
                    hass, "http://mock:8099", "google-wallpaper",
                    None, "Test TV", [],
                    active_moods=["night", "winter"],
                )

        image_dict, eligible_count, selected_tag, fresh_count, used_fallback = asyncio.run(_run())

        assert image_dict is not None
        assert image_dict.get("_web_sources") is True
        assert image_dict.get("_mood_keyword") == "night snow", (
            "_mood_keyword must be captured from the moodKeyword field in the manager response"
        )
        assert image_dict.get("_virtual_tag_id") is None

    def test_full_path_without_mood_keyword_passes_none(self):
        """When the normal web source path is taken (no moodKeyword), mood_keyword=None."""
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        tagset_cache = _LoadedTagsetCache(_TAGSETS)
        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]
        entry_data = {
            "tagset_cache": tagset_cache,
            "staged_images": {},
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "tv_status_cache": {},
        }
        hass = _make_hass(entry_data=entry_data)

        mock_send = AsyncMock(return_value=_WEB_SOURCE_SEND_RESULT)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT),
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_web_source_send",
                    new=mock_send,
                ),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_pre_upload_next",
                    new=AsyncMock(),
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
            ):
                return await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "manual", False, lambda s, m: None,
                )

        asyncio.run(_run())

        mock_send.assert_called_once()
        _, kwargs = mock_send.call_args
        # Normal web source: no mood keyword, virtual_tag_id is the real tag
        assert kwargs.get("mood_keyword") is None
        assert kwargs.get("virtual_tag_id") == "google-wallpaper"


# ---------------------------------------------------------------------------
# Upload guard deadlock regression tests
# ---------------------------------------------------------------------------

class TestUploadGuardDeadlock:
    """Regression tests for the upload guard deadlock (2026-04).

    Bug: _async_web_source_send used to set upload_in_progress *before* calling
    the add-on HTTP endpoint.  The add-on immediately calls back into the HA
    send_image service, which runs via async_guarded_upload.  async_guarded_upload
    saw the flag already set → called on_skip() → HTTP 500 → shuffle broken.

    Fix: _async_web_source_send must NOT touch upload_in_progress.  Only
    async_guarded_upload (invoked inside send_image) sets and clears the flag.
    """

    def test_upload_flag_not_held_during_addon_http_call(self):
        """upload_in_progress must be clear while the add-on HTTP call is in flight.

        Uses an asyncio.Event to pause the mock HTTP response, then probes the
        upload_in_progress set.  If the flag is set during the HTTP call the
        add-on callback into send_image would immediately 500.
        """
        import asyncio

        from custom_components.frame_art_shuffler.shuffle import _async_web_source_send

        entry = _make_entry()
        entry_data: dict = {"upload_in_progress": set()}
        hass = _make_hass(entry_data=entry_data)

        http_started: asyncio.Event
        http_unblock: asyncio.Event
        flag_during_http: list[bool] = []

        async def _run():
            nonlocal http_started, http_unblock
            http_started = asyncio.Event()
            http_unblock = asyncio.Event()

            async def _pausing_post(*args, **kwargs):
                http_started.set()
                await http_unblock.wait()
                mock_resp = AsyncMock()
                mock_resp.json = AsyncMock(return_value={
                    "success": True,
                    "contentId": "MY_F0001",
                    "metadata": {"title": "Test", "source": "google_art_wallpaper"},
                    "artworkMetadata": {"title": "Test"},
                })
                return mock_resp

            mock_session = MagicMock()
            mock_session.post = _pausing_post

            mock_device = MagicMock()
            mock_device.id = "device123"

            async def _probe_then_unblock():
                await http_started.wait()
                flag_during_http.append("tv1" in entry_data.get("upload_in_progress", set()))
                http_unblock.set()

            with (
                patch("custom_components.frame_art_shuffler.shuffle.get_tv_device", return_value=mock_device),
                patch(
                    "custom_components.frame_art_shuffler.shuffle.async_get_clientsession",
                    return_value=mock_session,
                ),
            ):
                await asyncio.gather(
                    _async_web_source_send(
                        hass, entry, "tv1", "Test TV", entry_data, select=False
                    ),
                    _probe_then_unblock(),
                )

        asyncio.run(_run())

        assert flag_during_http == [False], (
            "upload_in_progress must NOT be held during the add-on HTTP call. "
            "If True, the add-on callback into send_image would immediately 500."
        )

    def test_concurrent_guarded_upload_succeeds_during_web_source_send(self):
        """A concurrent async_guarded_upload must complete (not skip) while
        _async_web_source_send is waiting for the add-on HTTP response.

        This is the actual failure mode: the add-on calls back into HA's
        send_image service.  send_image calls async_guarded_upload.  If
        upload_in_progress is already set, on_skip() fires → 500 from service.
        """
        import asyncio

        from custom_components.frame_art_shuffler.shuffle import (
            _async_web_source_send,
            async_guarded_upload,
        )

        entry = _make_entry()
        entry_data: dict = {"upload_in_progress": set()}
        hass = _make_hass(entry_data=entry_data)

        skip_called = False

        async def _run():
            http_started = asyncio.Event()
            http_unblock = asyncio.Event()

            async def _pausing_post(*args, **kwargs):
                http_started.set()
                await http_unblock.wait()
                mock_resp = AsyncMock()
                mock_resp.json = AsyncMock(return_value={
                    "success": True,
                    "contentId": "MY_F0001",
                    "metadata": {"title": "Test", "source": "google_art_wallpaper"},
                    "artworkMetadata": {},
                })
                return mock_resp

            mock_session = MagicMock()
            mock_session.post = _pausing_post
            mock_device = MagicMock()
            mock_device.id = "device123"

            work_ran = []

            async def _addon_callback_work():
                """Simulates the work send_image does inside async_guarded_upload."""
                work_ran.append(True)
                return "ok"

            async def _simulate_addon_callback():
                """Simulates the add-on calling back into send_image while HTTP is in flight."""
                await http_started.wait()

                def _on_skip():
                    nonlocal skip_called
                    skip_called = True

                result = await async_guarded_upload(
                    hass, entry, "tv1", "send_image",
                    _addon_callback_work,
                    on_skip=_on_skip,
                )
                http_unblock.set()
                return result

            with (
                patch("custom_components.frame_art_shuffler.shuffle.get_tv_device", return_value=mock_device),
                patch(
                    "custom_components.frame_art_shuffler.shuffle.async_get_clientsession",
                    return_value=mock_session,
                ),
            ):
                ws_result, callback_result = await asyncio.gather(
                    _async_web_source_send(
                        hass, entry, "tv1", "Test TV", entry_data, select=False
                    ),
                    _simulate_addon_callback(),
                )

            assert not skip_called, (
                "on_skip() must not be called — the add-on callback should run, not be skipped. "
                "If skip_called=True, _async_web_source_send is illegally holding upload_in_progress."
            )
            assert work_ran == [True], (
                "The simulated send_image work must have run (not been skipped)"
            )

        asyncio.run(_run())


# ---------------------------------------------------------------------------
# Fast-path shuffle concurrency tests
# ---------------------------------------------------------------------------

class TestFastPathConcurrency:
    """Regression tests for concurrent fast-path shuffle calls (2026-04).

    Bug: _async_fast_path_shuffle called select_and_cleanup without holding
    upload_in_progress.  Two rapid button presses launched two concurrent
    select_and_cleanup calls on the same WebSocket, producing interleaved
    responses that confused the art channel.

    Fix: _async_fast_path_shuffle wraps the TV operation in async_guarded_upload.
    The second concurrent call hits the guard, fires on_skip(), and returns False.
    select_and_cleanup is only called once.
    """

    def _make_staged(self) -> dict:
        return {
            "content_id": "MY_F0042",
            "source_type": "web_source",
            "virtual_tag_id": "google-wallpaper",
            "selected_tag": "ws:google-wallpaper",
            "metadata": {"title": "Test Art", "source": "google_arts"},
            "artwork_metadata": {"title": "Test Art"},
            "tagset_fingerprint": "fp_abc123",
        }

    def test_second_concurrent_fast_path_is_skipped(self):
        """A second _async_fast_path_shuffle call while the first is in-flight
        must be skipped (select_and_cleanup called only once).

        Simulates two rapid button presses: the first call pauses inside
        select_and_cleanup; the second call arrives and should hit the
        upload guard and return False without calling select_and_cleanup.
        """
        import asyncio

        from custom_components.frame_art_shuffler.shuffle import _async_fast_path_shuffle

        entry = _make_entry()
        entry_data: dict = {
            "upload_in_progress": set(),
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "shuffle_cache": {},
            "tagset_cache": _LoadedTagsetCache(_TAGSETS),
        }
        hass = _make_hass(entry_data=entry_data)

        select_call_count = []
        skip_called = []

        async def _run():
            first_started = asyncio.Event()
            first_unblock = asyncio.Event()

            async def _pausing_select_and_cleanup(*args, **kwargs):
                select_call_count.append(1)
                first_started.set()
                await first_unblock.wait()
                return True

            async def _first():
                with (
                    patch(
                        "custom_components.frame_art_shuffler.shuffle.select_and_cleanup",
                        side_effect=_pausing_select_and_cleanup,
                    ),
                    patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                    patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
                    patch("custom_components.frame_art_shuffler.shuffle.get_tv_device"),
                    patch("custom_components.frame_art_shuffler.shuffle.async_get_clientsession"),
                ):
                    return await _async_fast_path_shuffle(
                        hass, entry, "tv1", "Test TV",
                        _make_staged_copy(), entry_data,
                        lambda status, msg: None,
                        screen_on=False,
                    )

            async def _second():
                await first_started.wait()

                def _on_skip_recorded():
                    skip_called.append(True)

                with (
                    patch(
                        "custom_components.frame_art_shuffler.shuffle.select_and_cleanup",
                        side_effect=_pausing_select_and_cleanup,
                    ),
                    patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                    patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
                    patch("custom_components.frame_art_shuffler.shuffle.get_tv_device"),
                    patch("custom_components.frame_art_shuffler.shuffle.async_get_clientsession"),
                ):
                    result = await _async_fast_path_shuffle(
                        hass, entry, "tv1", "Test TV",
                        _make_staged_copy(), entry_data,
                        lambda status, msg: None,
                        screen_on=False,
                    )
                first_unblock.set()
                return result

            results = await asyncio.gather(_first(), _second())
            return results

        def _make_staged_copy():
            return dict(self._make_staged())

        results = asyncio.run(_run())

        assert select_call_count == [1], (
            f"select_and_cleanup must be called exactly once, got {len(select_call_count)} calls. "
            "If 2, two concurrent fast-path shuffles are sharing the WebSocket."
        )
        # First call succeeds (or fails — not important here); second must return False
        assert results[1] is False, (
            "The second concurrent fast-path call must return False (skipped by upload guard)"
        )

    def test_sequential_fast_path_calls_both_succeed(self):
        """Sequential (non-concurrent) fast-path calls must both call select_and_cleanup.

        Guards that the fix doesn't accidentally block legitimate sequential calls.
        """
        import asyncio

        from custom_components.frame_art_shuffler.shuffle import _async_fast_path_shuffle

        entry = _make_entry()
        entry_data: dict = {
            "upload_in_progress": set(),
            "art_clients": {"tv1": MagicMock()},
            "artwork_sensors": {"tv1": MagicMock()},
            "shuffle_cache": {},
            "tagset_cache": _LoadedTagsetCache(_TAGSETS),
        }
        hass = _make_hass(entry_data=entry_data)

        select_call_count = []

        async def _select_ok(*args, **kwargs):
            select_call_count.append(1)
            return True

        def _make_staged_copy():
            return dict({
                "content_id": "MY_F0042",
                "source_type": "web_source",
                "virtual_tag_id": "google-wallpaper",
                "selected_tag": "ws:google-wallpaper",
                "metadata": {"title": "Test Art", "source": "google_arts"},
                "artwork_metadata": {"title": "Test Art"},
                "tagset_fingerprint": "fp_abc123",
            })

        async def _run():
            patches = (
                patch(
                    "custom_components.frame_art_shuffler.shuffle.select_and_cleanup",
                    side_effect=_select_ok,
                ),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
                patch("custom_components.frame_art_shuffler.shuffle.async_dispatcher_send"),
                patch("custom_components.frame_art_shuffler.shuffle.get_tv_device"),
                patch("custom_components.frame_art_shuffler.shuffle.async_get_clientsession"),
            )
            with patches[0], patches[1], patches[2], patches[3], patches[4]:
                r1 = await _async_fast_path_shuffle(
                    hass, entry, "tv1", "Test TV",
                    _make_staged_copy(), entry_data,
                    lambda status, msg: None,
                    screen_on=False,
                )
                r2 = await _async_fast_path_shuffle(
                    hass, entry, "tv1", "Test TV",
                    _make_staged_copy(), entry_data,
                    lambda status, msg: None,
                    screen_on=False,
                )
            return r1, r2

        r1, r2 = asyncio.run(_run())

        assert select_call_count == [1, 1], (
            f"Sequential fast-path calls must each invoke select_and_cleanup once, "
            f"got {select_call_count}"
        )
        assert r1 is True
        assert r2 is True


# ---------------------------------------------------------------------------
# _async_trigger_prefetch
# ---------------------------------------------------------------------------

class TestAsyncTriggerPrefetch:
    """_async_trigger_prefetch fires a POST and swallows errors silently."""

    def _make_hass(self, post_mock):
        hass = MagicMock()
        session = MagicMock()
        session.post = post_mock
        hass.helpers = MagicMock()
        return hass, session

    def test_posts_virtual_tag_id(self):
        """virtualTagId is included in the request body."""
        async def _run():
            from custom_components.frame_art_shuffler.shuffle import _async_trigger_prefetch

            posted = {}

            async def fake_post(url, json=None, **kwargs):
                posted['url'] = url
                posted['json'] = json
                resp = MagicMock()
                return resp

            cm = MagicMock()
            cm.__aenter__ = AsyncMock(return_value=MagicMock())
            cm.__aexit__ = AsyncMock(return_value=False)

            with patch(
                "custom_components.frame_art_shuffler.shuffle.async_get_clientsession"
            ) as mock_session_fn:
                session = MagicMock()
                session.post = MagicMock(return_value=cm)
                mock_session_fn.return_value = session

                hass = MagicMock()
                await _async_trigger_prefetch(
                    hass, "http://manager:8099", "device-abc", "google-wallpaper"
                )

            call_args = session.post.call_args
            assert "prefetch/device-abc" in call_args[0][0]
            assert call_args[1]["json"]["virtualTagId"] == "google-wallpaper"

        asyncio.run(_run())

    def test_includes_active_moods_when_provided(self):
        """activeMoods is forwarded when non-empty."""
        async def _run():
            from custom_components.frame_art_shuffler.shuffle import _async_trigger_prefetch

            cm = MagicMock()
            cm.__aenter__ = AsyncMock(return_value=MagicMock())
            cm.__aexit__ = AsyncMock(return_value=False)

            with patch(
                "custom_components.frame_art_shuffler.shuffle.async_get_clientsession"
            ) as mock_session_fn:
                session = MagicMock()
                session.post = MagicMock(return_value=cm)
                mock_session_fn.return_value = session

                hass = MagicMock()
                await _async_trigger_prefetch(
                    hass, "http://manager:8099", "device-abc",
                    "google-wallpaper", active_moods=["calm", "minimal"]
                )

            payload = session.post.call_args[1]["json"]
            assert payload["activeMoods"] == ["calm", "minimal"]

        asyncio.run(_run())

    def test_omits_optional_fields_when_absent(self):
        """tvOrientation and activeMoods are not sent when not provided."""
        async def _run():
            from custom_components.frame_art_shuffler.shuffle import _async_trigger_prefetch

            cm = MagicMock()
            cm.__aenter__ = AsyncMock(return_value=MagicMock())
            cm.__aexit__ = AsyncMock(return_value=False)

            with patch(
                "custom_components.frame_art_shuffler.shuffle.async_get_clientsession"
            ) as mock_session_fn:
                session = MagicMock()
                session.post = MagicMock(return_value=cm)
                mock_session_fn.return_value = session

                hass = MagicMock()
                await _async_trigger_prefetch(
                    hass, "http://manager:8099", "device-abc", "google-wallpaper"
                )

            payload = session.post.call_args[1]["json"]
            assert "tvOrientation" not in payload
            assert "activeMoods" not in payload

        asyncio.run(_run())

    def test_swallows_network_error_silently(self):
        """A connection error does not propagate — fire-and-forget contract."""
        async def _run():
            from custom_components.frame_art_shuffler.shuffle import _async_trigger_prefetch

            with patch(
                "custom_components.frame_art_shuffler.shuffle.async_get_clientsession"
            ) as mock_session_fn:
                session = MagicMock()
                session.post = MagicMock(side_effect=Exception("network down"))
                mock_session_fn.return_value = session

                hass = MagicMock()
                # Should not raise.
                await _async_trigger_prefetch(
                    hass, "http://manager:8099", "device-abc", "google-wallpaper"
                )

        asyncio.run(_run())


class TestAsyncGuardedUpload:
    """Tests for async_guarded_upload timeout cap (Deliverable A)."""

    def _make_entry(self, tv_id="tv1"):
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.data = {"tvs": {tv_id: {"name": "Test TV", "ip": "192.168.1.100"}}}
        return entry

    def _make_hass(self, entry):
        hass = MagicMock()
        hass.data = {
            "frame_art_shuffler": {
                entry.entry_id: {
                    "upload_in_progress": set(),
                    "last_upload_cleared_at": None,
                }
            }
        }
        return hass

    def test_normal_completion_clears_flag(self):
        """Successful work() clears upload_in_progress and returns the result."""
        async def _run():
            from custom_components.frame_art_shuffler.shuffle import async_guarded_upload

            entry = self._make_entry()
            hass = self._make_hass(entry)
            result = await async_guarded_upload(hass, entry, "tv1", "upload", AsyncMock(return_value=42))
            assert result == 42
            assert "tv1" not in hass.data["frame_art_shuffler"][entry.entry_id]["upload_in_progress"]

        asyncio.run(_run())

    def test_skip_when_flag_already_set(self):
        """Returns None without calling work() when another upload is in flight."""
        async def _run():
            from custom_components.frame_art_shuffler.shuffle import async_guarded_upload

            entry = self._make_entry()
            hass = self._make_hass(entry)
            hass.data["frame_art_shuffler"][entry.entry_id]["upload_in_progress"].add("tv1")

            work = AsyncMock(return_value=99)
            result = await async_guarded_upload(hass, entry, "tv1", "upload", work)
            assert result is None
            work.assert_not_called()

        asyncio.run(_run())

    def test_exception_propagation_clears_flag(self):
        """Exception from work() bubbles up and still clears the flag."""
        async def _run():
            from custom_components.frame_art_shuffler.shuffle import async_guarded_upload

            entry = self._make_entry()
            hass = self._make_hass(entry)
            with pytest.raises(RuntimeError, match="boom"):
                await async_guarded_upload(
                    hass, entry, "tv1", "upload", AsyncMock(side_effect=RuntimeError("boom"))
                )
            assert "tv1" not in hass.data["frame_art_shuffler"][entry.entry_id]["upload_in_progress"]

        asyncio.run(_run())

    def test_timeout_clears_flag_and_raises_frame_art_error(self):
        """Timeout clears upload_in_progress and raises FrameArtError, not TimeoutError."""
        async def _run():
            from custom_components.frame_art_shuffler.frame_tv import FrameArtError

            entry = self._make_entry()
            hass = self._make_hass(entry)

            async def _hang():
                await asyncio.sleep(9999)

            with patch("custom_components.frame_art_shuffler.shuffle._GUARDED_UPLOAD_TIMEOUT", 0.05):
                from custom_components.frame_art_shuffler.shuffle import async_guarded_upload
                with pytest.raises(FrameArtError):
                    await async_guarded_upload(hass, entry, "tv1", "upload", _hang)

            assert "tv1" not in hass.data["frame_art_shuffler"][entry.entry_id]["upload_in_progress"]

        asyncio.run(_run())

    def test_timeout_error_message_includes_tv_name(self):
        """FrameArtError raised on timeout includes the TV name for diagnostics."""
        async def _run():
            from custom_components.frame_art_shuffler.frame_tv import FrameArtError

            entry = self._make_entry()
            hass = self._make_hass(entry)

            async def _hang():
                await asyncio.sleep(9999)

            with patch("custom_components.frame_art_shuffler.shuffle._GUARDED_UPLOAD_TIMEOUT", 0.05):
                from custom_components.frame_art_shuffler.shuffle import async_guarded_upload
                with pytest.raises(FrameArtError, match="Test TV"):
                    await async_guarded_upload(hass, entry, "tv1", "upload", _hang)

        asyncio.run(_run())


# ---------------------------------------------------------------------------
# Silent shuffles at screen-off, and staging deferred to screen-on (2026-12-13)
#
# An automation presses the (always silent) Shuffle button the instant the screen
# goes off. The TV reaches deep sleep ~20-25 s later, and no magic packet wakes it
# without lighting the screen. So: a silent shuffle with nothing staged skips, and
# staging only runs while the screen is on, catching up on the next screen-on.
# ---------------------------------------------------------------------------

class TestSilentShuffleAtScreenOff:
    def _run_inner(self, entry_data, *, screen_on, wake_to_stage=None):
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]
        if wake_to_stage is not None:
            tv_config["wake_to_stage"] = wake_to_stage
        hass = _make_hass(entry_data=entry_data)
        select = AsyncMock(return_value=(None, 0, None, 0, False))

        async def _run():
            with (
                patch("custom_components.frame_art_shuffler.shuffle._async_select_image", new=select),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity") as act,
            ):
                result = await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "button", False, lambda s, m: None, screen_on=screen_on,
                )
                return result, act

        result, act = asyncio.run(_run())
        return result, select, act

    def _entry_data(self, screen_state):
        return {
            "tagset_cache": _LoadedTagsetCache(_TAGSETS),
            "staged_images": {},
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "tv_status_cache": {"tv1": {"screen_on": screen_state}},
        }

    def test_silent_shuffle_with_nothing_staged_skips_when_screen_off(self):
        result, select, act = self._run_inner(self._entry_data(False), screen_on=False)
        assert result is False
        select.assert_not_called()
        assert act.call_args[0][3] == "shuffle_skipped"

    def test_silent_shuffle_skips_when_screen_state_unknown(self):
        result, select, _ = self._run_inner(self._entry_data(None), screen_on=False)
        assert result is False
        select.assert_not_called()

    def test_silent_shuffle_takes_full_path_when_screen_on(self):
        """Screen on means the TV is awake: a silent full upload is safe."""
        _, select, _ = self._run_inner(self._entry_data(True), screen_on=False)
        select.assert_called_once()

    def test_visible_shuffle_unaffected_by_screen_state(self):
        _, select, _ = self._run_inner(self._entry_data(False), screen_on=True)
        select.assert_called_once()

    def test_wake_to_stage_off_still_skips(self):
        result, select, _ = self._run_inner(
            self._entry_data(False), screen_on=False, wake_to_stage=False,
        )
        assert result is False
        select.assert_not_called()

    def test_wake_to_stage_on_wakes_instead_of_skipping(self):
        """Opt-in: nothing staged + screen off → visible-wake full shuffle."""
        _, select, act = self._run_inner(
            self._entry_data(False), screen_on=False, wake_to_stage=True,
        )
        select.assert_called_once()
        events = [c[0][3] for c in act.call_args_list]
        assert "shuffle_wake" in events
        assert "shuffle_skipped" not in events

    def test_wake_to_stage_uploads_with_screen_on(self):
        """The woken shuffle must send with screen_on=True, or it would not wake the TV."""
        from custom_components.frame_art_shuffler.shuffle import _async_shuffle_tv_inner

        entry = _make_entry()
        tv_config = entry.data["tvs"]["tv1"]
        tv_config["wake_to_stage"] = True
        hass = _make_hass(entry_data=self._entry_data(False))
        send = AsyncMock(return_value=False)

        async def _run():
            with (
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_select_image",
                    new=AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT),
                ),
                patch("custom_components.frame_art_shuffler.shuffle._async_web_source_send", new=send),
                patch("custom_components.frame_art_shuffler.shuffle.log_activity"),
            ):
                await _async_shuffle_tv_inner(
                    hass, entry, "tv1", tv_config, "Test TV",
                    "button", False, lambda s, m: None, screen_on=False,
                )

        asyncio.run(_run())
        send.assert_called_once()
        assert send.call_args.kwargs["screen_on"] is True


class TestPreUploadDeferral:
    def _entry_data(self, screen_state):
        return {
            "tagset_cache": _LoadedTagsetCache(_TAGSETS),
            "staged_images": {},
            "shuffle_cache": {},
            "art_clients": {"tv1": MagicMock()},
            "tv_status_cache": {"tv1": {"screen_on": screen_state}},
        }

    def _run(self, entry_data, select):
        from custom_components.frame_art_shuffler.shuffle import _async_pre_upload_next

        async def _go():
            with (
                patch("custom_components.frame_art_shuffler.shuffle._async_select_image", new=select),
                patch(
                    "custom_components.frame_art_shuffler.shuffle._async_web_source_send",
                    new=AsyncMock(return_value=_WEB_SOURCE_SEND_RESULT),
                ),
            ):
                await _async_pre_upload_next(_make_hass(), _make_entry(), "tv1", entry_data)

        asyncio.run(_go())

    def test_deferred_while_screen_off(self):
        entry_data = self._entry_data(False)
        select = AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT)
        self._run(entry_data, select)
        select.assert_not_called()
        assert "tv1" not in entry_data["staged_images"]

    def test_runs_while_screen_on(self):
        entry_data = self._entry_data(True)
        self._run(entry_data, AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT))
        assert entry_data["staged_images"]["tv1"]["content_id"] == "MY_F0001"

    def test_second_concurrent_pre_upload_is_skipped(self):
        entry_data = self._entry_data(True)
        entry_data["pre_upload_running"] = {"tv1"}
        select = AsyncMock(return_value=_WEB_SOURCE_SELECT_RESULT)
        self._run(entry_data, select)
        select.assert_not_called()

    def test_running_marker_cleared_even_on_error(self):
        entry_data = self._entry_data(True)
        self._run(entry_data, AsyncMock(side_effect=RuntimeError("manager down")))
        assert "tv1" not in entry_data.get("pre_upload_running", set())


class TestStageOnScreenOn:
    def _call(self, staged):
        from custom_components.frame_art_shuffler.shuffle import async_stage_on_screen_on

        entry_data = {
            "tagset_cache": _LoadedTagsetCache(_TAGSETS),
            "staged_images": {"tv1": staged} if staged else {},
        }
        hass = _make_hass(entry_data=entry_data)
        with patch(
            "custom_components.frame_art_shuffler.shuffle._async_pre_upload_next",
            new=MagicMock(return_value="coro"),
        ):
            async_stage_on_screen_on(hass, _make_entry(), "tv1")
        return hass.async_create_task

    def _fingerprint(self):
        from custom_components.frame_art_shuffler.config_entry import get_tagset_fingerprint
        return get_tagset_fingerprint(_make_entry(), "tv1", tagsets=_TAGSETS)

    def test_stages_when_nothing_staged(self):
        self._call(None).assert_called_once()

    def test_restages_when_fingerprint_stale(self):
        self._call({"content_id": "MY_F1", "tagset_fingerprint": "old"}).assert_called_once()

    def test_leaves_fresh_staged_image_alone(self):
        staged = {"content_id": "MY_F1", "tagset_fingerprint": self._fingerprint()}
        self._call(staged).assert_not_called()


class TestWebSourceFailureAttribution:
    """A failed TV upload must not be reported as a web-source failure."""

    def _fail(self, entry_data, detail="Request failed with status code 500"):
        from custom_components.frame_art_shuffler.shuffle import _web_source_failure

        return _web_source_failure(entry_data, "tv1", "Test TV", "Web source fetch failed", detail)

    def test_recorded_send_image_error_is_reported_as_tv_failure(self):
        entry_data = {"send_image_errors": {"tv1": "Upload failed after 3 attempts: timed out"}}
        message = self._fail(entry_data)
        assert message == "TV upload failed for Test TV: Upload failed after 3 attempts: timed out"
        assert "tv1" not in entry_data["send_image_errors"]  # consumed

    def test_upload_still_running_at_timeout(self):
        message = self._fail({"upload_in_progress": {"tv1"}}, TimeoutError())
        assert message.startswith("TV upload still running for Test TV")
        assert "TimeoutError" in message

    def test_genuine_web_source_failure_keeps_default(self):
        assert self._fail({}) == "Web source fetch failed for Test TV: Request failed with status code 500"

    def test_empty_exception_message_names_the_type(self):
        assert self._fail({}, TimeoutError()).endswith(": TimeoutError")

    def test_stale_error_cleared_before_call(self):
        """An error left from an earlier call must not be blamed on this one."""
        from custom_components.frame_art_shuffler.shuffle import _async_web_source_send

        entry = _make_entry()
        entry_data = {"send_image_errors": {"tv1": "old failure"}}
        hass = _make_hass(entry_data=entry_data)
        resp = MagicMock()
        resp.json = AsyncMock(return_value={"success": False, "error": "no images matched"})
        session = MagicMock()
        session.post = AsyncMock(return_value=resp)

        async def _run():
            with (
                patch("custom_components.frame_art_shuffler.shuffle.get_tv_device", return_value=MagicMock(id="dev1")),
                patch("custom_components.frame_art_shuffler.shuffle.async_get_clientsession", return_value=session),
            ):
                return await _async_web_source_send(hass, entry, "tv1", "Test TV", entry_data, select=False)

        assert asyncio.run(_run()) is None
        assert "tv1" not in entry_data["send_image_errors"]


class TestStagingRetryWhileScreenOn:
    """A failed staging is retried with backoff while the screen stays on."""

    def _setup(self):
        entry_data = {"tagset_cache": _LoadedTagsetCache(_TAGSETS), "staged_images": {}}
        return entry_data, _make_hass(entry_data=entry_data)

    def _poll(self, hass, *, at, transition=False):
        from custom_components.frame_art_shuffler.shuffle import async_stage_on_screen_on

        with (
            patch(
                "custom_components.frame_art_shuffler.shuffle._async_pre_upload_next",
                new=MagicMock(return_value="coro"),
            ),
            patch("custom_components.frame_art_shuffler.shuffle.time.monotonic", return_value=at),
        ):
            async_stage_on_screen_on(hass, _make_entry(), "tv1", transition=transition)
        return hass.async_create_task.call_count

    def test_backoff_doubles_after_failed_staging(self):
        entry_data, hass = self._setup()
        assert self._poll(hass, at=0, transition=True) == 1      # screen came on: stage now
        assert self._poll(hass, at=10) == 1                      # failed; wait 60 s
        assert self._poll(hass, at=59) == 1
        assert self._poll(hass, at=60) == 2                      # retry 1
        assert entry_data["stage_retry"]["tv1"]["delay"] == 120
        assert self._poll(hass, at=170) == 2
        assert self._poll(hass, at=180) == 3                     # retry 2 after 120 s

    def test_backoff_capped(self):
        entry_data, hass = self._setup()
        entry_data["stage_retry"] = {"tv1": {"delay": 900, "next": 0}}
        self._poll(hass, at=1)
        assert entry_data["stage_retry"]["tv1"]["delay"] == 900

    def test_no_immediate_attempt_without_transition(self):
        """Screen already on, nothing staged, no attempt seen: wait one interval first."""
        entry_data, hass = self._setup()
        assert self._poll(hass, at=0) == 0
        assert self._poll(hass, at=60) == 1

    def test_waits_while_staging_running(self):
        entry_data, hass = self._setup()
        entry_data["pre_upload_running"] = {"tv1"}
        entry_data["stage_retry"] = {"tv1": {"delay": 60, "next": 0}}
        assert self._poll(hass, at=100) == 0

    def test_success_clears_retry_state(self):
        from custom_components.frame_art_shuffler.config_entry import get_tagset_fingerprint

        entry_data, hass = self._setup()
        entry_data["stage_retry"] = {"tv1": {"delay": 240, "next": 0}}
        entry_data["staged_images"]["tv1"] = {
            "content_id": "MY_F1",
            "tagset_fingerprint": get_tagset_fingerprint(_make_entry(), "tv1", tagsets=_TAGSETS),
        }
        assert self._poll(hass, at=100) == 0
        assert "tv1" not in entry_data["stage_retry"]
