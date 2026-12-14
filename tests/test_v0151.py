"""Tests for 0.15.1: CameraHub Quiet Mode gate, HTTP 409 non-backoff, and interactive live-open retry."""
from __future__ import annotations

import asyncio
import importlib
import sys
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
from aiohttp import web

sys.path.append(str(Path(__file__).resolve().parent.parent / "custom_components" / "vector_wirepod"))
import test_v050

CAMERA = importlib.import_module("custom_components.vector_wirepod.camera")
INIT = importlib.import_module("custom_components.vector_wirepod.__init__")
WIREPOD = importlib.import_module("custom_components.vector_wirepod.wirepod")
from test_v090 import _FakeData, _FakeEntry

SERIAL = "0dd1cafe"


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _QuietManagerStub:
    def __init__(self, phase: str = "idle", cryo: bool = False) -> None:
        self.cycle = type("Cycle", (), {"phase": phase})()
        self.cryosleep = type("Cryo", (), {"enabled": cryo})()
        self.seen = []

    def observe(self, robot_state, robot_reachable: bool = True) -> None:
        self.seen.append((robot_state, robot_reachable))


class CameraHubV0151Tests(unittest.TestCase):
    def test_quiet_mode_gates_camera_and_unblocks_on_release(self) -> None:
        clock = FakeClock()
        hub = WIREPOD.CameraHub(object(), WIREPOD.HubConfig("http://pod:8080", SERIAL), clock=clock)
        self.assertTrue(hub.can_start())
        hub.set_quiet_mode(True)
        self.assertFalse(hub.can_start())
        self.assertEqual(hub.state, WIREPOD.STATE_QUIET)
        self.assertTrue(hub.diagnostics()["quiet"])

        # Holding failure backoff clears when Quiet Mode turns off.
        hub._record_failure("old timeout")
        hub.set_quiet_mode(False)
        self.assertTrue(hub.can_start())
        self.assertEqual(hub.state, WIREPOD.STATE_IDLE)

        # Still obeys asleep and withheld precedence.
        hub.set_allowed(False)
        hub.set_quiet_mode(True)
        self.assertEqual(hub.state, WIREPOD.STATE_WITHHELD)
        hub.set_allowed(True)
        self.assertEqual(hub.state, WIREPOD.STATE_QUIET)

    def test_interactive_acquire_bypasses_stale_backoff_after_cooldown(self) -> None:
        clock = FakeClock(100.0)
        hub = WIREPOD.CameraHub(object(), WIREPOD.HubConfig("http://pod:8080", SERIAL), clock=clock)
        hub._record_failure("no frames")
        self.assertFalse(hub.can_start())

        # Inside cooldown (< 10s), interactive acquire does not hammer the pod.
        with mock.patch.object(hub, "_maybe_start") as start_mock:
            lease = hub.acquire(interactive=True)
            self.assertFalse(hub.can_start())
            lease._held = False
            start_mock.assert_called_once()

        # After cooldown (>= 10s), interactive live-open clears stale backoff.
        clock.now = 112.0
        with mock.patch.object(hub, "_maybe_start") as start_mock:
            lease = hub.acquire(interactive=True)
            self.assertTrue(hub.can_start())
            self.assertEqual(hub.state, WIREPOD.STATE_IDLE)
            lease._held = False
            start_mock.assert_called_once()

    def test_http_409_robot_asleep_and_quiet_avoid_backoff(self) -> None:
        seen = []
        mode = {"status": 409, "body": "error: robot_asleep\n"}

        async def body():
            async def cam_handler(request: web.Request) -> web.Response:
                seen.append(dict(request.query))
                return web.Response(status=mode["status"], text=mode["body"])

            app = web.Application()
            app.router.add_get("/cam-stream", cam_handler)
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            base = f"http://127.0.0.1:{runner.addresses[0][1]}"
            try:
                async with aiohttp.ClientSession() as session:
                    cfg = WIREPOD.HubConfig(base_url=base, serial=SERIAL, header_timeout_s=1.0, stall_timeout_s=1.0)
                    hub = WIREPOD.CameraHub(session, cfg)
                    lease = hub.acquire()
                    await hub._task
                    lease.release()
                    state_asleep = (hub.state, hub._asleep, hub._fails, hub.retry_in_s())

                    hub2 = WIREPOD.CameraHub(session, cfg)
                    mode["body"] = "error: quiet_mode_active\n"
                    lease2 = hub2.acquire()
                    await hub2._task
                    lease2.release()
                    state_quiet = (hub2.state, hub2._quiet, hub2._fails, hub2.retry_in_s())
                    return state_asleep, state_quiet
            finally:
                await runner.cleanup()

        state_asleep, state_quiet = asyncio.run(body())
        self.assertEqual(len(seen), 2)
        self.assertEqual(state_asleep, (WIREPOD.STATE_ASLEEP, True, 0, 0.0))
        self.assertEqual(state_quiet, (WIREPOD.STATE_QUIET, True, 0, 0.0))

    def test_finish_reachable_poll_syncs_quiet_state_and_camera_uses_interactive_acquire(self) -> None:
        async def body():
            hub = WIREPOD.CameraHub(object(), WIREPOD.HubConfig("http://pod:8080", SERIAL))
            coord = mock.Mock()
            coord.data = {}
            mgr = _QuietManagerStub()
            with (
                mock.patch.object(INIT.dr, "async_get", return_value=mock.Mock(async_get_device=lambda **kw: None), create=True),
                mock.patch.object(INIT, "_read_robot_state", new=mock.AsyncMock(return_value={"asleep": False})),
                mock.patch.object(INIT, "async_dispatcher_send"),
            ):
                await INIT._finish_reachable_poll(
                    mock.Mock(), coord, hub, mgr, object(), "entry", "http://pod:8080", SERIAL,
                    {"battery_level": 2}, {"enabled": True, "active": False, "holding_reserve": False},
                    60, True,
                )
                quiet_on = (hub.state, hub.diagnostics()["quiet"])
                await INIT._finish_reachable_poll(
                    mock.Mock(), coord, hub, mgr, object(), "entry", "http://pod:8080", SERIAL,
                    {"battery_level": 2}, {"enabled": False, "active": False, "holding_reserve": False},
                    60, True,
                )
                quiet_off = (hub.state, hub.diagnostics()["quiet"])
            return quiet_on, quiet_off

        quiet_on, quiet_off = asyncio.run(body())
        self.assertEqual(quiet_on, (WIREPOD.STATE_QUIET, True))
        self.assertEqual(quiet_off, (WIREPOD.STATE_IDLE, False))

        # Camera.handle_async_mjpeg_stream passes interactive=True to hub.acquire.
        calls = []
        fake_hub = mock.Mock()
        fake_hub.seq = 0
        fake_hub.cfg = WIREPOD.HubConfig("http://pod:8080", SERIAL)
        fake_hub.frame_size.return_value = None
        fake_hub.diagnostics.return_value = {"frame_size": None}

        def fake_acquire(*args, **kwargs):
            calls.append((args, kwargs))
            return mock.Mock()

        fake_hub.acquire.side_effect = fake_acquire
        fake_data = _FakeData(object(), "http://pod:8080", SERIAL)
        fake_data.hub = fake_hub
        fake_entry = _FakeEntry(fake_data)
        fake_entry.options = {}
        cam = CAMERA.VectorCamera(fake_entry)
        with mock.patch.object(CAMERA, "async_get_still_stream", new=mock.AsyncMock(return_value=None)):
            asyncio.run(cam.handle_async_mjpeg_stream(mock.Mock()))
        self.assertEqual(calls, [((), {"interactive": True})])


if __name__ == "__main__":
    unittest.main()
