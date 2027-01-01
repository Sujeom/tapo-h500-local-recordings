"""Authenticated, short-lived MP4 exports of indexed H500 recordings."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from collections.abc import Iterator

if TYPE_CHECKING:
    from .coordinator import H500Coordinator
    from homeassistant.core import HomeAssistant, Event

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import os
import stat
import uuid
from pathlib import Path
import re
import secrets
import shutil
import tempfile

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from . import media
from .clips import end_of, start_of
from .preview import KEY_HASS

_LOGGER = logging.getLogger(__name__)
TTL = 300
MAX_BYTES = 1024**3
MAX_SECONDS = 1800
TEMP_BUDGET = 2 * 1024**3
MIN_FREE = 256 * 1024**2
SWEEP_SECONDS = 300


class ExportError(Exception):
    """Safe message for the player."""


async def _ffmpeg(hass: HomeAssistant, *args, probe: bool=False) -> str:
    process = await asyncio.create_subprocess_exec(
        media.get_ffmpeg_manager(hass).binary, "-nostdin", "-hide_banner",
        "-loglevel", "info" if probe else "error", "-threads", "2", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, log = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if not probe and process.returncode:
        _LOGGER.debug("Export failed: %s", log[-800:])
        raise ExportError("Kunde inte skapa MP4 från videon.")
    return log.decode(errors="replace")


async def _encode(hass: HomeAssistant, source: Path, target: Path, lens: str, mixed: bool, duration: float) -> None:
    """Give every part matching video dimensions and a continuous audio track."""
    info = await _ffmpeg(hass, "-i", str(source), probe=True)
    inputs = ["-i", str(source)]
    second = None
    if lens != "1":
        if source.suffix == ".mp4":
            companion = media.second_lens(source)
            if await hass.async_add_executor_job(lambda: companion.is_file() and not companion.is_symlink()):
                inputs += ["-i", str(companion)]
                second = "1:v:0"
        elif len(re.findall(r"Stream #0:\d+[^\n]*: Video:", info)) > 1:
            second = "0:v:1"
        if not second and not mixed:
            raise ExportError("Lins 2 saknas i klippet. Välj lins 1.")
    audio = await hass.async_add_executor_job(media._tapo_audio, source) if source.suffix == ".ts" else None
    audio_id = f"{inputs.count('-i')}:a:0"
    if audio:
        raw = target.with_suffix(".pcm")
        await hass.async_add_executor_job(_reserve, target.parent, len(audio.data))
        await hass.async_add_executor_job(raw.write_bytes, audio.data)
        inputs += ["-f", audio.codec, "-ar", str(audio.rate), "-ac", "1", "-i", str(raw)]
    elif re.search(r"Stream #0:\d+[^\n]*: Audio:", info):
        audio_id = "0:a:0"
    else:
        inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"]

    def scale(w: int, h: int) -> str:
        return (f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,setpts=PTS-STARTPTS,fps=25")

    if lens == "both" and second:
        flt = (f"[0:v:0]{scale(1280,720)}[a];[{second}]{scale(1280,720)}[b];"
               "[a][b]vstack=inputs=2:shortest=1[out]")
    else:
        video = second if lens == "2" and second else "0:v:0"
        flt = f"[{video}]{scale(1280,1440) if lens == 'both' else scale(1920,1080)}[out]"
    limit = await hass.async_add_executor_job(_reserve, target.parent, (duration+2)*750000)
    await _ffmpeg(hass, *inputs, "-filter_complex_threads", "2", "-filter_complex", flt,
                  "-map", "[out]", "-map", audio_id, "-af", "asetpts=PTS-STARTPTS,apad",
                  "-shortest", "-t", str(duration + 1), "-c:v", "libx264", "-threads", "2",
                  "-preset", "veryfast", "-crf", "21", "-maxrate", "5M", "-bufsize", "10M",
                  "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "1",
                  "-fs", str(limit), "-movflags", "+faststart", str(target))
    if audio:
        await hass.async_add_executor_job(raw.unlink)
    await media.async_check_length(hass, target, duration, "Export", min(2, duration / 4))


def _validate(body: dict) -> list[dict]:
    parts = body.get("parts")
    if (not isinstance(parts, list) or not 1 <= len(parts) <= 120
            or body.get("lens") not in ("1", "2", "both")):
        raise web.HTTPBadRequest()
    for part in parts:
        if (not isinstance(part, dict) or not isinstance(part.get("entry"), str)
                or type(part.get("index")) is not int or part["index"] < 0
                or type(part.get("start")) is not int or not 0 < part["start"] < 2**32
                or not isinstance(part.get("alias"), str)):
            raise web.HTTPBadRequest()
    return parts


async def _resolve(hass: HomeAssistant, parts: list[dict]) -> list[tuple[H500Coordinator, dict, int, int]]:
    days = {}
    total = 0
    resolved = []
    for part in parts:
        index, start = part["index"], part["start"]
        entry = hass.config_entries.async_get_entry(part["entry"])
        if not entry or entry.domain != "tapo_h500" or not entry.runtime_data:
            raise ExportError("H500 är inte tillgänglig.")
        hub = entry.runtime_data
        day = datetime.fromtimestamp(start, timezone.utc).strftime("%Y%m%d")
        key = (part["entry"], index, day)
        if index >= len(hub.cameras):
            raise ExportError("Kameran saknas.")
        if key not in days:
            days[key] = await hub.async_recordings(index, day, day)
        camera, clips = days[key]
        if (camera.get("hub_storage_enabled") is False
                or (camera.get("alias") or camera.get("device_name") or "Camera") != part["alias"]
                or camera.get("device_model") != part.get("model")):
            raise ExportError("Kameran har ändrats. Uppdatera historiken.")
        end = max((end_of(c) or 0 for c in clips if start_of(c) == start), default=0)
        if end <= start or hub.downloading(index, start):
            raise ExportError("Klippet saknas eller hämtas redan.")
        total += end - start
        if total > MAX_SECONDS:
            raise ExportError("Välj högst 30 minuter video åt gången.")
        resolved.append((hub, camera, start, end))
    return resolved


@dataclass
class Job:
    owner: str
    folder: Path
    filename: str
    done: int = 0
    ready: bool = False
    error: str = ""
    task: asyncio.Task | None = None


def _root(config_dir: str) -> Path:
    # Each HA instance owns a private namespace, even on a shared /tmp.
    name = uuid.uuid5(uuid.NAMESPACE_URL, str(config_dir)).hex
    root = Path(tempfile.gettempdir()) / f"tapo-h500-exports-{name}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError("Unsafe H500 temporary directory")
    return root


def _folders(root: Path) -> Iterator[Path]:
    for path in root.iterdir():
        if (re.fullmatch(r"[a-f0-9]{32}", path.name)
                and not path.is_symlink() and path.is_dir()):
            yield path


def _remove(path: Path) -> dict:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError:
        _LOGGER.warning("H500 temporary cleanup failed, will retry", exc_info=True)


def _sweep(config_dir: str, keep: set[str]) -> None:
    for path in _folders(_root(config_dir)):
        if path.name not in keep:
            _remove(path)


def _inventory(config_dir: str) -> tuple[list[Path], dict]:
    """Only folders owned by this export instance. Do not expose download IDs."""
    folders = list(_folders(_root(config_dir)))
    files = []
    for folder in folders:
        for path in folder.rglob("*"):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                files.append((folder.name, str(path.relative_to(folder)), info.st_size, info.st_mtime_ns))
    snapshot = (sorted(p.name for p in folders), sorted(files))
    return folders, {"files": len(files), "bytes": sum(item[2] for item in files),
                     "folders": len(folders), "snapshot": uuid.uuid5(uuid.NAMESPACE_URL, repr(snapshot)).hex}


def _reserve(folder: Path, needed: int) -> int:
    # Include other completed exports, intermediate parts and the current TS.
    used = 0
    for job in _folders(folder.parent):
        for path in job.rglob("*"):
            try:
                used += path.lstat().st_size
            except FileNotFoundError:
                pass  # Another job expired while counting.
    available = min(TEMP_BUDGET - used, shutil.disk_usage(folder).free - MIN_FREE)
    if available < needed:
        raise ExportError("För lite tillfälligt lagringsutrymme i HA. Välj ett kortare klipp.")
    return available


async def _render(hass: HomeAssistant, job: Job, parts: list[dict], lens: str, local: bool) -> None:
    resolved = await _resolve(hass, parts)
    mixed = len({(p["entry"], p["index"]) for p in parts}) > 1
    chunks = []
    for i, (hub, camera, start, end) in enumerate(resolved):
        # Leave space for the encoded part and for HA itself.
        await hass.async_add_executor_job(_reserve, job.folder, (end-start+2)*750000)
        work = job.folder / "work"
        await hass.async_add_executor_job(work.mkdir)
        source = await media.async_existing_clip(hass, camera, start)
        if source:
            def safe() -> bool:
                return (source.resolve() == source and source.is_file()
                        and source.is_relative_to(media.media_root(hass)))
            if not await hass.async_add_executor_job(safe):
                raise ExportError("Ogiltig lokal videofil.")
        else:
            if local:
                raise ExportError("Klippet finns inte längre i Home Assistant.")
            source = work / "source.ts"
            size = checked = 0
            async for data in hub.client.iter_recording(camera, start, end, kind="playback"):
                size += len(data)
                if not checked or size - checked >= 8 * 1024**2:
                    await hass.async_add_executor_job(_reserve, job.folder, (end-start+2)*750000 + 8*1024**2 + len(data))
                    checked = size
                if size > MAX_BYTES:
                    raise ExportError("Videodelen är för stor.")
                await hass.async_add_executor_job(_append, source, data)
            await media.async_check_length(hass, source, end-start, "H500", min(2, (end-start)/4))
        target = job.folder / f"{i}.mp4"
        await _encode(hass, source, target, lens, mixed, end-start)
        await hass.async_add_executor_job(shutil.rmtree, work)
        chunks.append(target)
        job.done += 1
    output = job.folder / job.filename
    if len(chunks) == 1:
        await hass.async_add_executor_job(chunks[0].rename, output)
    else:
        needed = await hass.async_add_executor_job(lambda: sum(p.stat().st_size for p in chunks))
        limit = await hass.async_add_executor_job(_reserve, job.folder, needed + 1024**2)
        playlist = job.folder / "list.txt"
        await hass.async_add_executor_job(playlist.write_text, "".join(f"file {p.name}\n" for p in chunks))
        await _ffmpeg(hass, "-f", "concat", "-safe", "1", "-i", str(playlist),
                      "-c", "copy", "-fs", str(limit), "-movflags", "+faststart", str(output))
        await hass.async_add_executor_job(playlist.unlink)
        await media.async_check_length(hass, output, sum(e-s for _,_,s,e in resolved), "Timeline", 2)
        for path in chunks:
            await hass.async_add_executor_job(path.unlink)


def _append(path: Path, data: bytes) -> None:
    with path.open("ab") as stream:
        stream.write(data)


class ExportView(HomeAssistantView):
    url = "/api/tapo_h500/export"
    name = "api:tapo_h500:export"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.jobs = {}
        self.timer = None
        self.stopping = False
        self.busy = False

    async def sweep(self) -> None:
        if self.stopping:
            return
        try:
            # Serialize directory scans with job creation. Never touch live links.
            if not self.busy:
                self.busy = True
                try:
                    await self.hass.async_add_executor_job(
                        _sweep, self.hass.config.config_dir, set(self.jobs))
                finally:
                    self.busy = False
        except OSError:
            _LOGGER.warning("Could not check temporary exports", exc_info=True)
        finally:
            if not self.stopping:
                self.timer = asyncio.get_running_loop().call_later(
                    SWEEP_SECONDS, lambda: self.hass.async_create_task(self.sweep()))

    async def maintenance(self, request: web.Request, body: dict) -> web.StreamResponse:
        if not request["hass_user"].is_admin:
            raise web.HTTPForbidden()
        action = body["maintenance"]
        if action not in ("stats", "clean"):
            raise web.HTTPBadRequest()
        if self.busy or self.stopping:
            return web.json_response({"busy": True})
        self.busy = True
        try:
            hass = self.hass
            folders, stats = await hass.async_add_executor_job(_inventory, hass.config.config_dir)
            if action == "stats":
                return web.json_response(stats)
            if body.get("snapshot") != stats["snapshot"]:
                return web.json_response({**stats, "changed": True})
            # Never accept a path or a job ID from the caller. Invalidate links
            # only for the folders included in the confirmed snapshot.
            for folder in folders:
                self.jobs.pop(folder.name, None)
                await hass.async_add_executor_job(_remove, folder)
            _, remaining = await hass.async_add_executor_job(_inventory, hass.config.config_dir)
            return web.json_response({**remaining, "removed_bytes": stats["bytes"] - remaining["bytes"]})
        finally:
            self.busy = False

    async def post(self, request: web.Request) -> web.StreamResponse:
        hass = request.app[KEY_HASS]
        owner = request["hass_user"].id
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest() from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        if "maintenance" in body:
            return await self.maintenance(request, body)
        if "id" in body:
            token = body["id"]
            job = self.jobs.get(token) if isinstance(token, str) else None
            if not job or owner != job.owner:
                raise web.HTTPNotFound()
            if body.get("cancel") and job.task and not job.task.done():
                job.task.cancel()
            result = {"done": job.done, "error": job.error}
            if job.ready:
                path = f"/api/tapo_h500/export/{token}/{job.filename}"
                result["url"] = media.sign(hass, path, timedelta(seconds=TTL))
            return web.json_response(result)
        parts = _validate(body)
        if self.stopping or self.busy or sum(j.ready for j in self.jobs.values()) >= 4:
            raise web.HTTPConflict()
        self.busy = True
        try:
            token = secrets.token_hex(16)
            label = "Tidslinje" if len(parts) > 1 else parts[0]["alias"]
            label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label)[:60] or "Kamera"
            stamp = await hass.async_add_executor_job(
                lambda: media.dt_util.as_local(media.dt_util.utc_from_timestamp(parts[0]["start"])).strftime("%Y-%m-%d_%H-%M-%S"))
            root = await hass.async_add_executor_job(_root, hass.config.config_dir)
            folder = root / token
            await hass.async_add_executor_job(folder.mkdir, 0o700)
            job = Job(owner, folder, f"{label}_{stamp}.mp4")
            self.jobs[token] = job
            job.task = hass.async_create_task(self.run(hass, token, job, parts, body["lens"], body.get("local") is True))
            job.task.add_done_callback(lambda task: self._finished(token, job, task))
        except BaseException:
            self.busy = False
            raise
        return web.json_response({"id": token})

    def _finished(self, token: str, job: Job, task: asyncio.Task) -> None:
        self.busy = False
        if task.cancelled() and token in self.jobs:
            self.hass.async_create_task(self.expire(self.hass, token))

    async def run(self, hass: HomeAssistant, token: str, job: Job, parts: list[dict], lens: str, local: bool) -> None:
        try:
            async with asyncio.timeout(1800):
                await _render(hass, job, parts, lens, local)
            job.ready = True
        except asyncio.CancelledError:
            job.error = "Exporten avbröts."
            raise
        except ExportError as err:
            job.error = str(err)
        except Exception:
            _LOGGER.warning("H500 export failed", exc_info=True)
            job.error = "Kunde inte skapa hela videon. Försök med ett kortare klipp."
        finally:
            if not job.ready:
                await hass.async_add_executor_job(_remove, job.folder)
            asyncio.get_running_loop().call_later(TTL if job.ready else 30,
                lambda: hass.async_create_task(self.expire(hass, token)) if token in self.jobs else None)

    async def shutdown(self, event: Event) -> None:
        self.stopping = True
        if self.timer:
            self.timer.cancel()
        for token, job in list(self.jobs.items()):
            if job.task and not job.task.done():
                job.task.cancel()
                await asyncio.gather(job.task, return_exceptions=True)
            await self.expire(self.hass, token)

    async def expire(self, hass: HomeAssistant, token: str) -> None:
        job = self.jobs.pop(token, None)
        if job:
            await hass.async_add_executor_job(_remove, job.folder)


class ExportFileView(HomeAssistantView):
    url = "/api/tapo_h500/export/{token}/{filename}"
    name = "api:tapo_h500:export_file"
    requires_auth = True

    def __init__(self, exports: ExportView) -> None:
        self.exports = exports

    async def get(self, request: web.Request, token: str, filename: str) -> web.StreamResponse:
        job = self.exports.jobs.get(token)
        if not job or not job.ready or job.owner != request["hass_user"].id or filename != job.filename:
            raise web.HTTPNotFound()
        return web.FileResponse(job.folder / filename, headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Type": "video/mp4", "Cache-Control": "private, no-store",
        })


def register_exports(hass: HomeAssistant) -> None:
    exports = ExportView(hass)
    hass.async_create_task(exports.sweep())
    hass.bus.async_listen_once("homeassistant_stop", exports.shutdown)
    hass.http.register_view(exports)
    hass.http.register_view(ExportFileView(exports))
