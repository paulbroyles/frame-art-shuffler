"""Tests for frame_tv.py — _upload_detecting_deep_sleep."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.frame_art_shuffler.frame_tv import (
    FrameArtDeepSleepError,
    _upload_detecting_deep_sleep,
)

_IP = "192.168.1.100"
_PATH = "/tmp/test.jpg"
_MATTE = "none"

# Patch target for the two module-level constants so tests run in milliseconds.
_POLL = "custom_components.frame_art_shuffler.frame_tv._DEEP_SLEEP_POLL_SECS"
_THRESHOLD = "custom_components.frame_art_shuffler.frame_tv._DEEP_SLEEP_FAIL_THRESHOLD"
_REST = "custom_components.frame_art_shuffler.frame_tv._check_rest_state"


class TestUploadDetectingDeepSleep:
    def test_fast_upload_returns_content_id(self):
        """Upload finishes before the first REST poll — content_id returned, no REST call made."""
        async def _run():
            art = MagicMock()
            art.upload = AsyncMock(return_value="MY_F001")

            with patch(_REST) as mock_rest, patch(_POLL, 0.05):
                mock_rest.return_value = (True, True)
                result = await _upload_detecting_deep_sleep(art, _PATH, _MATTE, _IP)

            assert result == "MY_F001"
            mock_rest.assert_not_called()

        asyncio.run(_run())

    def test_deep_sleep_raises_after_threshold_dark_polls(self):
        """Upload hangs + REST always dark → FrameArtDeepSleepError after FAIL_THRESHOLD polls."""
        async def _run():
            art = MagicMock()

            async def hanging_upload(*args, **kwargs):
                await asyncio.sleep(9999)

            art.upload = hanging_upload

            with patch(_REST) as mock_rest, patch(_POLL, 0.01), patch(_THRESHOLD, 2):
                mock_rest.return_value = (False, False)
                with pytest.raises(FrameArtDeepSleepError):
                    await _upload_detecting_deep_sleep(art, _PATH, _MATTE, _IP)

            assert mock_rest.call_count >= 2

        asyncio.run(_run())

    def test_single_dark_poll_does_not_abort(self):
        """One dark REST poll (below threshold) is tolerated; upload still completes."""
        async def _run():
            upload_done = asyncio.Event()

            art = MagicMock()

            async def slow_upload(*args, **kwargs):
                # Complete after the event is set externally.
                await upload_done.wait()
                return "MY_F002"

            art.upload = slow_upload

            poll_count = 0

            async def mock_rest(*args, **kwargs):
                nonlocal poll_count
                poll_count += 1
                if poll_count == 1:
                    # Dark on first poll — set event so upload completes before second poll.
                    upload_done.set()
                    return (False, False)
                return (True, True)

            with patch(_REST, side_effect=mock_rest), patch(_POLL, 0.01), patch(_THRESHOLD, 2):
                result = await _upload_detecting_deep_sleep(art, _PATH, _MATTE, _IP)

            assert result == "MY_F002"

        asyncio.run(_run())

    def test_upload_exception_propagates(self):
        """art.upload() raises → exception propagates unchanged (no deep-sleep wrapping)."""
        async def _run():
            art = MagicMock()
            art.upload = AsyncMock(side_effect=ConnectionError("TV disconnected"))

            with patch(_REST) as mock_rest, patch(_POLL, 0.05):
                mock_rest.return_value = (True, True)
                with pytest.raises(ConnectionError, match="TV disconnected"):
                    await _upload_detecting_deep_sleep(art, _PATH, _MATTE, _IP)

        asyncio.run(_run())

    def test_upload_task_cancelled_on_deep_sleep(self):
        """After FrameArtDeepSleepError, the underlying upload task is cancelled (not leaked)."""
        async def _run():
            upload_started = asyncio.Event()
            upload_cancelled = asyncio.Event()

            art = MagicMock()

            async def hanging_upload(*args, **kwargs):
                upload_started.set()
                try:
                    await asyncio.sleep(9999)
                except asyncio.CancelledError:
                    upload_cancelled.set()
                    raise

            art.upload = hanging_upload

            with patch(_REST) as mock_rest, patch(_POLL, 0.01), patch(_THRESHOLD, 2):
                mock_rest.return_value = (False, False)
                with pytest.raises(FrameArtDeepSleepError):
                    await _upload_detecting_deep_sleep(art, _PATH, _MATTE, _IP)

            # Give the event loop a moment to settle task cleanup.
            await asyncio.sleep(0.01)
            assert upload_cancelled.is_set(), "Upload task was not cancelled after deep-sleep abort"

        asyncio.run(_run())


class TestProgressLogOffload:
    """_log_progress must not do file I/O on the event loop thread.

    Home Assistant's blocking-call detector flagged the synchronous
    open(PROGRESS_LOG_FILE, "a") inside _log_progress, reached via
    set_art_on_tv_deleteothers while running in the loop.
    """

    def test_writes_inline_when_no_loop_running(self):
        from custom_components.frame_art_shuffler import frame_tv

        calls = []
        with patch.object(frame_tv, "_write_progress", side_effect=lambda m: calls.append(m)):
            frame_tv._log_progress("no loop")

        assert calls == ["no loop"]

    def test_write_runs_off_the_loop_thread(self):
        """The file write must land on a different thread than the event loop."""
        import threading
        from custom_components.frame_art_shuffler import frame_tv

        async def _run():
            loop_thread = threading.get_ident()
            done = threading.Event()
            seen = {}

            def _capture(msg):
                seen["thread"] = threading.get_ident()
                seen["msg"] = msg
                done.set()

            with patch.object(frame_tv, "_write_progress", side_effect=_capture):
                frame_tv._log_progress("in loop")
                await asyncio.get_running_loop().run_in_executor(None, done.wait, 5)

            assert seen["msg"] == "in loop"
            assert seen["thread"] != loop_thread, "write ran on the event loop thread"

        asyncio.run(_run())

    def test_clear_progress_runs_off_the_loop_thread(self):
        import threading
        from custom_components.frame_art_shuffler import frame_tv

        async def _run():
            loop_thread = threading.get_ident()
            done = threading.Event()
            seen = {}

            def _capture():
                seen["thread"] = threading.get_ident()
                done.set()

            with patch.object(frame_tv, "_truncate_progress", side_effect=_capture):
                frame_tv._clear_progress()
                await asyncio.get_running_loop().run_in_executor(None, done.wait, 5)

            assert seen["thread"] != loop_thread, "truncate ran on the event loop thread"

        asyncio.run(_run())

    def test_log_progress_still_logs_immediately(self):
        """The logger call stays synchronous — only the file write is deferred."""
        from custom_components.frame_art_shuffler import frame_tv

        with patch.object(frame_tv, "_write_progress"):
            with patch.object(frame_tv._LOGGER, "info") as mock_info:
                frame_tv._log_progress("hello")
        mock_info.assert_called_once_with("hello")


# ---------------------------------------------------------------------------
# Silent operations never wake the TV (2026-12-13)
#
# One magic packet lights a sleeping Frame's screen (measured on our TV: the TV
# sent art_mode_changed/on 2.5 s after the single "network wake only" packet, and
# the screen-off poll fired ~5 min later). So a silent (screen_on=False) operation
# that finds the TV in deep sleep must give up instead of sending Wake-on-LAN.
# ---------------------------------------------------------------------------

_FT = "custom_components.frame_art_shuffler.frame_tv"


def _unreachable_client(ip=_IP, side_effect=None):
    client = MagicMock()
    client.ip = ip
    client.ensure_connected = AsyncMock(side_effect=side_effect or OSError("timed out"))
    return client


def _token_exists():
    token = MagicMock()
    token.exists.return_value = True
    return MagicMock(return_value=token)


class TestEnsureTvReachableSilent:
    def test_silent_deep_sleep_raises_without_wol(self):
        from custom_components.frame_art_shuffler.frame_tv import _ensure_tv_reachable

        async def _run():
            client = _unreachable_client()
            with patch(f"{_FT}.tv_on", new=AsyncMock()) as mock_on, \
                 patch(f"{_FT}._send_wake_on_lan") as mock_wol:
                with pytest.raises(FrameArtDeepSleepError):
                    await _ensure_tv_reachable(
                        client, mac_address="aa:bb", screen_on=False, pre_network_awake=False,
                    )
            mock_on.assert_not_called()
            mock_wol.assert_not_called()

        asyncio.run(_run())

    def test_silent_network_awake_returns_without_wol(self):
        """REST says the network is up: let the caller retry the connection, no packet."""
        from custom_components.frame_art_shuffler.frame_tv import _ensure_tv_reachable

        async def _run():
            client = _unreachable_client()
            with patch(f"{_FT}.tv_on", new=AsyncMock()) as mock_on, \
                 patch(f"{_FT}._send_wake_on_lan") as mock_wol:
                await _ensure_tv_reachable(
                    client, mac_address="aa:bb", screen_on=False, pre_network_awake=True,
                )
            mock_on.assert_not_called()
            mock_wol.assert_not_called()

        asyncio.run(_run())

    def test_visible_operation_still_wakes(self):
        from custom_components.frame_art_shuffler.frame_tv import _ensure_tv_reachable

        async def _run():
            client = _unreachable_client()
            client.ensure_connected = AsyncMock(side_effect=[OSError("asleep"), None])
            with patch(f"{_FT}.tv_on", new=AsyncMock()) as mock_on:
                await _ensure_tv_reachable(client, mac_address="aa:bb", screen_on=True)
            mock_on.assert_awaited_once()

        asyncio.run(_run())


class TestSetArtSilentNeverWakes:
    def test_silent_upload_to_sleeping_tv_raises_without_wol(self, tmp_path):
        from custom_components.frame_art_shuffler.frame_tv import set_art_on_tv_deleteothers

        art = tmp_path / "art.jpg"
        art.write_bytes(b"\xff\xd8 fake jpeg")

        async def _run():
            client = _unreachable_client()
            with patch(f"{_FT}._token_path", new=_token_exists()), \
                 patch(f"{_FT}._check_rest_state", new=AsyncMock(return_value=(False, False))), \
                 patch(f"{_FT}._log_file_details"), \
                 patch(f"{_FT}.tv_on", new=AsyncMock()) as mock_on, \
                 patch(f"{_FT}._send_wake_on_lan") as mock_wol:
                with pytest.raises(FrameArtDeepSleepError):
                    await set_art_on_tv_deleteothers(
                        client, str(art), mac_address="aa:bb", screen_on=False,
                    )
            mock_on.assert_not_called()
            mock_wol.assert_not_called()

        asyncio.run(_run())

    def test_visible_wake_skipped_when_file_removed_while_waiting(self, tmp_path):
        """The 2026-12-05 21:10 case: the requester gave up and deleted the file while
        the connectivity check stalled. Don't light the screen for a dead upload."""
        from custom_components.frame_art_shuffler.frame_tv import (
            FrameArtUploadError,
            set_art_on_tv_deleteothers,
        )

        art = tmp_path / "art_pending.jpg"
        art.write_bytes(b"\xff\xd8 fake jpeg")

        async def _stall_then_fail(*args, **kwargs):
            art.unlink()  # the manager deletes its file while we wait
            raise OSError("timed out during opening handshake")

        async def _run():
            client = _unreachable_client(side_effect=_stall_then_fail)
            with patch(f"{_FT}._token_path", new=_token_exists()), \
                 patch(f"{_FT}._log_file_details"), \
                 patch(f"{_FT}.tv_on", new=AsyncMock()) as mock_on:
                with pytest.raises(FrameArtUploadError, match="removed while waiting"):
                    await set_art_on_tv_deleteothers(
                        client, str(art), mac_address="aa:bb", screen_on=True,
                    )
            mock_on.assert_not_called()

        asyncio.run(_run())
