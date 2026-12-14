"""Tests for 0.15.0: Backlight brightness slider (number) and light/slider sync."""
from __future__ import annotations

import asyncio
import contextlib
import sys
import types
import unittest
from unittest import mock

import aiohttp
from aiohttp import web

from test_v090 import CONST, HA_ERROR, NUMBER, NUMBER_MODE, _FakeData, _FakeEntry
from test_v0130 import _bind_test_entity
import importlib

LIGHT = importlib.import_module("custom_components.vector_wirepod.light")
WIREPOD = importlib.import_module("custom_components.vector_wirepod.wirepod")
SERIAL = "0dd1cafe"


def _make_backlight_app(state: dict, seen: list) -> web.Application:
    """Fake pod: GET/POST /api-sdk/backlight like the real one (404 when unsupported)."""
    async def backlight(request: web.Request) -> web.Response:
        seen.append((request.method, dict(request.query)))
        if state.get("unsupported"):
            return web.Response(status=404, text="not found")
        if state.get("fail"):
            return web.Response(status=500, text="boom")
        if request.method == "POST":
            state["level"] = int(request.query["level"])
        return web.json_response({"ok": True, "level": state["level"]})

    app = web.Application()
    app.router.add_route("*", "/api-sdk/backlight", backlight)
    return app


async def _with_pod(state: dict, seen: list, body):
    runner = web.AppRunner(_make_backlight_app(state, seen))
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    base = f"http://127.0.0.1:{runner.addresses[0][1]}"
    try:
        async with aiohttp.ClientSession() as session:
            return await body(session, base)
    finally:
        await runner.cleanup()


class _CryoManager:
    """Manager stub: Cryosleep displacement on demand, records manual-backlight notes."""

    def __init__(self, displaced: bool = False, saved: int | None = None) -> None:
        self.notes = 0
        self.cryosleep = type("C", (), {"enabled": displaced, "saved_backlight": saved,
                                        "holding_reserve": False, "phase": "off"})()

    def quiet_is_on(self) -> bool:
        return False

    def cancel_cycle(self, why: str) -> None:
        assert why

    def add_cryosleep_listener(self, cb):
        return lambda: None

    def note_manual_backlight(self) -> None:
        self.notes += 1


class BacklightSliderTests(unittest.TestCase):
    def test_entity_shape(self) -> None:
        async def body(session, base):
            return NUMBER.VectorBacklightNumber(_FakeEntry(_FakeData(session, base, SERIAL)))

        ent = asyncio.run(_with_pod({"level": 5}, [], body))
        self.assertEqual((ent._attr_unique_id, ent._attr_name), (f"{SERIAL}_backlight_level", "Backlight brightness"))
        self.assertEqual(ent._attr_mode, NUMBER_MODE.SLIDER)
        self.assertEqual((ent._attr_native_min_value, ent._attr_native_max_value, ent._attr_native_step),
                         (0.0, float(WIREPOD.BACKLIGHT_MAX), 1.0))
        self.assertEqual(WIREPOD.BACKLIGHT_MAX, 20)

    def test_update_reads_level_and_unsupported_is_unavailable(self) -> None:
        state, seen = {"level": 7}, []

        async def body(session, base):
            ent = NUMBER.VectorBacklightNumber(_FakeEntry(_FakeData(session, base, SERIAL)))
            await ent.async_update()
            first = (ent.available, ent.native_value, ent.extra_state_attributes)
            state["unsupported"] = True
            await ent.async_update()
            second = (ent.available, ent.native_value)
            state["unsupported"], state["fail"] = False, True
            await ent.async_update()
            return first, second, (ent.available, ent.native_value)

        first, second, third = asyncio.run(_with_pod(state, seen, body))
        self.assertEqual(first, (True, 7.0, {"max_level": 20}))
        self.assertEqual(second, (False, None))
        self.assertEqual(third, (False, None))

    def test_set_writes_level_notes_manual_and_rejects_bad_values(self) -> None:
        state, seen, writes = {"level": 3}, [], []

        async def body(session, base):
            data = _FakeData(session, base, SERIAL)
            data.manager = _CryoManager()
            ent = NUMBER.VectorBacklightNumber(_FakeEntry(data))
            ent.async_write_ha_state = lambda: writes.append(ent.native_value)
            await ent.async_set_native_value(12.0)
            await ent.async_set_native_value(0.4)          # rounds to 0 = off
            for bad in (-1.0, 21.0, True, "5"):
                with self.assertRaises(HA_ERROR):
                    await ent.async_set_native_value(bad)
            state["unsupported"] = True
            with self.assertRaises(HA_ERROR):
                await ent.async_set_native_value(4.0)
            return ent.native_value, state["level"], data.manager.notes

        value, pod_level, notes = asyncio.run(_with_pod(state, seen, body))
        self.assertEqual((value, pod_level), (0.0, 0))
        self.assertEqual(writes, [12.0, 0.0])
        self.assertEqual(notes, 3)                          # two writes plus the refused unsupported one
        posts = [q["level"] for m, q in seen if m == "POST"]
        self.assertEqual(posts, ["12", "0", "4"])

    def test_unreachable_robot_skips_the_read(self) -> None:
        state, seen = {"level": 7}, []

        async def body(session, base):
            data = _FakeData(session, base, SERIAL)
            ent = NUMBER.VectorBacklightNumber(_FakeEntry(data))
            await ent.async_update()
            first = (ent.available, ent.native_value)
            data.coordinator.data = {"robot_reachable": False}
            await ent.async_update()
            return first, (ent.available, ent.native_value)

        first, second = asyncio.run(_with_pod(state, seen, body))
        self.assertEqual(first, (True, 7.0))
        self.assertEqual(second, (False, None))
        self.assertEqual(len(seen), 1)                      # no request while the robot is unreachable

    def test_cryosleep_refuses_writes_and_keeps_saved_level(self) -> None:
        state, seen = {"level": 0}, []

        async def body(session, base):
            data = _FakeData(session, base, SERIAL)
            data.manager = _CryoManager(displaced=True, saved=9)
            ent = NUMBER.VectorBacklightNumber(_FakeEntry(data))
            await ent.async_update()
            shown = ent.native_value
            with self.assertRaises(HA_ERROR):
                await ent.async_set_native_value(5.0)
            return shown, ent.available

        shown, available = asyncio.run(_with_pod(state, seen, body))
        self.assertEqual(shown, 9.0)                        # pre-Cryosleep level, not the enforced 0
        self.assertFalse(available)
        self.assertFalse(any(m == "POST" for m, _ in seen))


class BacklightSyncTests(unittest.TestCase):
    """Light and slider stay in step through the real SIGNAL_BACKLIGHT subscriptions."""

    def _bus(self):
        signals: dict = {}

        def _connect(hass, signal, target):
            is_cb = getattr(sys.modules["homeassistant.core"], "is_callback", None)
            if not (is_cb(target) if callable(is_cb) else bool(getattr(target, "_hass_callback", False))):
                raise AssertionError(f"dispatcher callback for {signal!r} is not @callback-decorated")
            signals.setdefault(signal, []).append(target)
            return lambda: None

        def _send(hass, signal, *args):
            for fn in list(signals.get(signal, ())):
                fn(*args)

        stack = contextlib.ExitStack()
        for mod in (NUMBER, LIGHT):
            stack.enter_context(mock.patch.object(mod, "async_dispatcher_connect", _connect))
            stack.enter_context(mock.patch.object(mod, "async_dispatcher_send", _send))
        return stack, signals

    def test_writes_reach_the_other_entity_through_subscriptions(self) -> None:
        state, seen = {"level": 4}, []

        async def body(session, base):
            stack, signals = self._bus()
            with stack:
                data = _FakeData(session, base, SERIAL)
                data.manager = _CryoManager()
                num = NUMBER.VectorBacklightNumber(_FakeEntry(data))
                light = LIGHT.FaceBacklight(_FakeEntry(data))
                hass = types.SimpleNamespace()
                await _bind_test_entity(num, hass)
                await _bind_test_entity(light, hass)
                subscribed = len(signals.get(CONST.SIGNAL_BACKLIGHT.format(SERIAL), []))
                await num.async_set_native_value(15.0)
                after_slider = (light._level, light.brightness)
                await light.async_turn_on(brightness=51)       # 51/255*20 rounds to 4
                after_light = num.native_value
                await light.async_turn_off()
                return subscribed, after_slider, after_light, num.native_value

        subscribed, after_slider, after_light, after_off = asyncio.run(_with_pod(state, seen, body))
        self.assertEqual(subscribed, 2)                         # the slider and the light
        self.assertEqual(after_slider, (15, 191))
        self.assertEqual(after_light, 4.0)
        self.assertEqual(after_off, 0.0)

    def test_announced_values_are_validated(self) -> None:
        async def body(session, base):
            data = _FakeData(session, base, SERIAL)
            num = NUMBER.VectorBacklightNumber(_FakeEntry(data))
            light = LIGHT.FaceBacklight(_FakeEntry(data))
            for ent in (num, light):
                ent.async_write_ha_state = lambda: None
            num._level = light._level = 6
            for bad in (True, -1, 21, "7", None, 7.0):
                num.took_announced(bad)
                light.took_announced(bad)
            return num._level, light._level

        self.assertEqual(asyncio.run(_with_pod({"level": 6}, [], body)), (6, 6))


if __name__ == "__main__":
    unittest.main()
