"""Tests for 0.14.2: transient pod retry and non-empty unreachable error detail."""
from __future__ import annotations

import asyncio
import importlib
import sys
import types
import unittest
from unittest import mock

from test_v0120 import PKG, SERIAL, _install_extra_stubs

_install_extra_stubs()
CONST = importlib.import_module(f"{PKG}.const")
WIREPOD = importlib.import_module(f"{PKG}.wirepod")
INIT = importlib.import_module(f"{PKG}")
UPDATE_FAILED = sys.modules["homeassistant.helpers.update_coordinator"].UpdateFailed


def _make_test_coord():
    hass = types.SimpleNamespace()
    entry = types.SimpleNamespace(
        entry_id=f"entry_{SERIAL}",
        data={CONST.CONF_WIREPOD_URL: "http://pod:8080", CONST.CONF_SERIAL: SERIAL},
        options={},
    )
    hub = types.SimpleNamespace(
        set_robot_reachable=mock.Mock(),
        set_robot_asleep=mock.Mock(),
        frame_size=lambda: None,
    )
    manager = types.SimpleNamespace(
        cycle=types.SimpleNamespace(phase="idle"),
        cryosleep=types.SimpleNamespace(enabled=False),
        observe=mock.Mock(),
        coordinator=None,
    )
    with (
        mock.patch.object(INIT, "DataUpdateCoordinator", side_effect=lambda h, l, **kw: types.SimpleNamespace(data=None, update_interval=kw["update_interval"], update_method=kw["update_method"])),
        mock.patch.object(INIT, "_sync_device_model"),
    ):
        return INIT._make_coordinator(hass, entry, object(), hub, manager), hub, manager


class TestTransientRetry(unittest.TestCase):
    def test_single_timeout_on_quiet_and_battery_recovers(self) -> None:
        coord, hub, _mgr = _make_test_coord()
        quiet_calls = 0
        batt_calls = 0

        async def fake_quiet(_s, _b, _ser):
            nonlocal quiet_calls
            quiet_calls += 1
            if quiet_calls == 1:
                raise TimeoutError()
            return {"quiet": False}

        async def fake_batt(_s, _b, _ser, _t):
            nonlocal batt_calls
            batt_calls += 1
            if batt_calls == 1:
                raise TimeoutError()
            return {"battery_level": 2, "battery_volts": 3.9}

        async def fake_state(_s, _b, _ser):
            return {"asleep": False}

        with (
            mock.patch.object(INIT, "get_quiet_mode", side_effect=fake_quiet),
            mock.patch.object(INIT, "get_battery", side_effect=fake_batt),
            mock.patch.object(INIT, "_read_robot_state", side_effect=fake_state),
            mock.patch.object(INIT, "_sync_device_model"),
            mock.patch.object(INIT, "async_dispatcher_send"),
            mock.patch.object(asyncio, "sleep", new=mock.AsyncMock()) as sleep_mock,
        ):
            out = asyncio.run(coord.update_method())

        self.assertEqual(quiet_calls, 2)
        self.assertEqual(batt_calls, 2)
        self.assertEqual(sleep_mock.await_count, 2)
        self.assertTrue(out["robot_reachable"])
        hub.set_robot_reachable.assert_called_with(True)

    def test_consecutive_timeouts_include_exception_type_name(self) -> None:
        coord, hub, _mgr = _make_test_coord()
        with (
            mock.patch.object(INIT, "get_quiet_mode", side_effect=TimeoutError()),
            mock.patch.object(asyncio, "sleep", new=mock.AsyncMock()),
        ):
            with self.assertRaises(UPDATE_FAILED) as ctx:
                asyncio.run(coord.update_method())

        self.assertIn("TimeoutError", str(ctx.exception))
        hub.set_robot_reachable.assert_called_with(False, "wire-pod unreachable")

    def test_wirepod_error_is_not_retried_as_pod_outage(self) -> None:
        coord, hub, _mgr = _make_test_coord()
        batt = mock.AsyncMock(side_effect=WIREPOD.WirePodError("robot offline"))
        with (
            mock.patch.object(INIT, "get_quiet_mode", new=mock.AsyncMock(return_value={})),
            mock.patch.object(INIT, "get_battery", batt),
        ):
            out = asyncio.run(coord.update_method())

        self.assertEqual(batt.await_count, 1)
        self.assertFalse(out["robot_reachable"])
        self.assertIn("robot offline", out["error"])
        hub.set_robot_reachable.assert_called_once()


if __name__ == "__main__":
    unittest.main()

class TestDeviceRegistryCompatibility(unittest.TestCase):
    def test_device_model_uses_supported_identifier_lookup(self) -> None:
        registry = mock.Mock()
        registry.async_get_device.return_value = types.SimpleNamespace(
            id="device", manufacturer="old", model="old")
        hub = types.SimpleNamespace(frame_size=lambda: (1280, 720))
        with mock.patch.object(INIT.dr, "async_get", return_value=registry, create=True):
            INIT._sync_device_model(object(), "entry", SERIAL, hub)
        registry.async_get_device.assert_called_once_with(identifiers={(INIT.DOMAIN, SERIAL)})
        registry.async_update_device.assert_called_once()
