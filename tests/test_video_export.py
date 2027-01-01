"""Exercise the MP4 export with real FFmpeg and stubbed HA/hub."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_preview_view as fixtures
import tapo_h500.video_export as export


def part(start):
    return dict(entry=fixtures.ENTRY, index=0, start=start, alias="Front")


class Request(dict):
    def __init__(self, hass, body, owner="viewer"):
        super().__init__(hass_user=SimpleNamespace(id=owner))
        self.app = {export.KEY_HASS:hass}
        self.body = body

    async def json(self):
        return self.body


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
class TestVideoExport(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.ts = self.root / "source.ts"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=red:s=320x180:d=2",
                        "-f","lavfi","-i","color=blue:s=320x180:d=2","-f","lavfi","-i","sine=duration=2",
                        "-map","0:v","-map","1:v","-map","2:a","-c:v","libx264","-c:a","aac",str(self.ts)],check=True)
        self.hass = fixtures._Hass(self)
        self.hass.async_create_task = asyncio.create_task
        self.hass.config = SimpleNamespace(config_dir=str(self.root))
        self.enterContext(patch.object(export.tempfile, "gettempdir", return_value=str(self.root)))
        self.entry = self.hass.config_entries.async_get_entry(fixtures.ENTRY)
        self.entry.domain = "tapo_h500"
        hub = self.entry.runtime_data
        hub.cameras = [fixtures.CAMERA]
        hub.async_recordings = self.recordings
        self.calls = []
        self.enterContext(patch.object(export.media, "get_ffmpeg_manager",return_value=SimpleNamespace(binary="ffmpeg")))
        self.enterContext(patch.object(export.media, "media_root",return_value=self.root))
        self.enterContext(patch.object(export.media, "async_existing_clip",self.existing))
        self.enterContext(patch.object(export.media, "sign",lambda h,p,t:p+"?authSig=ok"))

    async def existing(self,hass,camera,start):
        return self.ts if start==100 else None

    async def recordings(self,*args):
        return fixtures.CAMERA,[dict(startTime=t,endTime=t+2) for t in (100,102)]

    async def iter_recording(self,camera,start,end,kind):
        self.calls.append((start,end,kind))
        yield self.ts.read_bytes()

    async def test_export(self):
        api = export.ExportView(self.hass)
        result = await api.post(Request(self.hass,dict(parts=[part(100),part(102)],lens="both")))
        token = json.loads(result.text)["id"]
        job = api.jobs[token]
        self.addAsyncCleanup(api.expire,self.hass,token)
        await job.task
        self.assertTrue(job.ready,job.error)
        self.assertEqual(self.calls,[(102,104,"playback")])
        self.assertTrue(self.ts.exists())
        file = job.folder / job.filename
        self.assertEqual(list(job.folder.iterdir()), [file])
        info = json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",str(file)]))
        video,audio = info["streams"]
        self.assertAlmostEqual(float(video["duration"]),4,delta=.2)
        self.assertEqual((video["width"],video["height"],audio["codec_name"]),(1280,1440,"aac"))
        status = await api.post(Request(self.hass,{"id":token}))
        self.assertIn(job.filename,json.loads(status.text)["url"])
        view = export.ExportFileView(api)
        with self.assertRaises(export.web.HTTPNotFound):
            await view.get(Request(self.hass,{},'other'),token,job.filename)
        response = await view.get(Request(self.hass,{}),token,job.filename)
        self.assertIn('attachment',response.headers['Content-Disposition'])
        await api.expire(self.hass,token)
        self.assertFalse(job.folder.exists())

    async def test_invalid_export(self):
        with self.assertRaises(export.web.HTTPBadRequest):
            export._validate({'parts':[part(-1)],'lens':'both'})
        for bad in [part(17),dict(part(100),alias='Other')]:
            with self.assertRaises(export.ExportError):
                await export._resolve(self.hass,[bad])
        self.assertFalse(self.calls)

    async def test_lens2(self):
        output=self.root/"lens.mp4"
        await export._encode(self.hass,self.ts,output,"2",False,2)
        rgb=subprocess.check_output(["ffmpeg","-v","error","-i",str(output),"-vf","scale=1:1",
            "-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1"])
        self.assertGreater(rgb[2],200)

    async def test_cancel_and_shutdown(self):
        api = export.ExportView(self.hass)
        started = asyncio.Event()
        async def hold(*args):
            started.set()
            await asyncio.Event().wait()
        with patch.object(export, "_render", hold):
            result = await api.post(Request(self.hass,dict(parts=[part(100)],lens="1")))
            token = json.loads(result.text)["id"]
            job = api.jobs[token]
            await started.wait()
            with self.assertRaises(export.web.HTTPConflict):
                await api.post(Request(self.hass,dict(parts=[part(100)],lens="1")))
            await api.post(Request(self.hass,dict(id=token,cancel=True)))
            await asyncio.gather(job.task,return_exceptions=True)
            self.assertFalse(job.folder.exists())
            self.assertFalse(api.busy)
            await api.shutdown(None)
            self.assertFalse(api.jobs)

    async def test_local_does_not_read_hub_video(self):
        api = export.ExportView(self.hass)
        result = await api.post(Request(self.hass,dict(parts=[part(102)],lens="1",local=True)))
        job = api.jobs[json.loads(result.text)["id"]]
        await job.task
        self.assertIn("Home Assistant",job.error)
        self.assertFalse(job.folder.exists())
        self.assertFalse(self.calls)

    async def test_saved_mp4_pair_and_single_camera_in_timeline(self):
        main = self.root / "recording.mp4"
        companion = export.media.second_lens(main)
        for i,path in enumerate((main,companion)):
            subprocess.run(["ffmpeg","-v","error","-i",str(self.ts),"-map",f"0:v:{i}",
                            "-c:v","copy",str(path)],check=True)
        pair = self.root/"pair.mp4"
        await export._encode(self.hass,main,pair,"both",False,2)
        rgb = subprocess.check_output(["ffmpeg","-v","error","-i",str(pair),"-vf","scale=1:2",
                                      "-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1"])
        self.assertGreater(rgb[0],200)
        self.assertGreater(rgb[5],200)
        single = self.root/"single.mp4"
        main.rename(single)
        with self.assertRaises(export.ExportError):
            await export._encode(self.hass,single,self.root/"missing.mp4","2",False,2)
        await export._encode(self.hass,single,self.root/"mixed.mp4","both",True,2)


class ExportCleanup(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_requests_and_busy_reset(self):
        bad = Request(self.hass, None)
        with self.assertRaises(export.web.HTTPBadRequest):
            await self.api.post(bad)
        bad.json = AsyncMock(side_effect=ValueError)
        with self.assertRaises(export.web.HTTPBadRequest):
            await self.api.post(bad)
        req = Request(self.hass, {"maintenance": "invalid"})
        req["hass_user"].is_admin = True
        with self.assertRaises(export.web.HTTPBadRequest):
            await self.api.post(req)
        self.root.chmod(0o755)
        try:
            with self.assertRaises(OSError):
                await self.api.post(Request(self.hass, {"parts": [part(100)], "lens": "1"}))
            self.assertFalse(self.api.busy)
            with self.assertLogs(export._LOGGER, "WARNING"):
                await self.api.sweep()
            self.assertIsNotNone(self.api.timer)
        finally:
            self.root.chmod(0o700)

    async def test_export_bounds(self):
        with self.assertRaises(export.ExportError):
            await export._resolve(self.hass, [dict(part(100), entry="gone")])
        entry = self.hass.config_entries.async_get_entry(fixtures.ENTRY)
        entry.domain = "tapo_h500"
        hub = entry.runtime_data
        hub.cameras = []
        with self.assertRaises(export.ExportError):
            await export._resolve(self.hass, [part(100)])
        hub.cameras = [{"alias": "Front"}]
        hub.async_recordings = AsyncMock(return_value=(hub.cameras[0], [
            {"startTime": 100, "endTime": 101 + export.MAX_SECONDS}]))
        with self.assertRaises(export.ExportError):
            await export._resolve(self.hass, [part(100)])

    async def test_shutdown_cancels_running_job_and_cleanup_handles_errors(self):
        job = export.Job("viewer", self.folder("a"*32), "video.mp4")
        with patch.object(export, "_render", AsyncMock(side_effect=OSError)), \
                self.assertLogs(export._LOGGER, "WARNING"):
            await self.api.run(self.hass, "a"*32, job, [], "1", True)
        self.assertTrue(job.error)
        self.assertFalse(job.folder.exists())
        job.task = asyncio.create_task(asyncio.sleep(60))
        self.api.jobs["a"*32] = job
        await self.api.shutdown(None)
        self.assertTrue(job.task.cancelled())

    async def test_ffmpeg_nonzero_and_cancelled(self):
        proc = Mock(returncode=1, communicate=AsyncMock(return_value=(None, b"failed")),
                    wait=AsyncMock())
        with patch.object(export.media, "get_ffmpeg_manager"), patch.object(
                asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)):
            with self.assertRaises(export.ExportError):
                await export._ffmpeg(self.hass)
            proc.returncode = None
            proc.communicate.side_effect = asyncio.CancelledError
            with self.assertRaises(asyncio.CancelledError):
                await export._ffmpeg(self.hass)
            proc.kill.assert_called_once()
            proc.wait.assert_awaited_once()

    async def test_audio_temp_file_and_expiring_files(self):
        folder = self.folder("a"*32)
        target = folder / "out.mp4"
        audio = SimpleNamespace(data=b"sample", codec="alaw", rate=8000)
        with patch.object(export.media, "_tapo_audio", return_value=audio), \
                patch.object(export, "_ffmpeg", AsyncMock(return_value="")) as encode, \
                patch.object(export.media, "async_check_length", AsyncMock()):
            await export._encode(self.hass, folder / "source.ts", target, "1", False, 10)
            self.assertIn("alaw", encode.await_args.args)
            self.assertFalse(target.with_suffix(".pcm").exists())
        vanished = folder / "deleted"
        with patch.object(Path, "rglob", return_value=[vanished]):
            self.assertEqual(export._inventory(self.hass.config.config_dir)[1]["files"], 0)
            self.assertGreater(export._reserve(folder, 1), 0)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(export.tempfile, "gettempdir", return_value=tmp.name))
        self.hass = fixtures._Hass(self)
        self.hass.config = SimpleNamespace(config_dir="test-instance")
        self.hass.async_create_task = asyncio.create_task
        self.api = export.ExportView(self.hass)
        self.addAsyncCleanup(self.api.shutdown, None)
        self.root = export._root(self.hass.config.config_dir)

    def folder(self, name):
        path = self.root / name
        path.mkdir()
        (path / "video.mp4").write_bytes(b"saved")
        return path

    async def test_invalid_export_requests(self):
        for body in ({"parts": [], "lens":"1"}, {"parts":[{}],"lens":"both"}):
            with self.assertRaises(export.web.HTTPBadRequest):
                export._validate(body)
        with self.assertRaises(export.web.HTTPNotFound):
            await self.api.post(Request(self.hass, {"id":"unknown"}))
        self.api.stopping = True
        await self.api.sweep()
        self.assertIsNone(self.api.timer)

    async def test_startup_only_removes_abandoned_export_directories(self):
        abandoned = self.folder("a"*32)
        live = self.folder("b"*32)
        other = self.folder("other")
        link = self.root / ("c"*32)
        link.symlink_to(other, target_is_directory=True)
        self.api.jobs[live.name] = export.Job("viewer", live, "video.mp4", ready=True)
        await self.api.sweep()
        self.assertFalse(abandoned.exists())
        self.assertTrue(link.is_symlink())
        for path in (live,other):
            self.assertEqual((path/"video.mp4").read_bytes(),b"saved")
        self.assertIsNotNone(self.api.timer)

    async def test_cleanup_retries_after_filesystem_error(self):
        folder = self.folder("a"*32)
        self.api.jobs[folder.name] = export.Job("viewer",folder,"video.mp4",ready=True)
        with patch.object(shutil,"rmtree",side_effect=PermissionError), self.assertLogs(export._LOGGER):
            await self.api.expire(self.hass,folder.name)
        self.assertTrue(folder.exists())
        await self.api.sweep()
        self.assertFalse(folder.exists())

    async def test_combined_quota_and_disk_reserve(self):
        previous = self.folder("a"*32)
        active = self.folder("b"*32)
        (previous/"video.mp4").write_bytes(bytes(1024))
        with patch.object(export,"TEMP_BUDGET",1500):
            with self.assertRaises(export.ExportError):
                export._reserve(active,600)
            self.assertGreater(export._reserve(active,100),100)
        with patch.object(shutil,"disk_usage",return_value=SimpleNamespace(free=export.MIN_FREE+5)):
            with self.assertRaises(export.ExportError):
                export._reserve(active,6)

    async def test_immediate_cancel_releases_slot_and_removes_directory(self):
        response = await self.api.post(Request(self.hass,dict(parts=[part(100)],lens="1")))
        token = json.loads(response.text)["id"]
        job = self.api.jobs[token]
        await self.api.post(Request(self.hass,dict(id=token,cancel=True)))
        await asyncio.gather(job.task,return_exceptions=True)
        await asyncio.sleep(0)
        self.assertFalse(self.api.busy)
        self.assertFalse(job.folder.exists())

    async def test_ready_file_expires_without_new_request(self):
        original = self.root.parent / "original.mp4"
        original.write_bytes(b"keep")

        async def render(hass, job, *args):
            (job.folder / job.filename).write_bytes(original.read_bytes())

        with patch.object(export, "_render", render), patch.object(export, "TTL", .05):
            response = await self.api.post(Request(self.hass,dict(parts=[part(100)],lens="1")))
            token = json.loads(response.text)["id"]
            job = self.api.jobs[token]
            await job.task
            self.assertTrue((job.folder / job.filename).exists())
            async with asyncio.timeout(2):
                while job.folder.exists():
                    await asyncio.sleep(.01)
            self.assertNotIn(token,self.api.jobs)
            self.assertEqual(original.read_bytes(),b"keep")

    async def maintenance(self,action="stats",admin=True,**extra):
        request = Request(self.hass,{"maintenance":action,**extra})
        request["hass_user"].is_admin = admin
        return json.loads((await self.api.post(request)).text)

    async def test_admin_cleanup_revokes_exports_and_leaves_other_files(self):
        target = self.folder("e"*32)
        other = self.folder("unrelated")
        self.api.jobs[target.name] = export.Job("viewer",target,"video.mp4",ready=True)
        with self.assertRaises(export.web.HTTPForbidden):
            await self.maintenance(admin=False)
        stats = await self.maintenance()
        self.assertEqual((stats["files"],stats["bytes"]),(1,5))
        with self.assertRaises(export.web.HTTPForbidden):
            await self.maintenance("clean",False,snapshot=stats["snapshot"])
        self.assertTrue(target.exists())
        result = await self.maintenance("clean",snapshot=stats["snapshot"])
        self.assertEqual((result["files"],result["removed_bytes"]),(0,5))
        self.assertNotIn(target.name,self.api.jobs)
        self.assertFalse(target.exists())
        self.assertTrue((other/"video.mp4").exists())

    async def test_manual_cleanup_blocks_changed_or_busy_export(self):
        target = self.folder("f"*32)
        stats = await self.maintenance()
        self.api.busy = True
        self.assertTrue((await self.maintenance("clean",snapshot=stats["snapshot"]))["busy"])
        self.api.busy = False
        (target/"new.ts").write_bytes(b"new")
        updated = await self.maintenance("clean",snapshot=stats["snapshot"])
        self.assertTrue(updated["changed"])
        self.assertEqual(updated["files"],2)
        self.assertTrue((target/"video.mp4").exists())
