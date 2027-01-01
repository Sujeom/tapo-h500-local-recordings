"""Playback uses one authenticated, non-persistent stream per clip."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch
import test_preview_view as fixtures

view = fixtures.preview


class Playback(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect(self):
        chunks = []

        class Client(fixtures._Client):
            def recent(self, *_):
                return [{"startTime": 100, "endTime": 110}]

            async def iter_recording(self, camera, start, end, kind):
                chunks.append((start, end, kind))
                for part in (b"one", b"two", b"three"):
                    chunks.append(part)
                    yield part

        hass = fixtures._Hass(Client())
        entry = hass.config_entries.async_get_entry(fixtures.ENTRY)
        entry.domain = "tapo_h500"
        entry.runtime_data.cameras = [fixtures.CAMERA]
        async def recordings(index, first, last):
            self.assertEqual((index, first, last), (0, "19700101", "19700101"))
            return fixtures.CAMERA, [{"startTime": 100, "endTime": 140}]

        entry.runtime_data.async_recordings = recordings
        hass.async_create_task = asyncio.create_task
        request = fixtures._Request(hass)
        request.method = "GET"
        request.transport = Mock()
        writes = []

        async def write(response, chunk):
            writes.append(chunk)
            if len(writes) == 2:
                raise ConnectionResetError

        async def prepare(response, request):
            pass

        with patch.object(view.web.StreamResponse, "prepare", prepare), patch.object(view.web.StreamResponse, "write", write):
            stream = view.H500StreamView()
            self.assertTrue(stream.requires_auth)
            request.method = "POST"
            with self.assertRaises(view.web.HTTPMethodNotAllowed):
                await stream.get(request, fixtures.ENTRY, "0", "100")
            request.method = "GET"
            with self.assertRaises(view.web.HTTPNotFound):
                await stream.get(request, "missing", "0", "100")
            for index, start in [("-1","100"),("0","0"),("x","100")]:
                with self.assertRaises(view.web.HTTPBadRequest):
                    await stream.get(request, fixtures.ENTRY, index, start)
            with self.assertRaises(view.web.HTTPNotFound):
                await stream.get(request, fixtures.ENTRY, "0", "101")
            response = await stream.get(request, fixtures.ENTRY, "0", "100")
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(chunks, [(100, 140, "playback"), b"one", b"two", b"three"])
            self.assertEqual(writes, [b"one", b"two"])
            request.transport.close.assert_called_once()
            hass.bus = Mock()
            with patch.object(view, "PREVIEW_MAX_BYTES", 3), patch.object(
                    view, "async_stream_thumbnails", AsyncMock(return_value=True)) as make:
                await stream.get(request, fixtures.ENTRY, "0", "100")
                self.assertEqual(make.await_args.args[3], b"one")
                hass.bus.async_fire.assert_called_once()
                make.side_effect = OSError()
                await stream.get(request, fixtures.ENTRY, "0", "100")
                self.assertEqual(make.await_count, 2)
            entry.runtime_data.client.iter_recording = Mock(side_effect=OSError())
            with self.assertLogs(view._LOGGER, "WARNING"):
                await stream.get(request, fixtures.ENTRY, "0", "100")
            self.assertEqual(request.transport.close.call_count, 2)
            entry.runtime_data.downloading = lambda *_: True
            with self.assertRaises(view.web.HTTPConflict):
                await stream.get(request, fixtures.ENTRY, "0", "100")

    async def test_thumbnail_filters_and_manual_queue(self):
        import test_coordinator
        coord, _ = test_coordinator._build()
        coord.cameras = [{"alias":"Front"}]
        coord.entry.options.update(thumbnail_types=[8], thumbnail_hidden_types=["vehicle_detection", "recording"], thumbnail_excluded=["front"])
        clip = {"startTime":200, "endTime":210, "alarm_type":6}
        self.assertFalse(coord._preview_allowed(dict(coord.cameras[0],hub_storage_enabled=False),clip))
        self.assertTrue(coord._preview_allowed(dict(coord.cameras[0],hub_storage_enabled=True),clip))
        self.assertTrue(coord._preview_allowed(coord.cameras[0],clip))
        self.assertFalse(coord._preview_allowed(coord.cameras[0],dict(clip,alarm_type=8)))
        self.assertFalse(coord._preview_allowed(coord.cameras[0],dict(clip,events_1=160)))
        self.assertFalse(coord._preview_allowed(coord.cameras[0],dict(clip,alarm_type=0)))
        self.assertTrue(coord._preview_allowed(coord.cameras[0],dict(clip,alarm_type=9)))
        coord.entry.options.update(thumbnail_hidden_types=[])
        self.assertTrue(coord._preview_allowed(coord.cameras[0],dict(clip,alarm_type=0)))
        self.assertFalse(coord._preview_allowed(coord.cameras[0],dict(clip,alarm_type=17)))
        coord.entry.options.update(thumbnail_auto=False)
        coord._queue_previews(0,[],190)
        coord._queue_previews(0,[clip],220)
        self.assertFalse(coord._preview_pending)
        coord._manual_previews.add((0,200))
        coord._preview_pending[(0,200)] = 210
        coord._queue_previews(0,[clip],220)
        self.assertIn((0,200),coord._preview_pending)
        coord.entry.options.update(thumbnail_hidden_types=["person_detection"])
        coord._queue_previews(0,[clip],220)
        self.assertFalse(coord._preview_pending)

    async def test_real_dual_preview(self):
        import os
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        import ha_stubs
        media = ha_stubs.real_module("media")

        file = os.environ.get("OBSIDIAN_TEST_DUAL_TS")
        if not file:
            import shutil
            import subprocess
            if not shutil.which("ffmpeg"):
                self.skipTest("Requires ffmpeg")
            file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "dual.ts"
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=320x180:d=2",
                "-f", "lavfi", "-i", "color=blue:s=320x180:d=2", "-map", "0:v",
                "-map", "1:v", "-c:v", "libx264", "-f", "mpegts", str(file),
            ], check=True)
        with open(file, "rb") as stream:
            sample = stream.read(view.PREVIEW_MAX_BYTES)
        hass = fixtures._Hass(fixtures._Client())
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            root = Path(folder)
            jpg = root / "day" / "120000.jpg"
            with patch.object(media, "clip_path", return_value=jpg), \
                 patch.object(media, "camera_dir", return_value=root), \
                 patch.object(media, "get_ffmpeg_manager", return_value=SimpleNamespace(binary="ffmpeg")):
                self.assertTrue(await media.async_stream_thumbnails(hass, fixtures.CAMERA, 100, sample))
                self.assertEqual(set(jpg.parent.iterdir()), {jpg, media.second_lens(jpg)})
                images = [p.read_bytes() for p in jpg.parent.iterdir()]
                self.assertTrue(all(b.startswith(b"\xff\xd8") and b.endswith(b"\xff\xd9") for b in images))
                local = jpg.parent / "130000.ts"
                local.write_bytes(sample)
                os.utime(local,(1000,1000))
                self.assertTrue(await media.restore_frame(hass,local))
                self.assertFalse(await media.restore_frame(hass,local))
                self.assertTrue(local.with_suffix(".jpg").read_bytes().startswith(b"\xff\xd8"))
                self.assertNotEqual(*images)
                with patch.object(media, "_run_ffmpeg") as ffmpeg:
                    self.assertFalse(await media.async_stream_thumbnails(hass, fixtures.CAMERA, 100, sample))
                    ffmpeg.assert_not_called()


    async def test_background_skips_initial_history_and_drains_one_short_session(self):
        import importlib
        from unittest.mock import AsyncMock
        import test_coordinator
        media = importlib.import_module("tapo_h500.media")
        coord, client = test_coordinator._build()
        coord.cameras = [fixtures.CAMERA]
        tasks = []
        calls = []

        async def recording(camera, start, end, kind):
            calls.append((start, end, kind))
            yield b"a" * view.PREVIEW_MAX_BYTES
            yield b"tail"
            calls.append("finished")

        client.iter_recording = recording
        coord.entry.async_create_background_task = lambda hass, coro, name: tasks.append(coro)
        old = {"startTime": 100, "endTime": 150}
        fresh = {"startTime": 200, "endTime": 240}
        coord._queue_previews(0, [old], 180)
        coord._start_preview(180)
        self.assertFalse(tasks)
        coord._queue_previews(0, [old, fresh], 241)
        coord._start_preview(241)
        self.assertFalse(tasks)
        coord._start_preview(250)
        self.assertEqual(len(tasks), 1)
        with patch.object(test_coordinator.coordinator_mod, "async_existing_clip", AsyncMock(return_value=None)), \
             patch.object(test_coordinator.coordinator_mod, "clip_path", return_value=None), \
             patch.object(media, "_has_content", return_value=False), \
             patch.object(media, "async_stream_thumbnails", AsyncMock(return_value=True)) as make:
            await tasks.pop()
            self.assertEqual(len(make.await_args.args[-1]), view.PREVIEW_MAX_BYTES)
        self.assertEqual(calls, [(200, 205, "background_preview"), "finished"])
        self.assertEqual(coord.hass.bus.fired[-1][0], "tapo_h500_thumbnails_ready")
        coord._queue_previews(0, [old, fresh], 270)
        coord._start_preview(270)
        self.assertFalse(tasks)
