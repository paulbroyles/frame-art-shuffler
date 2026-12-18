"""Tests for recheck.py: replacing pictures chosen ahead that no longer fit."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.frame_art_shuffler import recheck, shuffle
from custom_components.frame_art_shuffler.recheck import picture_for_check

from tests.test_shuffle import _TAGSETS, _LoadedTagsetCache, _make_entry

TV = "tv1"
STAGED_WEB = {
    "content_id": "MY_F1", "source_type": "web_source", "virtual_tag_id": "wikidata",
    "selected_tag": "ws:wikidata", "tagset_fingerprint": "old", "moods": [],
    "metadata": {"title": "Haystacks", "artworkUrl": "u1", "source": "wikidata"},
    "artwork_metadata": {"creator_name": "Monet"},
}
STAGED_LOCAL = {"content_id": "MY_F2", "source_type": "local", "filename": "a.jpg", "selected_tag": "night"}


def test_pictures_as_the_add_on_judges_them():
    assert picture_for_check(STAGED_WEB) == {
        "type": "web", "virtualTagId": "wikidata", "selectedTag": "ws:wikidata", "artworkUrl": "u1",
        "metadata": {"title": "Haystacks", "creator_name": "Monet"},
    }
    assert picture_for_check(STAGED_LOCAL) == {"type": "library", "filename": "a.jpg", "selectedTag": "night"}
    assert picture_for_check({"image": {"_web_sources": True, "_virtual_tag_id": "met"}, "tag": "ws:met"}) == {
        "type": "web", "virtualTagId": "met", "selectedTag": "ws:met",
    }
    assert picture_for_check({"image": {"filename": "b.jpg"}, "tag": None})["filename"] == "b.jpg"
    assert picture_for_check({"picture": {"type": "library", "filename": "c.jpg"}})["filename"] == "c.jpg"
    assert picture_for_check(None) is None
    assert picture_for_check({"current_image": None}) is None  # a display from before this was recorded


def _setup(screen_on, *, current=True):
    entry = _make_entry()
    entry_data = {
        "tagset_cache": _LoadedTagsetCache(_TAGSETS),
        "tv_status_cache": {TV: {"screen_on": screen_on}},
        "staged_images": {TV: dict(STAGED_WEB)},
        "next_choice": {TV: {"image": {"filename": "n.jpg"}, "tag": None, "fingerprint": "old", "moods": []}},
        "shuffle_cache": {TV: {"picture": {"type": "library", "filename": "c.jpg"}}} if current else {},
    }
    hass = MagicMock()
    hass.data = {"frame_art_shuffler": {entry.entry_id: entry_data}}
    return hass, entry, entry_data


def _recheck(screen_on, fits, *, current=True, include_current=True):
    hass, entry, entry_data = _setup(screen_on, current=current)
    asked = []

    async def _check(hass, entry, tv_id, pictures, moods):
        asked.append({k for k, p in pictures.items() if p})
        return None if fits is None else {k: fits.get(k, True) for k, p in pictures.items() if p}

    calls = {"shuffle": AsyncMock(return_value=True), "pre_upload": AsyncMock(), "choose": AsyncMock()}
    with patch.object(recheck, "async_check_eligible", _check), \
         patch.object(shuffle, "async_shuffle_tv", calls["shuffle"]), \
         patch.object(shuffle, "_async_pre_upload_next", calls["pre_upload"]), \
         patch.object(shuffle, "_async_choose_next", calls["choose"]), \
         patch.object(shuffle, "_resolve_active_moods", return_value=["night"]), \
         patch.object(recheck, "log_activity"):
        asyncio.run(recheck.async_recheck_pictures(hass, entry, TV, "test", include_current=include_current))
    return entry_data, calls, asked


def test_screen_on_staged_no_longer_fits_is_staged_again():
    entry_data, calls, asked = _recheck(True, {"staged": False})
    assert asked == [{"staged", "next"}]  # the picture being looked at is left alone
    assert TV not in entry_data["staged_images"]
    calls["pre_upload"].assert_awaited_once()
    calls["shuffle"].assert_not_called()


def test_screen_off_picture_on_the_tv_no_longer_fits_is_replaced():
    entry_data, calls, _ = _recheck(False, {"on screen": False})
    calls["shuffle"].assert_awaited_once()
    assert TV in entry_data["pending_reshuffles"]
    staged = entry_data["staged_images"][TV]  # still fits: kept, and marked as checked
    assert staged["moods"] == ["night"] and staged["tagset_fingerprint"] != "old"


def test_screen_off_only_staged_no_longer_fits_waits_for_the_screen():
    entry_data, calls, _ = _recheck(False, {"staged": False})
    assert TV not in entry_data["staged_images"]
    calls["shuffle"].assert_not_called()
    calls["pre_upload"].assert_not_called()


def test_next_choice_no_longer_fits_is_chosen_again():
    entry_data, calls, _ = _recheck(True, {"next": False})
    assert TV not in entry_data["next_choice"]
    calls["choose"].assert_awaited_once()


def test_nothing_changes_when_the_add_on_cannot_say():
    entry_data, calls, _ = _recheck(False, None)
    assert entry_data["staged_images"][TV]["tagset_fingerprint"] == "old"
    assert TV in entry_data["next_choice"]
    for mock in calls.values():
        mock.assert_not_called()


@pytest.mark.parametrize("include_current", [False])
def test_tagset_services_leave_the_picture_on_the_tv(include_current):
    _, calls, asked = _recheck(False, {"on screen": False}, include_current=include_current)
    assert asked == [{"staged", "next"}]
    calls["shuffle"].assert_not_called()


def test_check_eligible_posts_tagset_and_moods():
    hass, entry, _ = _setup(True)
    resp = MagicMock(raise_for_status=MagicMock())
    resp.json = AsyncMock(return_value={"results": {"staged": {"eligible": False, "reason": "excluded tag nude"}}})
    session = MagicMock(post=AsyncMock(return_value=resp))
    with patch.object(recheck, "async_get_clientsession", return_value=session):
        fits = asyncio.run(recheck.async_check_eligible(
            hass, entry, TV, {"staged": {"type": "library", "filename": "a.jpg"}, "next": None}, ["night"]))
    assert fits == {"staged": False}
    body = session.post.await_args.kwargs["json"]
    assert body["tagsetName"] == "google-wallpaper" and body["activeMoods"] == ["night"]
    assert list(body["pictures"]) == ["staged"]


# -- the staged picture at shuffle time -------------------------------------------

def _shuffle_with_staged(staged, fits, moods=()):
    entry = _make_entry()
    entry_data = {
        "tagset_cache": _LoadedTagsetCache(_TAGSETS),
        "staged_images": {TV: staged},
        "shuffle_cache": {},
        "tv_status_cache": {TV: {"screen_on": True}},
    }
    hass = MagicMock()
    hass.data = {"frame_art_shuffler": {entry.entry_id: entry_data}}
    used = []

    async def _fast(hass, entry, tv_id, tv_name, staged, *a, **k):
        used.append(staged)
        return True

    check = AsyncMock(return_value=fits)
    with patch.object(shuffle, "async_check_eligible", check), \
         patch.object(shuffle, "_async_fast_path_shuffle", _fast), \
         patch.object(shuffle, "_resolve_active_moods", return_value=list(moods)), \
         patch.object(shuffle, "_async_select_image", AsyncMock(return_value=(None, 0, None, 0, False))), \
         patch.object(shuffle, "log_activity"):
        asyncio.run(shuffle._async_shuffle_tv_inner(
            hass, entry, TV, entry.data["tvs"][TV], "Test TV", "button", False, lambda s, m: None))
    return used, check


def _current_fp():
    return shuffle.get_tagset_fingerprint(_make_entry(), TV, tagsets=_TAGSETS)


def test_staged_under_the_same_rules_is_used_without_asking():
    used, check = _shuffle_with_staged({**STAGED_LOCAL, "tagset_fingerprint": _current_fp()}, None)
    assert len(used) == 1
    check.assert_not_called()


def test_staged_under_other_moods_that_still_fits_is_used():
    used, check = _shuffle_with_staged(
        {**STAGED_LOCAL, "tagset_fingerprint": _current_fp(), "moods": []}, {"staged": True}, moods=["night"])
    assert len(used) == 1 and used[0]["moods"] == ["night"]
    check.assert_awaited_once()


@pytest.mark.parametrize("fits", [{"staged": False}, None])
def test_staged_after_an_edit_that_rules_it_out_is_not_used(fits):
    used, _ = _shuffle_with_staged({**STAGED_LOCAL, "tagset_fingerprint": "old"}, fits)
    assert used == []


# -- a change that never reached the TV -----------------------------------------

@pytest.mark.parametrize("still_pending, busy, expected", [(True, False, 1), (False, False, 0), (True, True, 0)])
def test_shuffle_at_wake_for_a_change_that_never_reached_the_tv(still_pending, busy, expected):
    entry = _make_entry()
    entry_data = {"pending_reshuffles": {TV}, "upload_in_progress": {TV} if busy else set()}
    hass = MagicMock()
    hass.data = {"frame_art_shuffler": {entry.entry_id: entry_data}}

    async def _sleep(_):
        if not still_pending:
            entry_data["pending_reshuffles"].discard(TV)  # the shuffle that woke it succeeded

    shuffle_tv = AsyncMock()
    with patch.object(shuffle.asyncio, "sleep", _sleep), patch.object(shuffle, "async_shuffle_tv", shuffle_tv):
        asyncio.run(shuffle.async_reshuffle_if_pending(hass, entry, TV))
    assert shuffle_tv.await_count == expected
