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


# ---------------------------------------------------------------------------
# Vendored samsungframetv 4.4.0: behaviour we rely on
# ---------------------------------------------------------------------------

class TestFrameArtClientNoAnswer:
    """select_image / delete_list must raise when the TV doesn't answer.

    Upstream sends both as no_reply requests and returns None on timeout; our
    subclass turns that back into an error so a shuffle isn't reported as done.
    """

    def _client(self):
        from custom_components.frame_art_shuffler.frame_tv import _FrameArtClient

        return _FrameArtClient(host="192.0.2.1", port=8002, timeout=1)

    def test_select_image_raises_on_no_answer(self):
        client = self._client()
        client._send_art_request = AsyncMock(return_value=None)
        with pytest.raises(Exception, match="did not answer"):
            asyncio.run(client.select_image("MY_F0001", show=False))

    def test_select_image_returns_reply(self):
        client = self._client()
        client._send_art_request = AsyncMock(return_value={"event": "select_image"})
        assert asyncio.run(client.select_image("MY_F0001")) == {"event": "select_image"}
        sent = client._send_art_request.call_args.args[0]
        assert sent["request"] == "select_image"
        assert sent["content_id"] == "MY_F0001"

    def test_delete_list_raises_on_no_answer(self):
        client = self._client()
        client._send_art_request = AsyncMock(return_value=None)
        with pytest.raises(Exception, match="did not answer"):
            asyncio.run(client.delete_list(["MY_F0001"]))

    def test_constructor_does_no_io(self):
        """4.x no longer calls the blocking get_token() from __init__."""
        with patch(
            "custom_components.frame_art_shuffler.samsungframetv.async_art.SamsungTVAsyncArt.get_token",
            side_effect=AssertionError("blocking get_token called"),
        ):
            self._client()


class TestReconnectResetsArtService:
    def test_fresh_connection_clears_library_cooldown(self):
        from custom_components.frame_art_shuffler.frame_tv import TVConnectionManager

        mgr = TVConnectionManager("192.0.2.1")
        art = mgr.art
        art._art_unavailable_until = 10**12  # library is failing fast
        art._art_cooldown = 240
        art.start_listening = AsyncMock(return_value=True)

        with patch(
            "custom_components.frame_art_shuffler.frame_tv._ensure_token", new=AsyncMock(),
        ):
            asyncio.run(mgr.ensure_connected())

        assert art.art_service_available
        assert art._art_cooldown == 0
        art.start_listening.assert_awaited_once()


class _FakeConnection:
    """Stands in for a websocket: recv() waits until it is closed, close() can be held up."""

    def __init__(self):
        from websockets.protocol import State

        self.state = State.OPEN
        self.gone = asyncio.Event()
        self.may_close = asyncio.Event()
        self.may_close.set()

    async def recv(self):
        await self.gone.wait()
        raise RuntimeError("closed")

    async def close(self):
        from websockets.protocol import State

        await self.may_close.wait()
        self.state = State.CLOSED
        self.gone.set()


class TestSharedConnection:
    """Tasks reconnecting at the same time must not break each other's connection.

    When they did, requests timed out and the screen poll hung until the TV next slept,
    so nothing was staged and the screen-off shuffle was skipped (2026-12-17).
    """

    def _client(self, opened):
        from custom_components.frame_art_shuffler.frame_tv import _FrameArtClient

        client = _FrameArtClient(host="192.0.2.1", port=8002, timeout=1)

        async def _open():
            await asyncio.sleep(0)
            client.connection = _FakeConnection()
            opened.append(client.connection)
            return client.connection

        client.open = _open
        client.get_artmode = AsyncMock(return_value="on")
        return client

    def test_close_leaves_a_newer_connection_alone(self):
        async def _run():
            opened = []
            client = self._client(opened)
            await client.start_listening()
            opened[0].may_close.clear()  # the TV is slow to answer the close
            closing = asyncio.create_task(client.close())
            await asyncio.sleep(0)

            await client.start_listening()  # another task reconnects meanwhile
            opened[0].may_close.set()
            await asyncio.wait_for(closing, 1)  # used to wait on the new listener forever

            assert client.connection is opened[1]
            assert client.is_listening()
            await client.close()

        asyncio.run(_run())

    def test_concurrent_reconnects_share_one_connection(self):
        async def _run():
            opened = []
            client = self._client(opened)
            await asyncio.gather(*(client.start_listening() for _ in range(5)))
            assert len(opened) == 1
            assert client.is_listening()
            await client.close()

        asyncio.run(_run())

    def test_listens_to_the_new_connection_when_an_old_listener_is_left(self):
        async def _run():
            opened = []
            client = self._client(opened)
            await client.start_listening()
            client.connection = _FakeConnection()
            assert not client.is_listening()
            await client.start_listening()
            assert client.is_listening()
            await client.close()
            opened[0].gone.set()

        asyncio.run(_run())

    def test_failed_probe_does_not_close_a_replaced_connection(self):
        from custom_components.frame_art_shuffler.frame_tv import TVConnectionManager

        async def _run():
            opened = []
            mgr = TVConnectionManager("192.0.2.1")
            mgr._art = art = self._client(opened)
            await art.start_listening()

            async def _probe():
                await art.close()
                await art._connect_and_listen()
                raise RuntimeError("no answer on the old connection")

            art.get_artmode = _probe
            with patch(
                "custom_components.frame_art_shuffler.frame_tv._ensure_token", new=AsyncMock(),
            ):
                await mgr.ensure_connected()
            assert len(opened) == 2
            assert art.connection is opened[1]
            assert art.is_listening()
            await art.close()

        asyncio.run(_run())

    def test_a_pause_begun_on_an_old_connection_does_not_block_a_new_one(self):
        """The TV fell asleep, was woken, and the old connection's last request timed out late."""
        import time
        from custom_components.frame_art_shuffler.frame_tv import TVConnectionManager

        async def _run():
            opened = []
            mgr = TVConnectionManager("192.0.2.1")
            mgr._art = art = self._client(opened)
            await art.start_listening()
            mgr._last_art_ok = asyncio.get_event_loop().time()   # within the probe-skip window
            art._art_cooldown = 60
            art._art_unavailable_until = time.monotonic() + 60
            probes = []

            async def _probe():
                probes.append(art.art_service_available)
                return "on"

            art.get_artmode = _probe
            await mgr.ensure_connected()
            assert probes == [True]
            assert len(opened) == 1
            await art.close()

        asyncio.run(_run())


class TestFrameArtClientFileIO:
    """Token and image reads happen in an executor, not on the event loop."""

    def _client(self, token_file):
        from custom_components.frame_art_shuffler.frame_tv import _FrameArtClient

        return _FrameArtClient(host="192.0.2.1", port=8002, timeout=1, token_file=str(token_file))

    def test_token_served_from_memory_after_load(self, tmp_path):
        tok = tmp_path / "tv.token"
        tok.write_text("12345678")
        client = self._client(tok)
        asyncio.run(client.load_token())
        tok.unlink()  # a disk read now would return None
        with patch("builtins.open", side_effect=AssertionError("disk read on loop")):
            assert client._get_token() == "12345678"

    def test_missing_token_file_does_not_reread(self, tmp_path):
        client = self._client(tmp_path / "missing.token")
        asyncio.run(client.load_token())
        with patch("builtins.open", side_effect=AssertionError("disk read on loop")):
            assert client._get_token() is None

    def test_remote_reads_and_saves_the_token_off_the_loop(self, tmp_path):
        import threading

        from custom_components.frame_art_shuffler import frame_tv
        from custom_components.frame_art_shuffler.samsungframetv.async_connection import (
            SamsungTVWSAsyncConnection,
        )

        tok = tmp_path / "tv.token"
        tok.write_text("12345678")
        with patch.object(frame_tv, "_token_path", return_value=tok):
            remote = frame_tv._make_remote("192.0.2.1")
        seen, main, real_open = [], threading.current_thread(), open

        def _open(file, *args, **kwargs):
            if str(file) == str(tok):
                assert threading.current_thread() is not main, "token file touched on the loop"
            return real_open(file, *args, **kwargs)

        async def _library_open(self):
            seen.append(self._get_token())
            self._set_token("87654321")
            return "conn"

        with patch.object(SamsungTVWSAsyncConnection, "open", _library_open), \
             patch("builtins.open", _open):
            assert asyncio.run(remote.open()) == "conn"
        assert seen == ["12345678"]
        assert tok.read_text() == "87654321"  # already saved when open() returns

    def test_upload_path_sends_bytes_with_suffix_type(self, tmp_path):
        from custom_components.frame_art_shuffler.samsungframetv.async_art import SamsungTVAsyncArt

        img = tmp_path / "art.jpg"
        img.write_bytes(b"\xff\xd8jpegdata")
        client = self._client(tmp_path / "t.token")
        with patch.object(SamsungTVAsyncArt, "upload", new=AsyncMock(return_value="MY_F0001")) as up:
            result = asyncio.run(client.upload(str(img), matte="none", timeout=5))
        assert result == "MY_F0001"
        args, kwargs = up.call_args
        assert args[0] == b"\xff\xd8jpegdata"
        assert kwargs["file_type"] == "jpg"
        assert kwargs["matte"] == "none"
