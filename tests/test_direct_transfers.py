"""Direct media policy exercised with a scripted hub, no real recordings."""
import unittest
from unittest.mock import patch

import test_api
from test_api import api, CAMERA, _StubMediaSession


class DirectMedia(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = api.H500Client("test.invalid", "", "", "")
        self.responses = [test_api.MediaSessionLogTest.VIDEO, test_api.MediaSessionLogTest.FINISHED]
        self.open = self.enterContext(patch.object(api, "H500MediaSession",
            side_effect=lambda **kw: _StubMediaSession(self.responses)))

    async def read(self, kind="playback", start=10, camera=CAMERA, channels=None):
        return b"".join([data async for data in self.client.iter_recording(
            camera, start, 20, kind, channels)])

    async def test_replay_key_expiration_and_health_bypass(self):
        first = await self.read()
        self.assertEqual(await self.read(), first)
        self.assertEqual(self.open.call_count, 1)
        self.assertEqual(self.client.session_health["sessions"], 1)
        self.assertEqual(self.client.session_health["direct"]["cache_hits"], 1)
        await self.read("healthcheck")
        await self.read("download")
        await self.read(channels=[2])
        await self.read(camera=dict(CAMERA, device_id="other"))
        await self.read(start=11)
        self.assertEqual(self.open.call_count, 6)
        clock = api.time.monotonic() + 91
        with patch.object(api.time, "monotonic", return_value=clock):
            self.assertEqual(self.client.session_health["direct"]["cached_bytes"], 0)
        await self.read()
        self.assertEqual(self.open.call_count, 7)

    async def test_cache_budget_and_oversize_stream(self):
        with patch.object(api, "CACHE_BYTES", 188):
            await self.read()
            await self.read(start=11)
            self.assertEqual(self.client.session_health["direct"]["cached_clips"], 1)
            self.responses.insert(0, test_api.MediaSessionLogTest.VIDEO)
            self.assertEqual(len(await self.read()), 376)
            self.assertFalse(self.client.direct.cache)
            self.assertEqual(self.open.call_count, 3)

    async def test_partial_bytes_only_for_frames(self):
        self.responses.pop()
        for kind in ("preview", "background_preview"):
            self.assertEqual(await self.read(kind), test_api.MediaSessionLogTest.VIDEO[1])
        for kind in ("playback", "download"):
            with self.assertRaises(api.IncompleteRecordingError):
                await self.read(kind)
        self.assertFalse(self.client.direct.cache)
        self.assertEqual(self.client.session_health["direct"]["partial_previews"], 2)
        self.assertEqual(self.client.session_health["failed"], 4)
        self.assertEqual(self.client.session_health["served"], 0)
        self.responses.append(("application/json", b'{"type":"response","params":{"error_code":1}}'))
        with self.assertRaises(api.IncompleteRecordingError):
            await self.read("preview")

    async def test_background_failure_isolated_then_recovered(self):
        self.responses.clear()
        with self.assertRaises(api.IncompleteRecordingError):
            await self.read("background_preview")
        with self.assertRaises(api.BridgePaused) as pause:
            await self.read("background_preview")
        self.assertTrue(pause.exception.clip_only)
        self.assertEqual(self.open.call_count, 1)
        self.responses.extend([test_api.MediaSessionLogTest.VIDEO, test_api.MediaSessionLogTest.FINISHED])
        await self.read("background_preview", start=11)
        self.assertEqual(self.client.direct.stats()["blocked_clips"], 1)
        await self.read("preview")
        self.assertEqual(self.client.direct.stats()["blocked_clips"], 0)

    async def test_backoff_and_fresh_probe(self):
        self.responses.clear()
        for seconds in (30, 120, 600, 600):
            with self.assertRaises(api.IncompleteRecordingError):
                await self.read()
            with self.assertRaises(api.BridgePaused) as pause:
                await self.read("automatic_download")
            self.assertEqual(pause.exception.seconds, seconds)
        self.responses.extend([test_api.MediaSessionLogTest.VIDEO, test_api.MediaSessionLogTest.FINISHED])
        await self.read("healthcheck")
        stats = self.client.direct.stats()
        self.assertEqual((stats["cooldown_seconds"], stats["deferred"]), (0, 4))
        self.assertTrue(stats["last_error"] and stats["last_success"])
        self.assertEqual(self.client.session_health["sessions"], 5)

    async def test_bridge_bypasses_local_buffer_and_receives_original_operation(self):
        import tapo_h500.bridge_client as bridge
        await self.read()
        self.client.bridge_pair = object()
        calls = []
        async def request(pair, operation, **payload):
            calls.append(payload["kind"])
            yield b"bridge"
        with patch.object(bridge, "request", request):
            self.assertEqual(await self.read(), b"bridge")
            self.assertEqual(await self.read("automatic_download"), b"bridge")
        self.assertEqual(calls, ["playback", "download"])
        self.assertEqual(self.client.direct.hits, 0)
