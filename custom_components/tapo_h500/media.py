"""Filesystem and ffmpeg side of the H500 integration.

Clips live at ``<media>/tapo_h500/<camera>/<YYYY-MM-DD>/<HHMMSS>.<ext>`` with a
matching ``.jpg`` thumbnail. The layout is derived from the clip's start time,
so "is this already downloaded?" is a path check rather than a stored index.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Iterable, NamedTuple

if TYPE_CHECKING:
    from .coordinator import H500Coordinator
    from .api import H500Client

from .models import Camera

import asyncio
import json
import logging
from fractions import Fraction
import os
import time
import tempfile
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .clips import PTS_HZ, PTS_WRAP, TS_PACKET, VideoSpan, camera_slug, surplus
from .const import (
    DOMAIN, DEFAULT_LENGTH_TOLERANCE,
    CONVERT_ARGS, DOWNLOAD_PROGRESS_INTERVAL, MEDIA_DIR, PREVIEW_KEEP,
    PREVIEW_MAX_BYTES, PREVIEW_SECONDS,
    THUMBNAIL_ARGS,
)

_LOGGER = logging.getLogger(__name__)


class EmptyRecordingError(HomeAssistantError):
    """A media session that completed cleanly and carried no video.

    Seen on 2026-08-18: the hub answered every session -- handshake, auth,
    protocol, a clean finished -- with zero bytes, for every clip of every
    age, until a reboot. Its own error type because the coordinator counts
    exactly this shape: it is hub state, not a bad clip.
    """

URL_LIFETIME = timedelta(hours=12)

# Appended to the second pass through a repeated daylight-saving hour.
# A letter, so it can never be confused with a digit of the clock, and
# one that sorts after nothing so the newest file stays last.
AMBIGUOUS_HOUR = "b"


def media_root(hass: HomeAssistant) -> Path:
    try:
        return Path(hass.config.media_dirs["local"]).resolve()
    except KeyError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="no_local_media_directory") from err


def camera_dir(hass: HomeAssistant, camera: Camera) -> Path:
    return media_root(hass) / MEDIA_DIR / camera_slug(camera)


def clip_path(hass: HomeAssistant, camera: Camera, start_time: int, suffix: str) -> Path:
    moment = dt_util.as_local(dt_util.utc_from_timestamp(int(start_time)))
    name = moment.strftime("%H%M%S")
    # The hour that repeats when daylight saving ends maps two different
    # recordings onto one wall clock, and without this the second silently
    # overwrites the first -- once a year, discovered only by needing the
    # footage that is no longer there.
    #
    # `fold` is 1 only on that second pass, so every other recording keeps the
    # name it has always had and nothing already on disk is orphaned. Sorting
    # inside that one hour is no longer chronological, which the contact sheet
    # shows and nothing else reads; losing a recording is the worse trade.
    if moment.fold:
        name += AMBIGUOUS_HOUR
    path = (camera_dir(hass, camera) / moment.strftime("%Y-%m-%d")
            / f"{name}{suffix}")
    root = media_root(hass)
    # camera_slug and strftime cannot produce traversal, but the whole point of
    # a trust boundary is not taking that on faith.
    if not path.is_relative_to(root):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="outside_media_directory")
    return path


# A dual-lens camera's second lens, kept beside its clip: HHMMSS.lens2.mp4,
# with its own HHMMSS.lens2.jpg. The tag sits before the extension, so every
# with_suffix() that finds a clip's thumbnail finds the companion's too.
SECOND_LENS = ".lens2"


def second_lens(path: Path) -> Path:
    """Where the second lens of this clip file lives, whatever the file."""
    return path.with_name(path.stem + SECOND_LENS + path.suffix)


def is_second_lens(path: Path) -> bool:
    return path.stem.endswith(SECOND_LENS)


def relative(hass: HomeAssistant, path: Path) -> str:
    return path.relative_to(media_root(hass)).as_posix()


def media_content_id(hass: HomeAssistant, path: Path) -> str:
    return f"media-source://media_source/local/{relative(hass, path)}"


def sign(hass: HomeAssistant, path: str, lifetime: timedelta = URL_LIFETIME) -> str:
    """Sign a path so whatever opens it later needs no session of its own.

    Signed as whoever is asking. Home Assistant binds the signature to the
    websocket connection or request in context -- a card's service call, the
    media browser resolving a clip -- and only when there is none, as in the
    coordinator's poll minting an event's attributes, to the content user,
    the account it keeps for exactly that.

    That distinction was once overridden here to force the content user
    everywhere, on a theory about notification buttons that turned out to
    be wrong (the app was rewriting the URL, not rejecting the signer). It
    did no harm -- the content user is not local-only -- but it signed a
    card's clip URLs as an account other than the one asking, for no gain.
    The default is right; this is the plain call.
    """
    return async_sign_path(hass, path, lifetime)


def signed_url(hass: HomeAssistant, path: Path) -> str:
    """A URL the dashboard can put straight into <img> or <video>."""
    return sign(hass, f"/media/local/{relative(hass, path)}")


def existing_clip(hass: HomeAssistant, camera: Camera, start_time: int) -> Path | None:
    """Where this clip is on disk, or None. Blocking; two stat calls.

    Kept synchronous because scan_downloaded calls it from inside an executor
    job, where an await would be wrong. Anything on the event loop wants
    async_existing_clip below.
    """
    for suffix in (".mp4", ".ts"):
        path = clip_path(hass, camera, start_time, suffix)
        if path.exists():
            return path
    return None


async def async_existing_clip(hass: HomeAssistant, camera: Camera,
                              start_time: int) -> Path | None:
    """existing_clip, off the event loop.

    Two stat calls, and the automatic download makes them once per new clip
    per poll. Home Assistant does not trap Path.exists, so doing this on the
    loop never warns -- it only ever shows up as latency nobody can attribute,
    paid by every other integration in the installation.
    """
    return await hass.async_add_executor_job(
        existing_clip, hass, camera, start_time)


def describe(hass: HomeAssistant, path: Path) -> dict:
    """Playable URLs for one downloaded clip. No filesystem access.

    The thumbnail URL is emitted unconditionally; if ffmpeg failed to make one
    it 404s, which callers render as a missing image rather than an error.
    """
    return {
        "media_content_id": media_content_id(hass, path),
        "path": relative(hass, path),
        "url": signed_url(hass, path),
        "thumbnail": signed_url(hass, path.with_suffix(".jpg")),
    }


def has_second_lens(path: Path) -> bool:
    """Check companion files in the executor, never during URL signing."""
    companion = second_lens(path)
    if path.suffix == ".ts":
        companion = companion.with_suffix(".jpg")
    try:
        return companion.stat().st_size > 0
    except FileNotFoundError:
        return False


def describe_second_lens(hass: HomeAssistant, path: Path) -> dict:
    """TS tracks share a file. The video index counts video streams only."""
    if path.suffix == ".ts":
        return {"url": signed_url(hass, path), "video_index": 1,
                "thumbnail": signed_url(hass, second_lens(path.with_suffix(".jpg")))}
    return describe(hass, second_lens(path))


def scan_downloaded(hass: HomeAssistant, camera: Camera,
                    starts: Iterable[int]) -> dict[int, Path]:
    """Which of these clip start times are already on disk. Blocking."""
    found = {}
    for start_time in starts:
        path = existing_clip(hass, camera, start_time)
        if path is not None:
            found[start_time] = path
    return found


async def _run_ffmpeg(hass: HomeAssistant, args: list[str],
                      audio: bytes | None = None) -> bool:
    binary = get_ffmpeg_manager(hass).binary
    process = await asyncio.create_subprocess_exec(
        binary, "-hide_banner", "-loglevel", "error", *args,
        stdin=asyncio.subprocess.PIPE if audio else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, error = await process.communicate(audio)
    if process.returncode:
        _LOGGER.debug("ffmpeg %s failed: %s", args, error.decode(errors="replace"))
    return process.returncode == 0


def _make_temp(parent: Path, suffix: str) -> tuple[int, Path]:
    parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix=".tapo-h500-", suffix=suffix, dir=parent)
    return descriptor, Path(name)


async def restore_frame(hass: HomeAssistant, video: Path) -> bool:
    """Make only a missing JPEG, without replacing an existing file."""
    target = video.with_suffix(".jpg")

    def safe() -> bool:
        return (video.is_file() and video.resolve() == video and not target.exists()
                and not target.is_symlink() and video.stat().st_mtime < time.time() - 300)

    if not await hass.async_add_executor_job(safe):
        return False
    descriptor, temp = await hass.async_add_executor_job(_make_temp, target.parent, ".jpg")
    os.close(descriptor)
    try:
        for seek in ("1", "0"):
            if await _run_ffmpeg(hass, ["-y", "-threads", "1", "-ss", seek, "-i", str(video),
                    "-map", "0:v:0", *THUMBNAIL_ARGS, str(temp)]):
                if await hass.async_add_executor_job(_has_content, temp) and await hass.async_add_executor_job(safe):
                    await hass.async_add_executor_job(os.link, temp, target)
                    return True
        return False
    finally:
        await hass.async_add_executor_job(temp.unlink, True)


async def async_thumbnail(hass: HomeAssistant, video: Path, video_index: int = 0) -> Path | None:
    """One JPEG per clip, one second in so the frame is not a black lead-in."""
    thumbnail = video.with_suffix(".jpg")
    if video_index == 1:
        thumbnail = second_lens(thumbnail)
        await hass.async_add_executor_job(thumbnail.unlink, True)
    for seek in ("1", "0"):
        made = await _run_ffmpeg(hass, [
            "-y", "-ss", seek, "-i", str(video), "-map", f"0:v:{video_index}",
            *THUMBNAIL_ARGS, str(thumbnail),
        ])
        if made and await hass.async_add_executor_job(_has_content, thumbnail):
            return thumbnail
    return None


def _has_content(path: Path) -> bool:
    return path.exists() and path.stat().st_size > 0


class _G711(NamedTuple):
    data: bytes
    codec: str
    rate: int


def _private_audio_stream(payload: bytes) -> tuple[int, str, int] | None:
    """Read a short PMT, including video and audio in the same program."""
    table = payload[1 + payload[0]:]
    if len(table) < 16 or table[0] != 2 or table[1] & 0xf0 != 0xb0:
        return None
    end = 3 + ((table[1] & 15) << 8 | table[2]) - 4
    if end + 4 > len(table):
        return None
    pos = 12 + ((table[10] & 15) << 8 | table[11])
    while pos + 5 <= end:
        kind = table[pos]
        pid = (table[pos + 1] & 31) << 8 | table[pos + 2]
        if kind in (0x90, 0x91):
            return (pid, "alaw", 8000) if kind == 0x90 else (pid, "mulaw", 16000)
        pos += 5 + ((table[pos + 3] & 15) << 8 | table[pos + 4])
    return None


def _tapo_audio(source: Path) -> _G711 | None:
    """Read Tapo G.711 from raw TS before any MP4 conversion."""
    samples = bytearray()
    codec, rate = "", 0
    offset = 0
    packets = 0
    audio_pid = first_video = None
    remaining = 0
    with source.open("rb") as stream:
        while len(packet := stream.read(TS_PACKET)) == TS_PACKET:
            if packet[0] != 0x47 or packet[1] & 0x80 or not packet[3] & 16:
                continue
            pid = ((packet[1] & 31) << 8) | packet[2]
            start = packet[1] & 64
            if pid != audio_pid and not start:
                continue
            payload = packet[5 + packet[4] if packet[3] & 32 else 4:]
            if not payload:
                continue
            if start:
                if track := _private_audio_stream(payload):
                    audio_pid, codec, rate = track
                    continue
                if pid == audio_pid:
                    remaining = 0
                if (len(payload) < 14 or payload[:3] != b"\x00\x00\x01"
                        or not payload[7] & 128):
                    continue
                pts = ((payload[9] >> 1 & 7) << 30 | payload[10] << 22
                       | (payload[11] >> 1) << 15 | payload[12] << 7 | payload[13] >> 1)
                if first_video is None and payload[3] & 0xf0 == 0xe0:
                    first_video = pts
                if pid != audio_pid or first_video is None:
                    continue
                packets += 1
                remaining = int.from_bytes(payload[4:6], "big") - 3 - payload[8]
                if payload[3] != 0xc0 or remaining != 1024:
                    _LOGGER.debug("Unsupported G.711 packet: stream=%s size=%s", payload[3], remaining)
                    return None
                ticks = (pts - first_video + PTS_WRAP // 2) % PTS_WRAP - PTS_WRAP // 2
                position = round(ticks * rate / PTS_HZ)
                # The C520WS may snap timestamps to a nearby video frame.
                if not samples or abs(position - offset) > rate * 0.08:
                    offset = position
                if abs(offset - len(samples)) > 2 * rate:
                    return None
                if offset > len(samples):
                    silence = 0xd5 if codec == "alaw" else 0xff
                    samples.extend(bytes([silence]) * (offset - len(samples)))
                payload = payload[9 + payload[8]:]
            if pid == audio_pid and remaining:
                part = payload[:remaining]
                skip = max(0, -offset)
                if skip < len(part):
                    samples[offset + skip:offset + len(part)] = part[skip:]
                offset += len(part)
                remaining -= len(part)
    if audio_pid is not None:
        _LOGGER.debug("Raw TS: G.711 %s PID %s, %s audio PES, %s samples",
                      codec, audio_pid, packets, len(samples))
    else:
        _LOGGER.debug("Raw TS: no Tapo G.711 entry in program tables")
    return _G711(bytes(samples), codec, rate) if samples else None


async def _convert_lens(hass: HomeAssistant, source: Path, target: Path,
                        lens: int, audio: _G711 | None) -> str | None:
    """Return the successful conversion method after decoding the output."""
    inputs = ["-y", "-f", "mpegts", "-i", str(source)]
    video = ["-map", f"0:v:{lens}"]
    # Require audio when the hub advertises a known G.711 track. Otherwise
    # FFmpeg can silently drop it and report a successful conversion.
    sound = ["-map", "0:a:0" if audio else "0:a:0?"]
    copied = await _run_ffmpeg(hass, [
        *inputs, *video, *sound, *CONVERT_ARGS, str(target),
    ])
    if copied and await async_verify(hass, target):
        return "copy"

    # Rebuild the frame clock as well as the damaged H.264 frames.
    encode = ["-vf", "fps=15", "-c:v", "libx264", "-preset", "fast", "-crf", "20"]
    output = ["-movflags", "+faststart", "-f", "mp4", str(target)]
    if audio:
        made = await _run_ffmpeg(hass, [
            *inputs, "-f", audio.codec, "-ar", str(audio.rate), "-ac", "1", "-i", "pipe:0",
            *video, "-map", "1:a:0", *encode, "-c:a", "aac", *output,
        ], audio.data)
        if made and await async_verify(hass, target):
            return "recovered_audio"
    made = await _run_ffmpeg(hass, [*inputs, *video, "-an", *encode, *output])
    if made and await async_verify(hass, target):
        return "video_only"
    return None


async def async_stream_thumbnails(hass: HomeAssistant, camera: dict, start: int, sample: bytes, *, options: dict | None=None) -> bool:
    """Decode only the start of the active stream. Never persist TS data."""
    primary = await hass.async_add_executor_job(clip_path, hass, camera, start, ".jpg")
    changed = False
    targets = (primary, second_lens(primary)) if (options or {}).get("thumbnail_both", True) else (primary,)
    for index, target in enumerate(targets):
        if await hass.async_add_executor_job(_has_content, target):
            continue
        descriptor, temp = await hass.async_add_executor_job(
            _make_temp, target.parent, ".jpg.part")
        os.close(descriptor)
        try:
            ok = await _run_ffmpeg(hass, [
                "-y", "-threads", "1", "-f", "mpegts", "-i", "pipe:0",
                "-map", f"0:v:{index}", *THUMBNAIL_ARGS,
                "-c:v", "mjpeg", "-f", "image2", "-update", "1", str(temp),
            ], sample)
            if ok and await hass.async_add_executor_job(_has_content, temp):
                if not await hass.async_add_executor_job(_has_content, target):
                    await hass.async_add_executor_job(temp.replace, target)
                    changed = True
        finally:
            await hass.async_add_executor_job(temp.unlink, True)
    if changed:
        await async_prune_previews(hass, camera, options)
    return changed


async def _preview_end(coordinator: H500Coordinator, index: int, camera: dict, start: int) -> int | None:
    """Prefer the poll's index. Only historical events need a day lookup."""
    from datetime import timezone
    from .clips import end_of, start_of
    def indexed_end(clips: list[dict]) -> int | None:
        return max((end_of(item) or 0 for item in clips if start_of(item) == start),
                   default=0)

    if coordinator.cameras[index].get("device_id") != camera.get("device_id"):
        return None
    end = indexed_end(coordinator.clips_for(index))
    if not end:
        day = datetime.fromtimestamp(start, timezone.utc).strftime("%Y%m%d")
        indexed, clips = await coordinator.async_recordings(index, day, day)
        if indexed.get("device_id") != camera.get("device_id"):
            return None
        end = indexed_end(clips)
    return min(end, start + PREVIEW_SECONDS) if end > start else None


async def async_preview_clip(
    hass: HomeAssistant, client: H500Client, camera: Camera, start_time: int,
    *, coordinator: H500Coordinator | None=None, index: int | None=None
) -> Path | None:
    """A thumbnail for a clip that is still only on the hub.

    The download session takes a time window, so a preview does not need the
    whole recording — a couple of seconds is enough for one decodable frame,
    which costs a fraction of a full clip.

    Those seconds are then read to the end even once there is enough for a
    frame. Closing the socket is not the same thing as finishing a session:
    the hub regards one as over when it has sent its own ``finished``
    notification, and dropping out of the loop early denies it that. It also
    leaves the client's media lock held by an abandoned generator until the
    event loop finalises it. The window is already bounded to
    ``PREVIEW_SECONDS``, so draining it costs a couple of seconds of video the
    hub was sending anyway, and only the opening bytes reach the disk.

    Cached at exactly the path the downloaded clip's thumbnail would use, so
    downloading later finds it already there, and deleting the clip removes it.
    """
    thumbnail = clip_path(hass, camera, start_time, ".jpg")
    if await hass.async_add_executor_job(_has_content, thumbnail):
        return thumbnail
    end = start_time + PREVIEW_SECONDS
    if coordinator is not None:
        end = await _preview_end(coordinator, index, camera, start_time)
        if end is None:
            return None
    descriptor, temporary = await hass.async_add_executor_job(
        _make_temp, thumbnail.parent, ".ts.part")
    stream = os.fdopen(descriptor, "wb")
    received = 0
    try:
        async for chunk in client.iter_recording(
                camera, start_time, end,
                kind="preview"):
            # Keep reading past the cap; only stop writing. The tail is
            # discarded rather than stored, but it is still consumed so the
            # session reaches the hub's own end of it.
            if received < PREVIEW_MAX_BYTES:
                received += len(chunk)
                await hass.async_add_executor_job(stream.write, chunk)
        await hass.async_add_executor_job(stream.close)
        stream = None
        if not received:
            return None
        # No -ss seek: only the opening seconds were fetched, so the first
        # decodable frame is all there is.
        made = await _run_ffmpeg(hass, [
            "-y", "-f", "mpegts", "-i", str(temporary),
            *THUMBNAIL_ARGS, str(thumbnail),
        ])
        if made and await hass.async_add_executor_job(_has_content, thumbnail):
            return thumbnail
        return None
    except Exception as err:
        # A preview is decoration. A hub that will not serve one must not turn
        # into a broken recording list.
        _LOGGER.debug("Preview for clip %s failed: %s", start_time, err)
        return None
    finally:
        if stream is not None:
            await hass.async_add_executor_job(stream.close)
        await hass.async_add_executor_job(temporary.unlink, True)


class ShortRecordingError(HomeAssistantError):
    """Video data ends before the hub's indexed end."""


def _video_lengths(output: bytes) -> list[float]:
    """PTS spans per video track. Ignore audio, container duration and frame rate."""
    bases = {}
    first, last = {}, {}
    for line in output.splitlines():
        if line.startswith(b"#tb "):
            key, base = line[4:].split(b":", 1)
            bases[int(key)] = float(Fraction(base.decode().strip()))
        elif line and not line.startswith(b"#"):
            stream, _, pts, duration, *_ = line.split(b",", 4)
            key, stamp = int(stream), int(pts)
            first[key] = min(first.get(key, stamp), stamp)
            last[key] = max(last.get(key, stamp), stamp + max(0, int(duration)))
    if not first or first.keys() != bases.keys():
        raise ValueError("Missing video timestamps")
    return [(last[k] - first[k]) * bases[k] for k in sorted(bases)]


async def async_check_length(hass: HomeAssistant, path: Path,
                             expected: int, label: str,
                             tolerance: int = DEFAULT_LENGTH_TOLERANCE) -> int:
    """Read packet timing with HA's FFmpeg, without decoding or requiring ffprobe."""
    try:
        process = await asyncio.create_subprocess_exec(
            get_ffmpeg_manager(hass).binary, "-nostdin", "-v", "error",
            "-i", str(path), "-map", "0:v", "-c:v", "copy", "-f", "framecrc", "-",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=90)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        if process.returncode:
            raise ValueError("FFmpeg could not read video packets")
        lengths = await hass.async_add_executor_job(_video_lengths, output)
    except (OSError, ValueError, ZeroDivisionError, TimeoutError) as err:
        raise HomeAssistantError(f"Cannot measure {label}: {err}") from err
    _LOGGER.debug("%s: expected %ss, video lengths %s", label, expected, lengths)
    for index, length in enumerate(lengths, 1):
        if length <= 0 or length + tolerance < expected:
            raise ShortRecordingError(
                f"{label} track {index}: {length:.4f}s of {expected}s (tolerance {tolerance}s)")
    return len(lengths)


def _record_origin(target: Path, automatic: bool) -> None:
    marker = target.with_suffix(".origin")
    if marker.is_symlink():
        raise OSError("Invalid origin marker")
    if automatic:
        # A repair or a second format must never reclassify a manual/legacy copy.
        if marker.exists() or any(target.with_suffix(s).exists() for s in (".mp4", ".ts")):
            return
        with marker.open("xb") as stream:
            stream.write(b"auto")
    else:
        marker.write_bytes(b"manual")


async def async_download_clip(
    hass: HomeAssistant, client: H500Client, camera: Camera, start_time: int, end_time: int,
    convert: bool = True, detected: list[int] | None = None,
    faces: list[int] | None = None, channels: list[int] | None = None,
    progress: Callable[[str, int, float], None] | None = None,
    check_length: bool = False, verify_before_save: bool = False,
    tolerance: int = DEFAULT_LENGTH_TOLERANCE,
    automatic: bool = False,
) -> dict:
    """Stream one indexed clip to disk, then remux and thumbnail it.

    `progress`, when given, is told how it is going: the stage, bytes so
    far, and seconds of video off the stream's own clock -- at most once a
    second while downloading, since a dual-lens 4K clip is a few hundred
    chunks over minutes, then once more as conversion starts. The caller
    knows how it ends, so "done" and "failed" are its to report.

    `detected` is what triggered the recording, when the caller knows. It is
    written to a JSON sidecar beside the clip, because the hub's own index
    only reaches back a day and download time is the one moment the
    classification exists -- anything that wants "the clips with a person in
    them" a week later reads it from there.

    `channels` is the download service's lens probe for a dual-lens camera.
    The file is named by the channels it asked for -- HHMMSS_ch1.mp4,
    HHMMSS_ch1-2.mp4 -- so it sits beside the ordinary download instead of
    overwriting it, and existing_clip never mistakes it for the clip.
    """
    lens = ("_ch" + "-".join(str(channel) for channel in channels)
            if channels else "")
    target = clip_path(hass, camera, start_time,
                       lens + (".mp4" if convert else ".ts"))
    descriptor, temporary = await hass.async_add_executor_job(
        _make_temp, target.parent, ".ts.part")
    remuxed: Path | None = None
    lens2: Path | None = None
    primary_method = secondary_method = None
    stream = os.fdopen(descriptor, "wb")
    received = 0
    span = VideoSpan() if progress else None
    reported, told = -DOWNLOAD_PROGRESS_INTERVAL, 0
    try:
        # The keyword only when a lens was chosen: the probe is the exception,
        # and every other caller and double speaks the verified signature.
        async for chunk in client.iter_recording(
                camera, start_time, end_time,
                **({"channels": channels} if channels else {}),
                **({"kind": "automatic_download"} if automatic else {})):
            received += len(chunk)
            await hass.async_add_executor_job(stream.write, chunk)
            if span is not None:
                seconds = span.feed(chunk)
                if time.monotonic() - reported >= DOWNLOAD_PROGRESS_INTERVAL:
                    reported, told = time.monotonic(), received
                    progress("downloading", received, seconds)
        if received == 0:
            raise EmptyRecordingError("H500 returned no video data")
        # The end state is always told, throttle or not: the last chunks of
        # a clip land inside one second, and a bar that stopped short of
        # them would sit at 94% until "done" arrived.
        if span is not None and told != received:
            progress("downloading", received, span.seconds)
        await hass.async_add_executor_job(stream.close)
        stream = None
        duration = end_time - start_time
        tracks = 0
        if check_length:
            tracks = await async_check_length(hass, temporary, duration, "TS", tolerance)
        if verify_before_save and not convert and not await async_verify(hass, temporary):
            raise HomeAssistantError("TS failed decoding before publication")
        if not convert and _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("Checking raw TS audio for clip %s", start_time)
            await hass.async_add_executor_job(_tapo_audio, temporary)
        if span is not None and convert:
            progress("converting", received, span.seconds)
        if convert:
            descriptor, remuxed = await hass.async_add_executor_job(
                _make_temp, target.parent, ".mp4.part")
            os.close(descriptor)
            _LOGGER.debug("Checking raw TS audio before MP4 for clip %s", start_time)
            audio = await hass.async_add_executor_job(_tapo_audio, temporary)
            primary_method = await _convert_lens(hass, temporary, remuxed, 0, audio)
            if not primary_method:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="convert_failed")
            descriptor, lens2 = await hass.async_add_executor_job(
                _make_temp, target.parent, ".mp4.part")
            os.close(descriptor)
            secondary_method = await _convert_lens(hass, temporary, lens2, 1, audio)
            if check_length:
                if not secondary_method and (tracks > 1 or await hass.async_add_executor_job(
                        second_lens(target).exists)):
                    raise ShortRecordingError("Second MP4 lens missing")
                await async_check_length(hass, remuxed, duration, "MP4 lens 1", tolerance)
                if secondary_method:
                    await async_check_length(hass, lens2, duration, "MP4 lens 2", tolerance)
            await hass.async_add_executor_job(_record_origin, target, automatic)
            await hass.async_add_executor_job(os.replace, remuxed, target)
            remuxed = None
            if secondary_method:
                await hass.async_add_executor_job(
                    os.replace, lens2, second_lens(target))
                lens2 = None
        else:
            await hass.async_add_executor_job(_record_origin, target, automatic)
            await hass.async_add_executor_job(os.replace, temporary, target)
        if detected:
            payload = {"detection_types": list(detected)}
            if faces:
                # The only place "when did Alice last come" can be answered
                # from beyond the hub's one-day index.
                payload["face_ids"] = list(faces)
            await hass.async_add_executor_job(
                target.with_suffix(".json").write_text, json.dumps(payload))
    except Exception as err:
        if isinstance(err, HomeAssistantError):
            raise
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="download_incomplete") from err
    finally:
        if stream is not None:
            await hass.async_add_executor_job(stream.close)
        await hass.async_add_executor_job(temporary.unlink, True)
        for part in (remuxed, lens2):
            if part is not None:
                await hass.async_add_executor_job(part.unlink, True)
    await async_thumbnail(hass, target)
    result = {**describe(hass, target), "bytes": received}
    if verify_before_save:
        result["verified_before_save"] = True
    if primary_method == "video_only":
        result["video_only"] = True
    elif primary_method == "recovered_audio":
        result["recovered_audio"] = True
    if not convert:
        if await async_thumbnail(hass, target, 1):
            result["second_lens"] = describe_second_lens(hass, target)
    elif secondary_method:
        await async_thumbnail(hass, second_lens(target))
        result["second_lens"] = describe(hass, second_lens(target))
        if secondary_method != "copy":
            result["second_lens"][secondary_method] = True
    return result


def _delete(paths: list[Path]) -> list[Path]:
    removed = []
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        removed.append(path)
    for parent in {path.parent for path in removed}:
        try:
            parent.rmdir()
        except OSError:
            pass
    return removed


async def async_delete_clip(hass: HomeAssistant, camera: Camera, start_time: int) -> list[str]:
    """Remove the downloaded copy of a clip. The hub keeps its own."""
    candidates = [
        clip_path(hass, camera, start_time, suffix)
        for suffix in (".mp4", ".ts", ".jpg", ".json", ".origin",
                       SECOND_LENS + ".mp4", SECOND_LENS + ".jpg")
    ]
    removed = await hass.async_add_executor_job(_delete, candidates)
    return [relative(hass, path) for path in removed]


def _videos(directory: Path) -> list[Path]:
    # Names sort chronologically: <date>/<HHMMSS>.<ext>.
    return sorted(path for path in directory.glob("*/*")
                  if path.suffix in (".mp4", ".ts")
                  and not is_second_lens(path))


def _strays(directory: Path) -> list[Path]:
    """Thumbnails with no clip beside them, oldest first.

    No is-directory check, the same as `_videos`: glob over a camera that has
    recorded nothing yields nothing rather than raising.
    """
    return sorted(path for path in directory.glob("*/*.jpg")
                  if not path.with_suffix(".mp4").exists()
                  and not path.with_suffix(".ts").exists()
                  and not (is_second_lens(path)
                           and path.with_suffix("").with_suffix(".ts").exists()))


def _prune_frames(directory: Path, options: dict) -> list[Path]:
    """Count events rather than files and never separate a paired preview."""
    import re
    if directory.is_symlink() or directory.parent.is_symlink():
        return []
    events = {}
    for path in _strays(directory):
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            continue
        match = re.fullmatch(r"([0-9]{6}b?)(?:[.]lens2)?[.]jpg", path.name)
        if not match:
            continue
        base = path.parent / match[1]
        if any(base.with_suffix(ext).exists() for ext in (".mp4",".ts",".lens2.mp4",".lens2.ts")):
            continue
        if _start_from_path(base.with_suffix(".mp4")) is not None:
            events.setdefault(base, []).append(path)
    count = options.get("thumbnail_count", PREVIEW_KEEP)
    days = options.get("thumbnail_days", 0)
    cutoff = time.time() - days * 86400
    doomed = set(surplus(sorted(events), count))
    if days:
        doomed.update(base for base in events if _start_from_path(base.with_suffix(".mp4")) < cutoff)
    return _delete([path for base in sorted(doomed) for path in events[base]])


async def async_prune_previews(hass: HomeAssistant, camera: Camera, options: dict | None=None) -> list[str]:
    """Apply the shared thumbnail policy when new images arrive."""
    removed = await hass.async_add_executor_job(_prune_frames, camera_dir(hass, camera), options or {})
    return [relative(hass, path) for path in removed]


async def async_export(hass: HomeAssistant, camera: Camera, start_time: int,
                       destination: str) -> dict:
    """Copy a downloaded clip and its thumbnail somewhere retention cannot reach.

    Retention deletes and nothing archives, so the only copy of anything worth
    keeping lives where a busy week will evict it. This copies rather than
    moves: the media directory stays the working set, and an export that
    emptied it would break every card pointing at it.

    The destination has to be allowed by Home Assistant. Writing anywhere the
    process can reach would let a service call reach the whole filesystem.
    """
    source = await async_existing_clip(hass, camera, start_time)
    if source is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="export_not_downloaded")
    if not hass.config.is_allowed_path(destination):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="destination_not_allowed",
            translation_placeholders={"destination": str(destination)})

    def _copy() -> list[str]:
        # camera_slug is what the media directory already uses, so an
        # export mirrors the layout people are used to browsing.
        target = Path(destination) / camera_slug(camera) / source.parent.name
        target.mkdir(parents=True, exist_ok=True)
        written = []
        frame = source.with_suffix(".jpg")
        for origin in (source, frame, second_lens(source), second_lens(frame)):
            if origin.is_file():
                shutil.copy2(origin, target / origin.name)
                written.append(str(target / origin.name))
        return written

    copied = await hass.async_add_executor_job(_copy)
    return {"exported": copied, "count": len(copied)}


async def async_verify(hass: HomeAssistant, path: Path) -> bool:
    """Whether a downloaded clip decodes.

    Checked while the hub still holds the original. A truncated download looks
    exactly like a good one on disk -- right name, plausible size -- and the
    only moment it can be fetched again is before retention evicts the source.
    Discovering it later means discovering it is gone.

    ffmpeg is used rather than ffprobe: it is the binary Home Assistant already
    manages, and decoding to nothing proves more than reading a header does.
    """
    return await _run_ffmpeg(hass, [
        "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-",
    ])


def _prunable(directory: Path) -> list[Path]:
    videos = []
    for path in _videos(directory):
        marker = path.with_suffix(".origin")
        if not marker.is_symlink() and (not marker.exists() or marker.read_bytes() == b"auto"):
            videos.append(path)
    return videos


async def async_prune(hass: HomeAssistant, camera: Camera, keep: int,
                      protected: set[int] | None = None) -> list[str]:
    """Drop the oldest downloads once a camera holds more than `keep`.

    `protected` is a set of clip start times to leave alone however old they
    are -- doorbell presses, in practice. One retention number for everything
    meant a busy afternoon of motion could evict the press that was the whole
    reason for keeping anything, and it would go silently.
    """
    if keep <= 0:
        return []
    videos = await hass.async_add_executor_job(_prunable, camera_dir(hass, camera))
    if protected:
        videos = [video for video in videos
                  if _start_from_path(video) not in protected]
    doomed = surplus(videos, keep)
    if not doomed:
        return []
    paths = [path for video in doomed
             for path in (video, video.with_suffix(".jpg"),
                          video.with_suffix(".json"),
                          video.with_suffix(".origin"),
                          second_lens(video.with_suffix(".mp4")),
                          second_lens(video.with_suffix(".jpg")))]
    removed = await hass.async_add_executor_job(_delete, paths)
    return [relative(hass, path) for path in removed]


async def async_classify_downloads(hass: HomeAssistant, client: H500Client,
                                   camera: Camera,
                                   days: int) -> dict[str, int]:
    """Write missing sidecars for on-disk clips, from the hub's detection log.

    Clips downloaded before sidecars existed appear in no type folder. The
    hub's log still remembers what triggered them -- it answers for month-old
    windows -- so this walks the archive, asks once per camera-day that has
    an unclassified clip, and writes the files the download would have. A
    day already covered costs the hub nothing, so re-running is cheap.

    A clip the log does not know stays unclassified: absent means absent,
    never guessed. Matching allows the same one second of index drift the
    detection-to-clip attachment does.
    """
    from datetime import datetime, time, timedelta

    from .clips import detection_types, face_ids

    def _scan() -> dict:
        directory = camera_dir(hass, camera)
        if not directory.is_dir():
            return {"scanned": 0, "written": 0, "days_queried": 0}
        # Via the timestamp, which is the one thing every dt provider --
        # including the test harness's frozen clock -- can produce.
        now_local = dt_util.as_local(dt_util.utc_from_timestamp(
            int(dt_util.utcnow().timestamp())))
        cutoff = now_local.date() - timedelta(days=max(1, days))
        scanned = written = queried = 0
        for day_dir in sorted(item for item in directory.iterdir()
                              if item.is_dir()):
            try:
                day = datetime.strptime(day_dir.name, "%Y-%m-%d").date()
            except ValueError:
                continue
            if day < cutoff:
                continue
            videos = [item for item in day_dir.iterdir()
                      if item.suffix in (".mp4", ".ts")]
            scanned += len(videos)
            missing = [video for video in videos
                       if not video.with_suffix(".json").exists()
                       and _start_from_path(video) is not None]
            if not missing:
                continue
            # The folder name is a LOCAL date, so the window asked of the
            # hub is that local day's epochs -- a UTC-day window would
            # silently miss every evening clip.
            low = int(datetime.combine(
                day, time(), tzinfo=now_local.tzinfo).timestamp())
            detections = client.detections(camera, low, low + 86400 - 1)
            queried += 1
            if detections is None:
                continue
            by_start = {record.get("start_time"): record
                        for record in detections
                        if record.get("start_time") is not None}
            for video in missing:
                start = _start_from_path(video)
                record = (by_start.get(start) or by_start.get(start + 1)
                          or by_start.get(start - 1))
                if record is None:
                    continue
                codes = detection_types(record)
                if not codes:
                    continue
                payload = {"detection_types": codes}
                recognised = face_ids(record)
                if recognised:
                    payload["face_ids"] = recognised
                video.with_suffix(".json").write_text(json.dumps(payload))
                written += 1
        return {"scanned": scanned, "written": written,
                "days_queried": queried}

    return await hass.async_add_executor_job(_scan)


def archive_face_search(hass: HomeAssistant, camera: Camera,
                        wanted: set[str]) -> list[dict]:
    """Every downloaded clip whose sidecar names one of these faces.

    Newest first, whole archive: the hub's own index reaches back a day, and
    this is the other eleven months. Blocking; callers run it in an
    executor. Only clips whose sidecar carries face ids can match --
    absent means absent, exactly as the type folders treat it.
    """
    found = []
    directory = camera_dir(hass, camera)
    if not directory.is_dir():
        return found
    for sidecar in directory.glob("*/*.json"):
        try:
            record = json.loads(sidecar.read_text())
        except (OSError, ValueError):
            continue
        faces = {str(face) for face in record.get("face_ids") or []}
        if not (wanted & faces):
            continue
        for suffix in (".mp4", ".ts"):
            video = sidecar.with_suffix(suffix)
            if video.exists():
                start = _start_from_path(video)
                found.append({
                    "start_time": start,
                    "path": video,
                    "detection_types": record.get("detection_types") or [],
                })
                break
    found.sort(key=lambda entry: entry["start_time"] or 0, reverse=True)
    return found


def _start_from_path(path: Path) -> int | None:
    """The clip start time a download's own filename encodes.

    Paths are <camera>/<YYYY-MM-DD>/<HHMMSS>.mp4 in local time, which is what
    makes "already downloaded" a path check. Reading the time back out of the
    name avoids a second index that could disagree with the files on disk.
    """
    stem, fold = path.stem, 0
    if stem.endswith(AMBIGUOUS_HOUR) and stem[:-len(AMBIGUOUS_HOUR)].isdigit():
        # The daylight-saving second pass; see clip_path. Read back with the
        # same fold it was written with, or the roundtrip returns the FIRST
        # pass's instant and "already downloaded" answers for the wrong clip.
        stem, fold = stem[:-len(AMBIGUOUS_HOUR)], 1
    try:
        stamp = datetime.strptime(f"{path.parent.name} {stem}",
                                  "%Y-%m-%d %H%M%S").replace(fold=fold)
    except (ValueError, TypeError):
        return None
    # Through dt_util's zone, not the process's. clip_path writes these
    # names in Home Assistant's configured zone; reading them back through
    # the machine zone only works because HA sets TZ to match, and a
    # roundtrip that leans on a deployment coincidence is a roundtrip that
    # breaks in every other harness.
    zone = dt_util.as_local(dt_util.utc_from_timestamp(0)).tzinfo
    return int(stamp.replace(tzinfo=zone).timestamp())


def _newest_thumbnail(directory: Path) -> bytes | None:
    """The newest thumbnail on disk, or None.

    Names sort chronologically -- <date>/<HHMMSS>.jpg -- so the newest is the
    last file in the newest day that has one. Globbing the whole archive and
    sorting it read every path in it to answer with one: a year of a busy
    doorbell is twenty thousand paths, walked on every frontend look at the
    camera picture, which is several times a second while somebody is looking.

    Days are tried newest first rather than assuming the first has a file in
    it. A day can hold clips whose thumbnails all failed to render, and one
    that has been emptied by retention leaves nothing behind but itself.
    """
    # No is-a-directory filter: globbing inside something that is not one
    # yields nothing, so a stray file at the camera's root falls through by
    # itself, and a check that cannot change an answer is a line to read
    # rather than a guard.
    for day in sorted(directory.glob("*"), reverse=True):
        newest = max((frame for frame in day.glob("*.jpg")
                      if not is_second_lens(frame)), default=None)
        if newest is not None:
            return newest.read_bytes()
    return None


async def async_latest_image(hass: HomeAssistant, camera: Camera) -> bytes | None:
    return await hass.async_add_executor_job(
        _newest_thumbnail, camera_dir(hass, camera))
