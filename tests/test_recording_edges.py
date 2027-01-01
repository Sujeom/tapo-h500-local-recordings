"""Offline checks for recovery after a busy hub or a changed listing."""
import importlib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import test_preview_recovery as recovery

mod = recovery.mod
bridge = importlib.import_module("tapo_h500.bridge_client")


class RecordingRecovery(unittest.IsolatedAsyncioTestCase):
    setUp = recovery.Recovery.setUp
    def test_duplicate_aliases_keep_independent_failure_counts(self):
        c = self.coord
        c.cameras = [{"alias": "Front"}] * 2
        c._download_failures.update({0: 1, 1: 2, 2: 0})
        self.assertEqual(c.download_failures, {"Front": 1, "Front (1)": 2})
        c._failed_clips[0] = {100: 1}
        c._retry_failed_clips()
        self.assertEqual(c._failed_clips[0], {100: 1})

    async def test_poll_retention_rate_limit(self):
        c = self.coord
        c.entry.options["storage_limit_gb"] = 1
        c._poll = AsyncMock(return_value={"clips": {}})
        c.entry.async_create_background_task = Mock(side_effect=lambda h, coro, name: coro.close())
        for _ in range(2):
            await c._async_update_data()
        c.entry.async_create_background_task.assert_called_once()

    async def test_history_range_and_expired_cache(self):
        c = self.coord
        c.clips_for = Mock(return_value=self.listing[0])
        self.client.search_recordings = Mock(return_value=[])
        with self.assertRaises(ValueError):
            await c.async_recordings(1, "19700101", "19700101")
        with patch.object(mod.dt_util, "utcnow") as now:
            now.return_value.timestamp.return_value = 400
            self.assertEqual(await c.queue_missing_previews(), 3)
            _, clips = await c.async_recordings(0, "19700101", "19700101")
            self.assertEqual(clips, self.listing[0])
            self.client.search_recordings.assert_not_called()
            now.return_value.timestamp.return_value = 10 * mod.LOOKBACK_SECONDS
            c._listings[(0, "old", "old")] = (0, [])
            await c.async_recordings(0, "19700101", "19700101")
            self.assertNotIn((0, "old", "old"), c._listings)

    async def test_maintenance_error_leaves_poll_available(self):
        c = self.coord
        c._maintain_previews = AsyncMock(side_effect=OSError)
        with self.assertLogs(mod._LOGGER, "WARNING"):
            result = await c._poll()
        self.assertIn("clips", result)
        self.assertGreater(c._preview_scan_at, 0)

    async def test_camera_removed_while_scanning(self):
        c = self.coord
        def removed(*args):
            c.cameras.clear()
            return False
        c._preview_complete = removed
        self.assertEqual(await c._scan_previews(self.listing, 400, manual=False), 0)


    def test_pair_uses_pinned_certificate(self):
        pair = '{"cert":"test","token":"dummy","host":"bridge.invalid"}'
        with patch.object(Path, "read_text", return_value=pair), patch.object(bridge.ssl, "SSLContext") as tls:
            self.assertEqual(bridge.load_pair(), (tls.return_value, "dummy", "bridge.invalid", 8187))
            tls.return_value.load_verify_locations.assert_called_once_with(cadata="test")

    async def test_automatic_pause_does_not_consume_download_retries(self):
        c = self.coord
        error = mod.HomeAssistantError("deferred")
        error.__cause__ = bridge.BridgePaused(120, False)
        with patch.object(mod, "async_download_clip", AsyncMock(side_effect=error)), \
                patch.object(mod.dt_util, "utcnow") as now:
            now.return_value.timestamp.return_value = 400
            await c._download(0, c.cameras[0], self.listing[0][0])
        self.assertEqual(c._download_due[0, 100], 520)
        self.assertFalse(c._failed_clips)
        self.assertFalse(c.downloading(0, 100))

    async def test_scan_respects_downloads_and_retries(self):
        c = self.coord
        c._download_due[0, 100] = 500
        c._preview_retry[0, 200] = (1, 500)
        self.assertEqual(await c._scan_previews(self.listing, 400, manual=False), 1)
        self.assertEqual(await c._scan_previews(self.listing, 400, manual=True), 1)
        self.assertEqual(c._manual_previews, {(0, 200), (0, 300)})
        c._preview_retry[0, 200] = (1, 500)
        c._download_due[0, 300] = 500
        self.client._lock.locked.return_value = False
        c._start_preview(400)
        self.assertEqual(c._preview_pending, {(0, 200): 210})
        c._queue_previews(0, [{}], mod.LOOKBACK_SECONDS + 600)
        self.assertFalse(c._preview_retry)

    async def test_saved_preview_restores_both_without_hub(self):
        c = self.coord
        c.hass.bus = Mock()
        mod.async_existing_clip.return_value = Path("saved.ts")
        with patch.object(recovery.media, "restore_frame", AsyncMock(return_value=True)) as restore:
            await c._background_preview(0, c.cameras[0], 100, 110)
            self.assertEqual(restore.await_count, 2)
            c.hass.bus.async_fire.assert_called_once()
            self.client.iter_recording.assert_not_called()

    async def test_manual_request_survives_pause_and_failure(self):
        c = self.coord
        key = (0, 100)
        c._manual_previews.add(key)
        async def run():
            await c._background_preview(0, c.cameras[0], 100, 110)
            self.assertFalse(c._preview_busy)
            self.assertIn(key, c._manual_previews)

        with patch.object(type(c), "previews_paused", PropertyMock(return_value=True)):
            await run()
            self.client.iter_recording.assert_not_called()
        self.client.iter_recording.side_effect = bridge.BridgePaused(30, False)
        await run()
        self.assertEqual(c._preview_retry[key], (0, c._preview_next))
        self.client.iter_recording.side_effect = OSError()
        await run()
        self.assertEqual(c._preview_retry[key][0], 1)

    async def test_repair_only_unambiguous_existing_clips(self):
        c = self.coord
        camera = c.cameras[0]
        c._download = AsyncMock()
        async def scan():
            await c._repair_saved(0, camera, self.listing[0], 400)

        await scan()
        c.entry.options.update({mod.CONF_REPAIR_SHORT: True, mod.CONF_CHECK_LENGTH: True,
                                mod.CONF_AUTO_DOWNLOAD: "off", mod.CONF_DOWNLOAD_DELAY: 0})
        await scan()
        c.entry.options[mod.CONF_AUTO_DOWNLOAD] = mod.AUTO_DOWNLOAD_ALL
        c.cameras.append(camera)
        await scan()
        mod.async_existing_clip.assert_not_called()
        c.cameras.pop()
        c._download_due[0, 300] = 500
        mod.async_existing_clip.side_effect = [None, Path("saved.ts")]
        await scan()
        c._download.assert_awaited_once_with(0, camera, self.listing[0][0], repair=True)

    async def test_preserve_unreadable_or_ambiguous_clip(self):
        c = self.coord
        camera = c.cameras[0]
        c.entry.options.update({mod.CONF_CHECK_LENGTH: True, mod.CONF_CONVERT_MP4: True})
        async def repair():
            await c._download_clip(0, camera, self.listing[0][0], repair=True)

        with patch.object(mod, "async_download_clip", AsyncMock()) as download, \
                patch.object(mod, "async_check_length", AsyncMock()) as check:
            await repair()
            mod.async_existing_clip.return_value = Path("saved.ts")
            await repair()
            mod.async_existing_clip.return_value = Path("saved.mp4")
            c.cameras.append(camera)
            await repair()
            c.cameras.pop()
            check.assert_not_called()
            check.side_effect = mod.HomeAssistantError("unreadable")
            await repair()
            check.assert_awaited_once()
            download.assert_not_called()

    def test_new_listing_expires_old_entries_and_schedules_one_scan(self):
        c = self.coord
        c.entry.options.update({mod.CONF_REPAIR_SHORT: True, mod.CONF_CHECK_LENGTH: True,
                                mod.CONF_AUTO_DOWNLOAD: mod.AUTO_DOWNLOAD_ALL})
        del c._download_new
        c._completed_end.update({(0, 1): 5, (0, 100): 101, (1, 1): 5})
        c._failed_clips[0] = {1: 1}
        c._download_due.update({(0, 1): 5, (1, 1): 5})
        c.entry.async_create_background_task = Mock(side_effect=lambda h, coro, name: coro.close())
        for _ in range(2):
            c._download_new(0, c.cameras[0], self.listing[0], 50)
        self.assertEqual(c._completed_end, {(0, 100): 110, (1, 1): 5})
        self.assertFalse(c._failed_clips[0])
        self.assertEqual(c._download_due, {(1, 1): 5})
        c.entry.async_create_background_task.assert_called_once()


class MediaSafety(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import tempfile
        import ha_stubs
        self.media = ha_stubs.real_module("media")
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hass = recovery.fixtures._Hass(None)
        self.client = Mock()
        self.target = self.root / "120000.mp4"
        self.enterContext(patch.object(self.media, "clip_path", return_value=self.target))

    async def test_missing_frame_after_failed_decode(self):
        import os
        self.target.write_bytes(b"invalid")
        os.utime(self.target, (1, 1))
        m = self.media
        with patch.object(m, "_run_ffmpeg", AsyncMock(return_value=False)):
            self.assertFalse(await m.restore_frame(self.hass, self.target))
        self.assertEqual(list(self.root.iterdir()), [self.target])
        with patch.object(m, "describe", return_value={"lens": 2}) as describe:
            self.assertEqual(m.describe_second_lens(self.hass, self.target), {"lens": 2})
            describe.assert_called_once_with(self.hass, m.second_lens(self.target))

    async def test_duration_errors_and_process_cleanup(self):
        m = self.media
        proc = Mock(returncode=None, communicate=AsyncMock(side_effect=TimeoutError),
                    wait=AsyncMock())
        proc.kill.side_effect = ProcessLookupError
        with patch.object(m, "get_ffmpeg_manager"), patch.object(
                m.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)):
            for code in (None, 1, 0):
                proc.returncode = code
                if code is not None:
                    proc.communicate = AsyncMock(return_value=(b"", None))
                with self.assertRaises(m.HomeAssistantError):
                    await m.async_check_length(self.hass, self.target, 10, "test")
            proc.wait.assert_awaited_once()

    async def test_preview_cache_camera_change_and_interruption(self):
        m = self.media
        camera = {"device_id": "one"}
        coord = Mock(cameras=[{"device_id": "other"}])
        async def preview():
            return await m.async_preview_clip(self.hass, self.client, camera, 1, coordinator=coord, index=0)

        self.assertIsNone(await preview())
        self.target.write_bytes(b"cached")
        self.assertEqual(await preview(), self.target)
        self.client.iter_recording.assert_not_called()
        self.target.unlink()
        coord.cameras = [camera]
        coord.clips_for.return_value = [{"startTime": 1, "endTime": 11}]
        self.client.iter_recording.side_effect = OSError()
        self.assertIsNone(await preview())
        async def stream(*args, **kwargs):
            yield b"bad frame"
        self.client.iter_recording.side_effect = stream
        with patch.object(m, "_run_ffmpeg", AsyncMock(return_value=False)):
            self.assertIsNone(await preview())
        self.assertFalse(list(self.root.iterdir()))

    async def test_failed_checks_preserve_existing_video(self):
        m = self.media
        self.target.write_bytes(b"original")
        async def stream(*args, **kwargs):
            yield b"sample"
        self.client.iter_recording = stream
        async def download(convert):
            return await m.async_download_clip(self.hass, self.client, {}, 1, 11,
                convert=convert, check_length=True, verify_before_save=True)

        with patch.object(m, "async_check_length", AsyncMock(return_value=2)) as length, \
                patch.object(m, "async_verify", AsyncMock(return_value=False)), \
                patch.object(m, "_convert_lens", AsyncMock(side_effect=["copy", None, "copy", "copy"])), \
                patch.object(m, "async_thumbnail", AsyncMock()), patch.object(m, "describe", return_value={}):
            with self.assertRaises(m.HomeAssistantError):
                await download(False)
            with self.assertRaises(m.ShortRecordingError):
                await download(True)
            self.assertEqual(self.target.read_bytes(), b"original")
            self.assertEqual(list(self.root.iterdir()), [self.target])
            self.assertTrue((await download(True))["verified_before_save"])
            self.assertEqual(length.await_count, 5)

    def test_retention_ignores_links_invalid_names_and_saved_pairs(self):
        m = self.media
        day = self.root / "2024-01-02"
        day.mkdir()
        link = self.root / "alias"
        link.symlink_to(day)
        self.assertEqual(m._prune_frames(link, {}), [])
        paths = [day / name for name in ("bad.jpg", "010000.jpg", "020000.jpg", "030000.jpg")]
        for path in paths:
            path.touch()
        paths[1].with_suffix(".lens2.mp4").touch()
        paths[2].unlink()
        paths[2].symlink_to(paths[0])
        paths[0].with_suffix(".origin").symlink_to(paths[0])
        with self.assertRaises(OSError):
            m._record_origin(paths[0], True)
        with patch.object(m, "_strays", return_value=paths):
            m._prune_frames(self.root, {"thumbnail_days": 1})
        self.assertFalse(paths[3].exists())
        self.assertTrue(all(path.exists() for path in paths[:3]))
