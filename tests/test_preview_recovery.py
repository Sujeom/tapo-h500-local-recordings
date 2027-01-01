"""Offline recovery tests. No connections to the hub."""
import importlib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import test_preview_view as fixtures
import test_coordinator as harness

mod = harness.coordinator_mod
media = importlib.import_module("tapo_h500.media")


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.coord, self.client = harness._build()
        self.coord.cameras = [dict(fixtures.CAMERA, device_model="C246D")]
        self.coord.entry.options.update(thumbnail_auto=True, thumbnail_both=True)
        self.client.iter_recording = Mock()
        self.client._lock = Mock()
        self.client._lock.locked.return_value = True
        self.listing = {0: [{"startTime": t, "endTime": t+10, "alarm_type": 8}
                            for t in (100, 200, 300)]}
        self.enterContext(patch.object(mod, "clip_path", side_effect=lambda h,c,t,s: Path(str(t)+s)))
        self.have = set()
        self.enterContext(patch.object(media, "_has_content", side_effect=lambda p: p.name in self.have))
        self.enterContext(patch.object(mod, "async_existing_clip", AsyncMock(return_value=None)))

    async def test_startup_periodic_and_recovery(self):
        c = self.coord
        self.have.update(["100.jpg", "100.lens2.jpg", "200.jpg"])
        await c._maintain_previews(400, self.listing)
        self.assertEqual(set(c._preview_pending), {(0,200), (0,300)})
        self.client.iter_recording.assert_not_called()
        c._preview_pending.clear()
        await c._maintain_previews(2199, self.listing)
        self.assertFalse(c._preview_pending)
        await c._maintain_previews(2200, self.listing)
        self.assertEqual(len(c._preview_pending), 2)
        c._preview_pending.clear()
        self.client.recent_media = [(mod.time.monotonic(), "playback", "served", "closed")]
        with self.assertLogs(mod._LOGGER, "WARNING") as logs:
            c.note_media_status("wedged")
        self.assertIn("playback", str(logs.output))
        await c._maintain_previews(2201, self.listing)
        self.assertFalse(c._preview_pending)
        c.note_media_status("healthy")
        await c._maintain_previews(2202, self.listing)
        self.assertEqual(len(c._preview_pending), 2)

    async def test_limits_and_manual_opt_in(self):
        c = self.coord
        c.entry.options.update(thumbnail_auto=False, thumbnail_count=1)
        await c._maintain_previews(400, self.listing)
        self.assertFalse(c._preview_pending)
        await c._scan_previews(self.listing, 400, manual=True)
        self.assertEqual(c._manual_previews, {(0,300)})
        c.entry.options.update(thumbnail_hidden_types=["vehicle_detection"])
        c._queue_previews(0, self.listing[0], 401)
        self.assertFalse(c._preview_pending)
        c.entry.options.update(thumbnail_hidden_types=[], thumbnail_count=5)
        c.cameras[0]["device_model"] = "C520WS"
        self.have.update(["200.jpg","300.jpg"])
        self.assertEqual(await c._scan_previews(self.listing, 86505, manual=False), 0)

    async def test_pause_backoff_retries_and_exhaustion(self):
        c = self.coord
        key = (0,300)
        async def empty(*args, **kwargs):
            yield b""
        self.client.iter_recording = empty
        clock = self.enterContext(patch.object(mod.dt_util, "utcnow"))
        for n, now in enumerate([400, 460, 760]):
            clock.return_value.timestamp.return_value = now
            self.assertFalse(c.previews_paused)
            c._preview_pending.pop(key, None)
            await c._background_preview(0,c.cameras[0],300,310)
            self.assertEqual(key in c._preview_pending, n < 2)
            if n < 2:
                self.assertEqual(c._preview_retry[key][1], [460, 760][n])
            if n == 1:
                clock.return_value.timestamp.return_value = 759
                self.assertTrue(c.previews_paused)
        self.assertFalse(c._preview_busy)
        self.assertEqual(c._preview_retry[key][0], 0)
        self.assertGreater(c._preview_retry[key][1], mod.dt_util.utcnow().timestamp()+3600)

    async def test_priority_and_spacing(self):
        c = self.coord
        tasks = []
        c.entry.async_create_background_task = lambda h, job, name: tasks.append(job)
        c._preview_pending = {(0,100):110, (0,200):210}
        c._start_preview(400)
        self.assertFalse(tasks)
        self.client._lock.locked.return_value = False
        c._start_preview(400)
        self.assertNotIn((0,200),c._preview_pending)
        self.have.update(["200.jpg","200.lens2.jpg","100.jpg","100.lens2.jpg"])
        await tasks.pop()
        c._start_preview(414)
        self.assertFalse(tasks)
        c._start_preview(415)
        await tasks.pop()
        self.client.iter_recording.assert_not_called()
