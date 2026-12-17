"""Tests for remembering staged images across a restart."""

import asyncio
import json
from unittest.mock import patch

from custom_components.frame_art_shuffler import staged_images
from custom_components.frame_art_shuffler.staged_images import StagedImages

IMAGE = {"content_id": "MY_F0001", "tagset_fingerprint": "abc", "source_type": "web_source"}


class _Store:
    """Stands in for the disk.  Saving takes JSON, as the real one does."""

    disk = None

    def __init__(self, hass, version, key):
        pass

    async def async_load(self):
        return None if _Store.disk is None else json.loads(_Store.disk)

    async def async_save(self, data):
        _Store.disk = json.dumps(data)


class _Hass:
    def async_create_task(self, coro, name=None):
        return asyncio.get_running_loop().create_task(coro)


def _restarts(*sessions, tvs=("tv1", "tv2")):
    """Run each session(images) as one run of HA; returns what the next run would load."""
    async def _main():
        for session in (*sessions, lambda images: None):
            images = StagedImages(_Hass())
            await images.async_load(tvs)
            session(images)
            await asyncio.sleep(0.01)
        return dict(images)

    _Store.disk = None
    with patch.object(staged_images, "Store", _Store):
        return asyncio.run(_main())


def test_staged_image_survives_a_restart():
    assert _restarts(lambda s: s.__setitem__("tv1", IMAGE)) == {"tv1": IMAGE}


def test_a_shown_or_dropped_image_does_not_come_back():
    def _stage(images):
        images["tv1"] = IMAGE
        images["tv2"] = IMAGE

    def _use(images):
        images.pop("tv1", None)
        del images["tv2"]

    assert _restarts(_stage, _use) == {}


def test_pop_behaves_like_a_dict():
    def _check(images):
        assert images.pop("tv1", None) is None
        images["tv1"] = IMAGE
        assert images.pop("tv1") == IMAGE
        assert "tv1" not in images

    _restarts(_check)


def test_a_removed_tv_is_forgotten():
    assert _restarts(lambda s: s.__setitem__("gone", IMAGE)) == {}


def test_disk_errors_are_not_fatal():
    async def _fail(*args):
        raise OSError("disk")

    with patch.object(_Store, "async_load", _fail), patch.object(_Store, "async_save", _fail):
        assert _restarts(lambda s: s.__setitem__("tv1", IMAGE)) == {}
