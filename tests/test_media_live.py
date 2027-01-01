"""The download pipeline and the archive, run against a real disk.

media.py held the largest uncovered block left: the download tail -- convert,
sidecar, cleanup -- plus export, verify, the sidecar backfill and the archive
face search. Everything here writes real files under a temporary media root
and, where ffmpeg is involved, runs the real ffmpeg: a fake one proves
nothing about whether a truncated clip is caught.
"""
import asyncio
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import test_coordinator as harness  # noqa: E402  (installs the HA stubs)
import ha_stubs  # noqa: E402

from homeassistant.exceptions import HomeAssistantError  # noqa: E402

media = ha_stubs.real_module("media")
dt_util = sys.modules["homeassistant.util.dt"]
NOW = int(dt_util.utcnow().timestamp())
CAMERA = {"device_id": "cam0", "alias": "Front"}
FFMPEG = shutil.which("ffmpeg")


def _valid_ts(path: Path) -> None:
    """A third of a second of real video, so decode checks mean something."""
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.3",
                    "-f", "mpegts", str(path)], check=True)


def _dual_lens_ts(path: Path) -> None:
    """Two video streams in one download, the way a dual-lens camera sends
    them. Different sizes, so which lens landed where can be told apart."""
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.5",
                    "-f", "lavfi", "-i", "color=c=white:s=32x32:d=0.5",
                    "-map", "0:v", "-map", "1:v", "-f", "mpegts", str(path)],
                   check=True)


def _video_sizes(path: Path) -> list[str]:
    """Each video stream's size, as ffmpeg describes the file."""
    import re
    described = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)],
                               capture_output=True, text=True).stderr
    return re.findall(r"Video: .*?, (\d+x\d+)", described)


class _Hass(harness._Hass):
    def __init__(self, root: Path, allowed=()):
        super().__init__()
        self.config = type("C", (), {
            "media_dirs": {"local": str(root)},
            "is_allowed_path": staticmethod(
                lambda p, _ok=tuple(str(a) for a in allowed):
                any(str(p).startswith(prefix) for prefix in _ok)),
        })()


class _Client:
    """Streams whatever bytes the test loaded into it."""

    def __init__(self, chunks=(b"\x47" * 188,)):
        self.chunks = list(chunks)

    async def iter_recording(self, camera, start, end, kind="download"):
        for chunk in self.chunks:
            yield chunk


class _World(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).parent / "_media_live_tmp"
        shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.keep = self.root.parent / "_media_live_keep"
        shutil.rmtree(self.keep, ignore_errors=True)
        self.keep.mkdir()
        self.addCleanup(shutil.rmtree, self.keep, ignore_errors=True)
        self.hass = _Hass(self.root, allowed=[self.keep])

    def _download(self, client, convert=False, **kwargs):
        return asyncio.run(media.async_download_clip(
            self.hass, client, CAMERA, NOW, NOW + 15, convert, **kwargs))

    def _day_dir(self):
        return media.camera_dir(self.hass, CAMERA) / media.clip_path(
            self.hass, CAMERA, NOW, ".ts").parent.name


class PrivateAudio(_World):
    def test_single_lens_g711_in_video_program(self):
        def packet(pid, data, start=True):
            flags = 0x40 if start else 0
            return (bytes([0x47, flags, pid, 0x10]) + data).ljust(188, bytes([255]))

        # One short PMT with H.264 and private G.711, as sent by C520WS.
        table = bytes.fromhex("0002b0170001f10000e044f0001be044b00090e045b00000000000")
        video = packet(68, bytes.fromhex("000001e000008080052100010001"))
        path = self.root / "sample.ts"
        path.write_bytes(packet(18, table) + video)
        self.assertIsNone(media._tapo_audio(path))
        data = bytes(range(256)) * 4
        pes = bytes.fromhex("000001c004088080052100010001") + data
        packets = b"".join(packet(69, pes[i:i+184], i == 0) for i in range(0, len(pes), 184))
        for kind, codec, rate in ((0x90, "alaw", 8000), (0x91, "mulaw", 16000)):
            pmt = table[:18] + bytes([kind]) + table[19:]
            path.write_bytes(packet(18, pmt) + video + packets)
            self.assertEqual(media._tapo_audio(path), media._G711(data, codec, rate))
        self.assertIsNone(media._private_audio_stream(table[:-1]))
        prefix = (bytes(188) + packet(18, table) + packet(67, b"", False)
                  + bytes([0x47, 0x40, 68, 0x30, 183]) + bytes(183) + video)
        for ticks in (9000, 270000):
            stamp = bytes([0x21, ticks >> 22, (ticks >> 14 & 254) | 1,
                           ticks >> 7 & 255, (ticks << 1 & 254) | 1])
            path.write_bytes(prefix + packets.replace(pes[9:14], stamp, 1))
            audio = media._tapo_audio(path)
            if ticks == 9000:
                self.assertEqual(audio.data, bytes([0xd5]) * 800 + data)
            else:
                self.assertIsNone(audio)
        path.write_bytes(prefix + packets.replace(pes[:6], pes[:5] + bytes([7]), 1))
        self.assertIsNone(media._tapo_audio(path))



@unittest.skipIf(FFMPEG is None, "ffmpeg is not installed")
class Downloading(_World):
    def test_length_tolerance_applies_to_each_video_track(self):
        path = self.root / "sample.ts"
        _valid_ts(path)
        with patch.object(media, "_video_lengths", return_value=[14, 11.93]):
            self.assertEqual(asyncio.run(media.async_check_length(self.hass, path, 14, "TS")), 2)
            with self.assertRaises(media.ShortRecordingError):
                asyncio.run(media.async_check_length(self.hass, path, 14, "TS", 2))
        with patch.object(media, "_video_lengths", return_value=[11]):
            self.assertEqual(asyncio.run(media.async_check_length(self.hass, path, 14, "MP4")), 1)
        with patch.object(media, "_video_lengths", return_value=[10.9999]):
            with self.assertRaises(media.ShortRecordingError):
                asyncio.run(media.async_check_length(self.hass, path, 14, "MP4"))

    def test_an_unconverted_download_lands_as_ts_with_its_sidecar(self):
        result = self._download(_Client(), detected=[2, 6], faces=[7])
        target = media.clip_path(self.hass, CAMERA, NOW, ".ts")
        self.assertTrue(target.is_file())
        self.assertEqual(result["bytes"], 188)
        sidecar = json.loads(target.with_suffix(".json").read_text())
        self.assertEqual(sidecar, {"detection_types": [2, 6],
                                   "face_ids": [7]})

    def test_chosen_lenses_land_in_their_own_file_beside_the_clip(self):
        """A probe for a dual-lens camera: the file says which channels it
        asked for, so it never overwrites the lens already on disk, and
        `existing_clip` never mistakes it for the ordinary download."""
        class _Lens(_Client):
            asked = []

            async def iter_recording(self, camera, start, end,
                                     kind="download", channels=None):
                self.asked.append(channels)
                async for chunk in super().iter_recording(camera, start,
                                                          end, kind):
                    yield chunk

        self._download(_Lens(), channels=[1])
        self._download(_Lens(), channels=[1, 2])
        self.assertEqual(_Lens.asked, [[1], [1, 2]])
        day = self._day_dir()
        self.assertTrue(
            (day / media.clip_path(self.hass, CAMERA, NOW, "_ch1.ts").name)
            .is_file())
        self.assertTrue(
            (day / media.clip_path(self.hass, CAMERA, NOW, "_ch1-2.ts").name)
            .is_file())
        self.assertIsNone(media.existing_clip(self.hass, CAMERA, NOW),
                          "a lens probe is not the clip")

    def test_an_unclassified_download_writes_no_sidecar(self):
        """Absent means absent, never guessed."""
        self._download(_Client())
        target = media.clip_path(self.hass, CAMERA, NOW, ".ts")
        self.assertFalse(target.with_suffix(".json").exists())

    def test_an_empty_stream_is_its_own_error_and_leaves_nothing(self):
        with self.assertRaises(media.EmptyRecordingError):
            self._download(_Client(chunks=[]))
        leftovers = list(self.root.rglob("*"))
        self.assertEqual([p for p in leftovers if p.is_file()], [],
                         "the temp file is gone even on failure")

    def test_garbage_that_cannot_convert_is_an_error_not_a_broken_mp4(self):
        with self.assertRaises(HomeAssistantError) as caught:
            self._download(_Client(chunks=[b"not video at all"]),
                           convert=True)
        self.assertIn("convert", str(caught.exception))
        self.assertEqual([p for p in self.root.rglob("*.part")], [])

    def test_real_video_converts_and_gets_a_thumbnail(self):
        source = self.root / "src.ts"
        _valid_ts(source)
        result = self._download(_Client(chunks=[source.read_bytes()]),
                                convert=True)
        target = media.clip_path(self.hass, CAMERA, NOW, ".mp4")
        self.assertTrue(target.is_file())
        self.assertTrue(target.with_suffix(".jpg").is_file(),
                        "the thumbnail is what every card shows")
        self.assertIn("thumbnail", result)


@unittest.skipIf(FFMPEG is None, "ffmpeg is not installed")
class Verifying(_World):
    def test_a_clip_that_decodes_passes(self):
        clip = self.root / "good.ts"
        _valid_ts(clip)
        self.assertTrue(asyncio.run(media.async_verify(self.hass, clip)))

    def test_a_truncated_clip_fails_while_it_can_still_be_refetched(self):
        """Right name, plausible size, no video: discovering this later
        means discovering the hub's copy is gone."""
        clip = self.root / "bad.ts"
        good = self.root / "good.ts"
        _valid_ts(good)
        clip.write_bytes(good.read_bytes()[:300])
        self.assertFalse(asyncio.run(media.async_verify(self.hass, clip)))


class Exporting(_World):
    def _seed(self, start=NOW):
        target = media.clip_path(self.hass, CAMERA, start, ".mp4")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"video")
        target.with_suffix(".jpg").write_bytes(b"jpeg")
        return target

    def test_a_download_and_its_thumbnail_are_copied_in_the_same_layout(self):
        self._seed()
        result = asyncio.run(media.async_export(
            self.hass, CAMERA, NOW, str(self.keep)))
        self.assertEqual(result["count"], 2)
        copied = sorted(p.name for p in self.keep.rglob("*") if p.is_file())
        self.assertEqual(len(copied), 2)
        self.assertTrue(any(p.suffix == ".mp4"
                            for p in self.keep.rglob("*")))
        original = media.clip_path(self.hass, CAMERA, NOW, ".mp4")
        self.assertTrue(original.is_file(), "copied, never moved: the media "
                        "directory stays the working set")

    def test_an_undownloaded_clip_is_a_plain_refusal(self):
        with self.assertRaises(HomeAssistantError) as caught:
            asyncio.run(media.async_export(
                self.hass, CAMERA, NOW, str(self.keep)))
        self.assertEqual(caught.exception.translation_key,
                         "export_not_downloaded")

    def test_a_disallowed_destination_is_refused_by_name(self):
        """A service call must not reach the whole filesystem."""
        self._seed()
        with self.assertRaises(HomeAssistantError) as caught:
            asyncio.run(media.async_export(
                self.hass, CAMERA, NOW, "/etc"))
        self.assertEqual(caught.exception.translation_key,
                         "destination_not_allowed")
        self.assertEqual(
            caught.exception.translation_placeholders["destination"], "/etc",
            "the message has to name the directory that was refused")


class Pruning(_World):
    def _seed(self, start):
        video = media.clip_path(self.hass, CAMERA, start, ".mp4")
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"v")
        video.with_suffix(".jpg").write_bytes(b"t")
        video.with_suffix(".json").write_text("{}")
        return video

    def test_the_oldest_go_with_their_thumbnail_and_sidecar(self):
        oldest = self._seed(NOW - 3000)
        for offset in (2000, 1000, 0):
            self._seed(NOW - offset)
        removed = asyncio.run(media.async_prune(self.hass, CAMERA, 3))
        self.assertEqual(len(removed), 3, "video, jpg and json together")
        self.assertFalse(oldest.exists())
        self.assertFalse(oldest.with_suffix(".jpg").exists())

    def test_protected_presses_survive_however_old(self):
        press = self._seed(NOW - 3000)
        for offset in (2000, 1000, 0):
            self._seed(NOW - offset)
        removed = asyncio.run(media.async_prune(
            self.hass, CAMERA, 3, protected={NOW - 3000}))
        self.assertTrue(press.exists())

    def test_zero_keeps_everything(self):
        self._seed(NOW)
        self.assertEqual(
            asyncio.run(media.async_prune(self.hass, CAMERA, 0)), [])


@unittest.skipIf(FFMPEG is None, "ffmpeg is not installed")
class SecondLens(_World):
    """A dual-lens camera sends both lenses in every download, and the remux
    kept one: ffmpeg selects a single video stream. Measured on a C575D --
    the wide lens first, the telephoto second, both 4K HEVC."""

    def _fetch(self, make):
        source = self.root / "src.ts"
        make(source)
        return self._download(_Client(chunks=[source.read_bytes()]),
                              convert=True)

    def test_transport_stream_keeps_both_frames_in_video_order(self):
        source = self.root / "source.ts"
        _dual_lens_ts(source)
        result = self._download(_Client([source.read_bytes()]))
        clip = media.clip_path(self.hass, CAMERA, NOW, ".ts")
        self.assertEqual(clip.read_bytes(), source.read_bytes())
        self.assertTrue(media.has_second_lens(clip))
        self.assertEqual(result["second_lens"]["video_index"], 1)
        self.assertEqual(result["second_lens"]["url"], result["url"])
        frame = clip.with_suffix(".jpg")
        self.assertNotEqual(frame.read_bytes(), media.second_lens(frame).read_bytes())
        self.assertFalse(media._strays(clip.parent.parent))
        self.assertFalse(clip.with_suffix(".mp4").exists())
        _valid_ts(source)
        result = self._download(_Client([source.read_bytes()]))
        self.assertNotIn("second_lens", result)
        self.assertFalse(media.has_second_lens(clip))

    def test_both_lenses_are_kept_side_by_side(self):
        result = self._fetch(_dual_lens_ts)
        clip = media.clip_path(self.hass, CAMERA, NOW, ".mp4")
        lens2 = media.second_lens(clip)
        self.assertEqual(lens2.name, clip.stem + ".lens2.mp4")
        self.assertEqual(_video_sizes(clip), ["64x64"])
        self.assertEqual(_video_sizes(lens2), ["32x32"])
        self.assertTrue(clip.with_suffix(".jpg").is_file())
        self.assertTrue(media.second_lens(clip.with_suffix(".jpg")).is_file())
        self.assertEqual(result["second_lens"]["path"],
                         media.relative(self.hass, lens2))

    def test_bad_copy_and_failed_audio_recover_independently_per_lens(self):
        # A successful mux can still fail the strict decode. Exercise both
        # recovery paths without storing any private camera recordings.
        original_verify = media.async_verify
        original_run = media._run_ffmpeg
        copied = set()

        async def verify(hass, path):
            if str(path) in copied:
                copied.remove(str(path))
                return False
            return await original_verify(hass, path)

        async def run(hass, args, audio=None):
            if "copy" in args:
                copied.add(args[-1])
                return True
            if audio and "0:v:1" in args:
                return False
            return await original_run(hass, args, audio)

        with (patch.object(media, "_tapo_audio", return_value=media._G711(b"\x7e\xfe" * 4000, "mulaw", 16000)),
              patch.object(media, "_run_ffmpeg", side_effect=run),
              patch.object(media, "async_verify", side_effect=verify)):
            result = self._fetch(_dual_lens_ts)
        self.assertTrue(result["recovered_audio"])
        self.assertTrue(result["second_lens"]["video_only"])
        self.assertFalse(copied)
        clip = media.clip_path(self.hass, CAMERA, NOW, ".mp4")
        for path, sound in ((clip, True), (media.second_lens(clip), False)):
            info = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)],
                                  capture_output=True).stderr
            self.assertEqual(b"Audio: aac" in info, sound)
            self.assertTrue(asyncio.run(original_verify(self.hass, path)))
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_failed_conversion_recovers_both_lenses_without_audio(self):
        async def convert(hass, args):
            if args[:2] == ["-y", "-f"] and "copy" in args:
                return False
            return await run_ffmpeg(hass, args)

        run_ffmpeg = media._run_ffmpeg
        with patch.object(media, "_run_ffmpeg", side_effect=convert):
            result = self._fetch(_dual_lens_ts)
        clip = media.clip_path(self.hass, CAMERA, NOW, ".mp4")
        for path, size in ((clip, "64x64"), (media.second_lens(clip), "32x32")):
            with self.subTest(path=path):
                self.assertEqual(_video_sizes(path), [size])
                self.assertTrue(asyncio.run(media.async_verify(self.hass, path)))
                self.assertTrue(path.with_suffix(".jpg").is_file())
        self.assertTrue(result["video_only"])
        self.assertIn("second_lens", result)
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_a_one_lens_camera_writes_nothing_more(self):
        result = self._fetch(_valid_ts)
        clip = media.clip_path(self.hass, CAMERA, NOW, ".mp4")
        self.assertTrue(clip.is_file())
        self.assertFalse(media.second_lens(clip).exists())
        self.assertNotIn("second_lens", result)
        self.assertEqual(list(self.root.rglob("*.part")), [])

    def test_the_second_lens_is_not_a_clip_of_its_own(self):
        """Retention counts clips; the second lens rides with one."""
        self._fetch(_dual_lens_ts)
        clip = media.clip_path(self.hass, CAMERA, NOW, ".mp4")
        self.assertEqual(media.existing_clip(self.hass, CAMERA, NOW), clip)
        self.assertEqual(media._videos(media.camera_dir(self.hass, CAMERA)),
                         [clip])

    def _seed(self, start, lens2=True):
        clip = media.clip_path(self.hass, CAMERA, start, ".mp4")
        clip.parent.mkdir(parents=True, exist_ok=True)
        for path, body in ((clip, b"wide"), (clip.with_suffix(".jpg"), b"w"),
                           (clip.with_suffix(".json"), b"{}")):
            path.write_bytes(body)
        if lens2:
            media.second_lens(clip).write_bytes(b"tele")
            media.second_lens(clip.with_suffix(".jpg")).write_bytes(b"t")
        return clip

    def test_deleting_a_clip_deletes_its_second_lens(self):
        clip = self._seed(NOW)
        asyncio.run(media.async_delete_clip(self.hass, CAMERA, NOW))
        self.assertEqual([p for p in clip.parent.parent.rglob("*")
                          if p.is_file()], [])

    def test_pruning_takes_the_second_lens_with_its_clip(self):
        oldest = self._seed(NOW - 3000)
        for offset in (2000, 1000, 0):
            self._seed(NOW - offset)
        asyncio.run(media.async_prune(self.hass, CAMERA, 3))
        self.assertFalse(media.second_lens(oldest).exists())
        self.assertFalse(
            media.second_lens(oldest.with_suffix(".jpg")).exists())
        kept = media.clip_path(self.hass, CAMERA, NOW - 2000, ".mp4")
        self.assertTrue(media.second_lens(kept).exists(),
                        "three clips kept means three, not one and a half")

    def test_a_protected_clip_keeps_its_second_lens(self):
        press = self._seed(NOW - 3000)
        for offset in (2000, 1000, 0):
            self._seed(NOW - offset)
        asyncio.run(media.async_prune(
            self.hass, CAMERA, 3, protected={NOW - 3000}))
        self.assertTrue(media.second_lens(press).exists())

    def test_an_export_carries_both_lenses(self):
        self._seed(NOW)
        result = asyncio.run(media.async_export(
            self.hass, CAMERA, NOW, str(self.keep)))
        names = sorted(p.name for p in self.keep.rglob("*") if p.is_file())
        self.assertEqual(result["count"], 4)
        self.assertTrue(any(name.endswith(".lens2.mp4") for name in names))

    def test_the_camera_picture_stays_on_the_main_lens(self):
        """The second lens's frame sorts after its clip's; the camera
        entity's picture must not switch lenses because of it."""
        self._seed(NOW)
        self.assertEqual(asyncio.run(media.async_latest_image(
            self.hass, CAMERA)), b"w")


class Progress(_World):
    """What a progress bar is drawn from. The hub never says how big a clip
    is, so the report is video seconds off the stream's own clock, which
    against the clip's indexed length is a percentage -- plus the bytes so
    far, and the stage, because conversion comes after the last byte."""

    def _reports(self, client, convert=False, **kwargs):
        seen = []
        self._download(client, convert=convert,
                       progress=lambda stage, received, seconds:
                       seen.append((stage, received, round(seconds, 2))),
                       **kwargs)
        return seen

    def test_bytes_and_seconds_rise_as_the_stream_arrives(self):
        import test_video_span as ts
        chunks = [ts.frame(0), ts.frame(1), ts.frame(2)]
        seen = self._reports(_Client(chunks=chunks))
        stages = [stage for stage, _, _ in seen]
        self.assertEqual(stages[0], "downloading")
        self.assertEqual(seen[-1][1], 3 * 188, "every byte counted")
        self.assertEqual(seen[-1][2], 2.0, "the stream's clock, not a guess")

    def test_conversion_is_its_own_stage_after_the_last_byte(self):
        source = self.root / "src.ts"
        _valid_ts(source)
        seen = self._reports(_Client(chunks=[source.read_bytes()]), convert=True)
        self.assertEqual(seen[-1][0], "converting")
        self.assertIn("downloading", [stage for stage, _, _ in seen])

    def test_reports_are_throttled_but_the_first_chunk_is_immediate(self):
        """A dual-lens 4K clip is a few hundred chunks over minutes; one
        event per chunk would flood the bus for no visible gain. One a
        second is plenty, and the first says the download has begun."""
        import test_video_span as ts
        chunks = [ts.frame(n * 0.01) for n in range(50)]
        seen = self._reports(_Client(chunks=chunks))
        downloading = [s for s in seen if s[0] == "downloading"]
        self.assertGreaterEqual(len(downloading), 1)
        self.assertLess(len(downloading), 50, "not one per chunk")

    def test_no_callback_means_no_reports_and_no_error(self):
        self._download(_Client())
        self.assertTrue(
            media.clip_path(self.hass, CAMERA, NOW, ".ts").is_file())


class TheSidecarBackfill(_World):
    def _video(self, day_offset, second, sidecar=None):
        start = NOW - day_offset * 86400 - second
        video = media.clip_path(self.hass, CAMERA, start, ".mp4")
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"v")
        if sidecar is not None:
            video.with_suffix(".json").write_text(json.dumps(sidecar))
        return start, video

    def _classify(self, detections_by_call, days=7):
        calls = []

        class _C:
            def detections(self, camera, low, high):
                calls.append((low, high))
                return detections_by_call.pop(0) if detections_by_call else []

        totals = asyncio.run(media.async_classify_downloads(
            self.hass, _C(), CAMERA, days))
        return totals, calls

    def test_a_bare_clip_gets_its_sidecar_from_the_log(self):
        start, video = self._video(0, 4000)
        totals, calls = self._classify([[
            {"start_time": start + 1, "alarm_type": 6,
             "events_1": (1 << 1) | (1 << 5),
             "event_info": [{"face_id": 7}]}]])
        self.assertEqual(totals, {"scanned": 1, "written": 1,
                                  "days_queried": 1})
        sidecar = json.loads(video.with_suffix(".json").read_text())
        self.assertEqual(sidecar["detection_types"], [2, 6])
        self.assertEqual(sidecar["face_ids"], [7])

    def test_a_clip_the_log_forgot_stays_unclassified(self):
        start, video = self._video(0, 4000)
        totals, _ = self._classify([[]])
        self.assertEqual(totals["written"], 0)
        self.assertFalse(video.with_suffix(".json").exists())

    def test_a_day_already_covered_costs_the_hub_nothing(self):
        self._video(0, 4000, sidecar={"detection_types": [2]})
        totals, calls = self._classify([])
        self.assertEqual(totals["days_queried"], 0)
        self.assertEqual(calls, [])

    def test_days_beyond_the_asked_window_are_left_alone(self):
        self._video(30, 4000)
        totals, calls = self._classify([], days=7)
        self.assertEqual(totals["days_queried"], 0)

    def test_a_stray_folder_is_not_a_date(self):
        (media.camera_dir(self.hass, CAMERA) / "not-a-date").mkdir(
            parents=True)
        totals, _ = self._classify([])
        self.assertEqual(totals["scanned"], 0)


class TheArchiveSearch(_World):
    def _seed(self, start, faces=None, broken=False, video=True):
        clip = media.clip_path(self.hass, CAMERA, start, ".mp4")
        clip.parent.mkdir(parents=True, exist_ok=True)
        if video:
            clip.write_bytes(b"v")
        sidecar = clip.with_suffix(".json")
        if broken:
            sidecar.write_text("{not json")
        else:
            payload = {"detection_types": [2, 6]}
            if faces:
                payload["face_ids"] = faces
            sidecar.write_text(json.dumps(payload))

    def _search(self, wanted):
        return media.archive_face_search(self.hass, CAMERA, set(wanted))

    def test_only_sidecars_naming_the_face_match_newest_first(self):
        self._seed(NOW - 7200, faces=[7])
        self._seed(NOW - 3600, faces=[8])
        self._seed(NOW - 60, faces=[7, 9])
        hits = self._search({"7"})
        self.assertEqual([hit["start_time"] for hit in hits],
                         [NOW - 60, NOW - 7200])
        self.assertEqual(hits[0]["detection_types"], [2, 6])

    def test_no_faces_in_the_sidecar_means_no_match(self):
        """Absent means absent, exactly as the type folders treat it."""
        self._seed(NOW - 60)
        self.assertEqual(self._search({"7"}), [])

    def test_a_broken_sidecar_is_skipped_not_fatal(self):
        self._seed(NOW - 7200, faces=[7])
        self._seed(NOW - 60, broken=True)
        self.assertEqual(len(self._search({"7"})), 1)

    def test_a_sidecar_whose_video_was_pruned_is_skipped(self):
        self._seed(NOW - 60, faces=[7], video=False)
        self.assertEqual(self._search({"7"}), [])

    def test_a_camera_that_never_downloaded_answers_empty(self):
        self.assertEqual(self._search({"7"}), [])


class TheTrustBoundary(_World):
    """Where media.py refuses rather than writes.

    Both guards exist because the paths are built from names the hub
    supplies, and a hub is not a thing to take on faith.
    """

    def test_a_missing_local_media_directory_says_so(self):
        """Home Assistant does not have to have one, and the failure without
        this reads as a KeyError with no hint of what to configure."""
        hass = _Hass(self.root)
        hass.config.media_dirs = {}
        with self.assertRaises(HomeAssistantError) as caught:
            media.media_root(hass)
        self.assertIn("local", str(caught.exception))

    def test_a_camera_name_cannot_climb_out_of_the_media_root(self):
        """camera_slug flattens the name, so the hub cannot reach the guard
        through one -- which is the point: it is still refused."""
        escaping = {"device_id": "../../etc", "alias": "../../etc"}
        path = media.clip_path(self.hass, escaping, NOW, ".ts")
        self.assertTrue(path.is_relative_to(self.root.resolve()))

    def test_a_path_that_leaves_the_root_is_refused(self):
        """The guard's own contract, driven past the slug that currently
        makes it unreachable: if the composed path is outside the media
        directory, nothing is written there."""
        original = media.camera_dir
        media.camera_dir = lambda hass, camera: Path("/etc/tapo")
        try:
            with self.assertRaises(HomeAssistantError) as caught:
                media.clip_path(self.hass, CAMERA, NOW, ".ts")
        finally:
            media.camera_dir = original
        self.assertEqual(caught.exception.translation_key,
                         "outside_media_directory")

    def test_an_ordinary_name_stays_inside_it(self):
        path = media.clip_path(self.hass, CAMERA, NOW, ".ts")
        self.assertTrue(path.is_relative_to(self.root.resolve()))


class ScanningWhatIsOnDisk(_World):
    def test_it_reports_only_the_clips_that_are_really_there(self):
        """The download queue asks this before fetching, so a wrong answer
        either re-downloads what is held or skips what is missing."""
        present = media.clip_path(self.hass, CAMERA, NOW, ".ts")
        present.parent.mkdir(parents=True, exist_ok=True)
        present.write_bytes(b"\x47" * 188)
        found = media.scan_downloaded(self.hass, CAMERA, [NOW, NOW + 3600])
        self.assertEqual(list(found), [NOW])
        self.assertEqual(found[NOW], present)

    def test_a_converted_clip_is_found_as_the_mp4(self):
        """Conversion replaces the .ts, and looking only for the downloaded
        suffix would fetch every converted recording a second time."""
        converted = media.clip_path(self.hass, CAMERA, NOW, ".mp4")
        converted.parent.mkdir(parents=True, exist_ok=True)
        converted.write_bytes(b"\x00" * 32)
        self.assertEqual(media.scan_downloaded(self.hass, CAMERA, [NOW]),
                         {NOW: converted})

    def test_nothing_on_disk_is_an_empty_answer_not_a_failure(self):
        self.assertEqual(
            media.scan_downloaded(self.hass, CAMERA, [NOW, NOW + 3600]), {})


class ReadingAClipsNameBack(_World):
    """The backfill walks the archive and has only the filename to say when
    each recording happened."""

    def test_a_camera_with_no_folder_is_not_an_error(self):
        """It runs over every camera, including ones that have never
        recorded anything."""
        self.assertEqual(
            asyncio.run(media.async_classify_downloads(
                self.hass, _Client(b""), CAMERA, days=1)),
            {"scanned": 0, "written": 0, "days_queried": 0})

    def test_a_file_whose_name_is_not_a_timestamp_is_skipped(self):
        """Anything else in the folder -- an export, a stray -- is passed
        over rather than crashing the walk."""
        self.assertIsNone(media._start_from_path(
            self.root / "2026-08-30" / "not-a-time.ts"))
        self.assertIsNone(media._start_from_path(
            self.root / "junk" / "120000.ts"))

    def test_a_well_formed_name_reads_back_as_its_start(self):
        path = media.clip_path(self.hass, CAMERA, NOW, ".ts")
        self.assertEqual(media._start_from_path(path), NOW)


if __name__ == "__main__":
    unittest.main()
