"""Tests for config_entry helpers."""

from unittest.mock import MagicMock, patch

from custom_components.frame_art_shuffler.const import DOMAIN


class TestGetTvDevice:
    def test_looks_up_by_identifier_scoped_to_entry(self):
        from custom_components.frame_art_shuffler.config_entry import get_tv_device

        device = MagicMock()
        registry = MagicMock()
        registry.async_get_device_by_identifier = MagicMock(return_value=device)
        with patch("homeassistant.helpers.device_registry.async_get", return_value=registry):
            assert get_tv_device(MagicMock(), "entry1", "tv1") is device
        registry.async_get_device_by_identifier.assert_called_once_with((DOMAIN, "tv1"), "entry1")
        registry.async_get_device.assert_not_called()  # deprecated in HA 2026.12
