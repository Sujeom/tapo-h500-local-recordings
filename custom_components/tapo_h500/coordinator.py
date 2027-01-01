"""Polls the hub, turns new activity into events, and downloads rings."""
from __future__ import annotations

from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from .api import H500Client

import asyncio
import time
from pathlib import Path
import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .clips import (
    attach_detections, combine_visits, date_window, describe_codes, detection_types, primary_type,
    direction, end_of, event_type, face_ids, has_detection, in_night,
    local_date, local_hour, merge_visits, newest_matching, prowling,
    same_encounter, sessions, start_of, suggest_ranks,
)
from .const import (
    AUTO_DOWNLOAD_ALL, AUTO_DOWNLOAD_RINGS, CONF_AUTO_DOWNLOAD, CONF_CONVERT_MP4,
    CONF_KEEP_DOWNLOADS, CONF_POLL_INTERVAL, DEFAULT_AUTO_DOWNLOAD,
    DEFAULT_CONVERT_MP4, DEFAULT_KEEP_DOWNLOADS,
    CONF_DOWNLOAD_DELAY, DEFAULT_DOWNLOAD_DELAY,
    CONF_CHECK_LENGTH, DEFAULT_CHECK_LENGTH,
    CONF_LENGTH_TOLERANCE, DEFAULT_LENGTH_TOLERANCE,
    CONF_DOWNLOAD_RETRIES, DEFAULT_DOWNLOAD_RETRIES,
    CONF_REPAIR_SHORT, DEFAULT_REPAIR_SHORT,
    CONF_VERIFY_AUTO_DOWNLOADS, DEFAULT_VERIFY_AUTO_DOWNLOADS,
    CAMERAS_MAX_AGE, CONF_FACE_NAMES, CONF_KEEP_RINGS, DEFAULT_KEEP_RINGS,
    CONF_CAMERA_ORDER, CONF_KEEP_PERSON, DEFAULT_KEEP_PERSON, PERSON_CODES,
    CONF_DOWNLOAD_TYPES, CONF_NIGHT_END, CONF_NIGHT_START,
    DEFAULT_NIGHT_END, DEFAULT_NIGHT_START,
    CONF_SENSITIVITY, DEFAULT_SENSITIVITY, SENSITIVITY_LEVELS,
    DIRECTION_WINDOW, DOWNLOAD_RECHECK_SECONDS, FACE_TRAIL_MAX, DEFAULT_POLL_INTERVAL, DOMAIN, EVENT_ARRIVAL, EVENT_RING,
    ENCOUNTER_SECONDS, EVENT_VISIT, LOITER_GAP,
    AUTO_RESTART_COOLDOWN, AUTO_RESTART_CURE_WINDOW, AUTO_RESTART_RECHECK,
    CONF_AUTO_RESTART, PREVIEW_KEEP,
    DEFAULT_AUTO_RESTART,
    EVENT_AUTO_RESTART,
    EVENT_DOWNLOAD_PROGRESS,
    FIRMWARE_CHECK_SECONDS, LISTING_MEMO_SECONDS, LOOKBACK_SECONDS, MEDIA_CHECK_SECONDS,
    MEDIA_RECOVERY_CHECK_SECONDS,
    MEDIA_EVIDENCE_MAX_AGE,
    POLL_BACKOFF_MAX, POLL_IDLE_AFTER, POLL_IDLE_INTERVAL, PROWL_WINDOW,
    SIGNAL_NEW_CLIP,
    STATUS_MAX_AGE, STORAGE_SAMPLES, TAMPER_CODES,
)
from .models import Camera, Clip
from .media_health import MediaHealth
from .media import (
    EmptyRecordingError, async_download_clip, async_latest_image, clip_path,
    async_preview_clip, async_prune, async_prune_previews, async_verify,
    async_existing_clip, second_lens, async_check_length, ShortRecordingError,
)
from .status import hub_readings, hours_until_full, trend_samples

_LOGGER = logging.getLogger(__name__)

# Seconds between the deep check's first empty answer and its confirming
# second fetch. Module-level so tests can zero it.
EMPTY_CONFIRM_DELAY = 10
PREVIEW_SPACING = 15
PREVIEW_SCAN_INTERVAL = 30 * 60
PREVIEW_RETRY_DELAYS = (60, 300)


def interval_or_default(entry: ConfigEntry) -> int:
    return entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)


def backoff_seconds(base: int, failures: int, cap: int) -> int:
    """How long to wait after this many consecutive failures.

    Doubling, capped. Deliberately not jittered: there is one hub and one
    poller, so there is no thundering herd to spread out, and a predictable
    interval is easier to recognise in a log than a random one.
    """
    if failures <= 0:
        return base
    return min(cap, base * (2 ** failures))


# The entry carries its own coordinator. Home Assistant clears runtime_data
# when the entry unloads, so nothing has to remember to, and no other
# integration can reach it by walking hass.data.
type H500ConfigEntry = ConfigEntry["H500Coordinator"]


def loaded_hubs(hass: HomeAssistant) -> list["H500Coordinator"]:
    """Every hub currently set up.

    Several things legitimately need all of them and have only `hass`: the
    spoken answers, the device triggers, the repair checks. Read from the
    entries rather than from a registry this integration keeps, because a
    parallel registry is the thing runtime_data replaced.
    """
    return [entry.runtime_data
            for entry in hass.config_entries.async_loaded_entries(DOMAIN)
            if getattr(entry, "runtime_data", None) is not None]


def _frame_bytes(path: Path) -> bytes | None:
    """The thumbnail if the fetch produced one. Blocking; run off the loop."""
    return path.read_bytes() if path.is_file() else None


class H500Coordinator(DataUpdateCoordinator[dict[int, list[dict]]]):
    """One poller per hub. Cameras are addressed by their paired-list index."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry,
                 client: H500Client) -> None:
        super().__init__(
            hass, _LOGGER, name=DOMAIN, config_entry=entry,
            update_interval=timedelta(seconds=entry.options.get(
                CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)),
        )
        self.entry = entry
        self.client = client
        self.cameras: list[dict] = []
        self.readings: dict = {}
        self._seen_events: dict[int, set[int]] = {}
        self._preview_seen: dict[int, set[int]] = {}
        self._preview_pending: dict[tuple[int, int], int] = {}
        self._preview_busy = False
        self._manual_previews = set()
        self._preview_next = 0
        self._preview_scan_at = 0
        self._preview_retry: dict[tuple[int, int], tuple[int, int]] = {}
        self._preview_failures = 0
        self._preview_rest_until = 0
        self._seen_clips: dict[int, set[int]] = {}
        # Listings the hub was asked for over a window the poll cannot
        # cover: (camera index, start_date, end_date) -> (fetched_at, clips).
        # Past days do not change, so an answer is kept LISTING_MEMO_SECONDS;
        # the last day comes from the poll on every call, fresh.
        self._listings: dict[tuple[int, str, str], tuple[float, list]] = {}
        # Clips queued for download or being downloaded, by camera index.
        # Read by the preview path: a clip already on its way gets its frame
        # from the download, not from a second session for the same bytes.
        self._downloading: dict[int, set[int]] = {}
        self._download_due: dict[tuple[int, int], float] = {}
        self._completed_end: dict[tuple[int, int], int] = {}
        self._repair_scanned: set[int] = set()
        self._repair_lock = asyncio.Lock()
        # Per camera, the newest clip start a frame fetch was begun for and
        # the task doing it; see async_latest_frame.
        self._frame_attempts: dict[tuple[int, int], asyncio.Task] = {}
        # One scan of the window per poll, shared by every entity that asks.
        # The source each answer was computed from, so a new poll's clips
        # invalidate it by being a different object.
        self._faces_source: object = None
        self._faces_names: dict[str, str] = {}
        self._faces_cache: dict[int | None, dict] = {}
        self._people_source: object = None
        self._people_names: dict[str, str] = {}
        self._people_cache: dict | None = None
        self._primed = False
        # When anything new was last noticed, for the idle backoff. Started at
        # now rather than at zero, so a restart runs at full speed for the
        # first ten minutes instead of treating a fresh process as a quiet
        # house.
        self._last_activity_at = dt_util.utcnow().timestamp()
        self._polls = 0
        # Set by a write so the next poll reads status even when the modulo
        # would skip it; at a 2s interval status is every 30th poll, so
        # without this a control snaps back to its old value for a minute.
        self._force_status = False
        # Which cameras are currently held as silent, and the activity stamp
        # they were holding at. Only a newer recording clears one.
        self._silent_latched: dict[int, int | None] = {}
        self._failures = 0
        # Who has already been seen today, and which day that refers to.
        self._arrived: set[str] = set()
        self._arrival_day: str | None = None
        # The start of the newest visit already announced, per camera...
        self._visits: dict[int, int] = {}
        # ...and the visits announced recently, whatever camera they came from,
        # so a second camera seeing the same arrival on the next poll does not
        # announce it again.
        self._encounters: list[dict] = []
        # How full the disk has been, so a rate can be fitted to it. Memory
        # only: the hub reports how full it is now and nothing about before.
        self.storage_trend: list[tuple[int, float]] = []
        # When the notification snooze ends. None is not snoozed; infinity is
        # snoozed until somebody says otherwise.
        self.snoozed_until: float | None = None
        self._base_interval = interval_or_default(entry)
        # Turn "refresh this every N seconds" into a poll count once, here, so
        # a longer interval configured in options does not silently turn into
        # a much longer refresh age.
        interval = self._base_interval
        self._status_every = max(1, round(STATUS_MAX_AGE / interval))
        self._cameras_every = max(1, round(CAMERAS_MAX_AGE / interval))
        self._media_every = max(1, round(MEDIA_CHECK_SECONDS / interval))
        self._last_media_check = 0.0
        self._firmware_every = max(
            1, round(FIRMWARE_CHECK_SECONDS / interval))
        # What the last cloud firmware check said; the update entity reads it.
        self.firmware_info: dict = {}
        # Whether the hub is serving recordings, and the log of when it was
        # not. Its own object: that state answers to itself and to nothing
        # else, and spread across a coordinator that also polls, downloads,
        # tracks faces and manages retention, "is it wedged, and when did
        # that start" was a question you answered by reading eleven
        # attributes in four places.
        self.media = MediaHealth()
        # The hub's last status answer as it arrived, unparsed.
        self.raw_status: dict = {}
        # Consecutive automatic-download failures per camera index, reset by
        # any success. Three in a row is a pattern -- ffmpeg missing, disk
        # full, media service refusing -- and repairs.py turns it into a
        # notice instead of a warning in a log nobody reads.
        self._download_failures: dict[int, int] = {}
        self._failure_starts: dict[int, set[int]] = {}
        # Clips that did not download, and how many times each was tried.
        # Retried when the hub recovers, not on the next poll -- see
        # _remember_failed_clip.
        self._failed_clips: dict[int, dict[int, int]] = {}
        # Whether the repair checks are currently failing, so the warning is
        # said once rather than every two seconds.
        self._repairs_broken = False

    def signal(self, name: str, index: int) -> str:
        return f"{SIGNAL_NEW_CLIP}_{name}_{self.entry.entry_id}_{index}"

    @property
    def face_names(self) -> dict[str, str]:
        """Owner-supplied names, keyed by the id the hub invented.

        Keys are normalised to strings because the hub reports ids as numbers
        while YAML and the services API hand them over as either, and a map
        that answers to 123 but not "123" looks empty for no visible reason.
        """
        stored = self.entry.options.get(CONF_FACE_NAMES) or {}
        return {str(key): str(value) for key, value in stored.items()}

    @property
    def camera_ranks(self) -> dict[str, int]:
        """Camera name to its distance from the street, where set.

        Keyed by name rather than index because a trail records names, and
        because the paired-list index shifts if a camera is removed while a
        name does not.
        """
        stored = self.entry.options.get(CONF_CAMERA_ORDER) or {}
        ranks: dict[str, int] = {}
        for key, value in stored.items():
            try:
                ranks[str(key)] = int(value)
            except (TypeError, ValueError):
                continue
        return ranks

    def sensitivity(self, index: int) -> tuple[float, int]:
        """How far above its own average this camera has to be to stand out.

        Keyed by camera name rather than index, the same way the layout is: an
        index shifts when a camera is unpaired and a name does not.

        Falls back to the level that has always been used, so a hub configured
        before this existed behaves exactly as it did -- and so does one whose
        stored level is a word this version has never heard of.
        """
        stored = self.entry.options.get(CONF_SENSITIVITY) or {}
        name = (self.cameras[index].get("alias")
                if index < len(self.cameras) else None)
        level = stored.get(name, DEFAULT_SENSITIVITY)
        return SENSITIVITY_LEVELS.get(
            level, SENSITIVITY_LEVELS[DEFAULT_SENSITIVITY])

    def faces_seen(self, index: int | None = None,
                   clips: dict[int, list[dict]] | None = None) -> dict[str, dict]:
        """Every face in the current window, newest sighting first.

        Mirrors the cards' own grouping so a sensor and a card never disagree
        about how many times someone has been seen.

        `clips` overrides what the last completed poll stored, which matters
        exactly once: the arrival check runs inside the poll that fetched the
        recordings, before the coordinator has published them. Reading the
        published copy there would work off the previous poll's data, and on
        the second poll after a restart that turns everyone seen earlier
        today into a fresh arrival. That path is never cached: it is a
        different question about different data.

        Held for the poll it was computed from. Every face sensor, every
        person sensor and the household count ask this, so one scan of every
        clip on every camera was happening dozens of times for one poll's
        worth of unchanged recordings. Two cameras is a millisecond and
        nobody would notice; sixteen busy ones is a third of a second, which
        is a sixth of the poll interval spent answering the same question.

        The answer is shared, not copied. Callers read it; a caller that
        started editing it would be editing everybody's.
        """
        if clips is not None:
            return self._scan_faces(index, clips)
        source = (self.data or {}).get("clips", {})
        # Identity for the clips, because each poll builds a new dictionary
        # and the cache holds a reference to the one it answered for, so the
        # object cannot be recycled underneath this. Equality for the names,
        # because naming a face changes the answer without changing the
        # recordings and does not reload the entry -- a reload costs a fresh
        # login to a hub that wedges under repeated ones. Without this a name
        # somebody just typed would not appear until the next poll.
        names = self.face_names
        if self._faces_source is not source or self._faces_names != names:
            self._faces_source = source
            self._faces_names = dict(names)
            self._faces_cache = {}
        if index not in self._faces_cache:
            self._faces_cache[index] = self._scan_faces(index, source)
        return self._faces_cache[index]

    def _scan_faces(self, index: int | None, source: dict) -> dict[str, dict]:
        indexes = range(len(self.cameras)) if index is None else [index]
        faces: dict[str, dict] = {}
        for position in indexes:
            for clip in source.get(position, []):
                for face_id in face_ids(clip):
                    key = str(face_id)
                    seen = faces.setdefault(
                        key, {"id": key, "sightings": 0, "last_seen": None,
                              "first_seen": None,
                              "camera_index": None, "cameras": set(),
                              "trail": []})
                    seen["sightings"] += 1
                    moment = start_of(clip)
                    # The oldest sighting still inside the poll window. Not a
                    # lifetime first: the window is a day, and anything older
                    # than that the hub no longer returns.
                    if moment is not None and (seen["first_seen"] is None
                                               or moment < seen["first_seen"]):
                        seen["first_seen"] = moment
                    if moment is not None and (seen["last_seen"] is None
                                               or moment > seen["last_seen"]):
                        seen["last_seen"] = moment
                        # Which camera saw them last, so a caller can find the
                        # thumbnail for that sighting. A face id is a
                        # twelve-digit number and means nothing on its own;
                        # the picture is the only way to know who it is.
                        seen["camera_index"] = position
                    alias = self.cameras[position].get("alias")
                    if alias:
                        seen["cameras"].add(alias)
                    if moment is not None:
                        seen["trail"].append(
                            {"camera": alias or f"Camera {position}",
                             "at": moment})
        names = self.face_names
        for key, face in faces.items():
            face["name"] = names.get(key)
            face["cameras"] = sorted(face["cameras"])
            # Newest first, and capped: this becomes an entity attribute and
            # is rewritten to the state machine on every update.
            face["trail"] = sorted(
                face["trail"], key=lambda hop: hop["at"],
                reverse=True)[:FACE_TRAIL_MAX]
            # Where they are now, as far as the hub knows.
            face["last_camera"] = (face["trail"][0]["camera"]
                                   if face["trail"] else None)
            # ...and which way they were going, when that is actually known.
            face["direction"] = direction(
                face["trail"], self.camera_ranks, DIRECTION_WINDOW)
            # ...and whether that trail is a circuit rather than a journey.
            # Needs no ranks, so it works before anyone fills in the layout.
            face["prowling"] = prowling(face["trail"], PROWL_WINDOW)
        return faces

    @property
    def named_people(self) -> dict[str, list[str]]:
        """Every name that has been given, and the face ids sharing it.

        Built from the stored names alone rather than from what has been seen,
        so somebody who was away all day still has their entities.
        """
        groups: dict[str, list[str]] = {}
        for face_id, name in self.face_names.items():
            groups.setdefault(name, []).append(face_id)
        return {name: sorted(ids) for name, ids in sorted(groups.items())}

    def people(self, clips: dict[int, list[dict]] | None = None) -> dict[str, dict]:
        """Named faces merged into one record per person, keyed by name.

        The hub clusters faces, and it clusters the same person more than once
        -- different light, a hat, a different angle -- handing out a separate
        id for each. Naming both is the only way to say they are one person,
        and until now nothing downstream believed it: two sensors called
        "Alice", two arrival events, a trail split in half so the direction she
        was walking could not be worked out from either half.

        Everything is recomputed from the merged trail rather than picked from
        one of the parts. That is the whole point -- gate on one id and door on
        the other is a direction only once they are the same person.

        Held for the poll it was computed from, like the faces it merges, and
        shared rather than copied for the same reason.
        """
        if clips is not None:
            return self._merge_people(clips)
        source = (self.data or {}).get("clips", {})
        names = self.face_names
        if self._people_source is not source or self._people_names != names:
            self._people_source = source
            self._people_names = dict(names)
            self._people_cache = None
        if self._people_cache is None:
            self._people_cache = self._merge_people(None)
        return self._people_cache

    def _merge_people(self, clips: dict | None) -> dict[str, dict]:
        merged: dict[str, dict] = {}
        groups = self.named_people
        for face_id, face in self.faces_seen(clips=clips).items():
            name = face.get("name")
            if not name:
                continue
            person = merged.setdefault(name, {
                "name": name, "ids": [], "sightings": 0, "first_seen": None,
                "last_seen": None, "camera_index": None, "face_id": None,
                "cameras": set(), "trail": [],
            })
            # Every cluster carrying this name, not only the ones seen in the
            # window. An automation matching on the ids it was handed has to
            # match this person tomorrow too, when a different cluster of
            # theirs is the one the hub recognises.
            person["ids"] = groups.get(name) or [face_id]
            person["sightings"] += face.get("sightings", 0)
            first, last = face.get("first_seen"), face.get("last_seen")
            if first is not None and (person["first_seen"] is None
                                      or first < person["first_seen"]):
                person["first_seen"] = first
            if last is not None and (person["last_seen"] is None
                                     or last > person["last_seen"]):
                person["last_seen"] = last
                person["camera_index"] = face.get("camera_index")
                # Which cluster saw them last, so a caller can still find that
                # sighting's own photograph.
                person["face_id"] = face_id
            person["cameras"].update(face.get("cameras") or [])
            person["trail"].extend(face.get("trail") or [])
        for person in merged.values():
            # The entity that represents this person is keyed on the lowest id,
            # so a person the hub only ever clustered once keeps exactly the
            # unique id they already had.
            person["id"] = person["ids"][0]
            person["cameras"] = sorted(person["cameras"])
            person["trail"] = sorted(
                person["trail"], key=lambda hop: hop["at"],
                reverse=True)[:FACE_TRAIL_MAX]
            person["last_camera"] = (person["trail"][0]["camera"]
                                     if person["trail"] else None)
            person["direction"] = direction(
                person["trail"], self.camera_ranks, DIRECTION_WINDOW)
            person["prowling"] = prowling(person["trail"], PROWL_WINDOW)
        return merged

    def everyone(self) -> list[dict]:
        """One record per distinct person in the window.

        Named faces merged, and every face with no name as itself. Unnamed
        clusters cannot be merged -- a name is the only evidence that two ids
        are one person -- and they are the more interesting half anyway.
        """
        return list(self.people().values()) + [
            face for face in self.faces_seen().values() if not face.get("name")]

    def suggested_ranks(self) -> dict[str, int]:
        """Where the cameras probably sit, from how people have actually moved.

        The layout screen calls this the one thing the integration cannot work
        out for itself, which was true of the hub and not of the recordings:
        people arrive from the street and walk towards the door, so whichever
        camera sees them first is the one nearer the street.

        A suggestion and nothing more -- it fills in the form's defaults and
        the owner still presses submit. Empty until somebody has actually been
        seen crossing between two cameras.
        """
        return suggest_ranks([person.get("trail") or []
                              for person in self.everyone()], DIRECTION_WINDOW)

    def household(self, window: int) -> dict:
        """Who has been seen lately, who has been seen today, and who has not.

        One entity per person is the right shape for automating and the wrong
        one for looking at: with five people named, "is anybody about" means
        reading five sensors and comparing five timestamps by eye.

        Deliberately three lists rather than a presence guess. `not_seen`
        especially: a camera watches a doorstep, not a house, so somebody
        indoors is invisible to it and somebody who left through a door with
        no camera on it is too. Not being seen is not evidence of absence, and
        the names say so.
        """
        now = int(dt_util.utcnow().timestamp())
        today = local_date(now)
        people = self.people()
        recent: list[str] = []
        so_far: list[str] = []
        for name in self.named_people:
            last = (people.get(name) or {}).get("last_seen")
            if last is None:
                continue
            if now - last <= window:
                recent.append(name)
            if local_date(last) == today:
                so_far.append(name)
        return {
            "seen_recently": sorted(recent),
            "seen_today": sorted(so_far),
            "not_seen": sorted(set(self.named_people) - set(recent)),
        }

    def person_for(self, face_id: str) -> dict:
        """The merged person an id belongs to, or the bare face if unnamed."""
        key = str(face_id)
        name = self.face_names.get(key)
        if name:
            return self.people().get(name) or {}
        return self.faces_seen().get(key) or {}

    def _note_arrivals(self, clips: dict[int, list[dict]]) -> None:
        """Fire once per named PERSON per local day, on their first sighting.

        Per person, not per face id. The hub clusters the same person more than
        once, and keying this on the cluster announced Alice twice on any
        morning both of hers happened to fire -- which reads as her arriving,
        leaving and arriving again.

        The detection event fires every time anyone crosses a camera. That is
        correct for a doorbell and useless for a household: someone who works
        from home trips the front camera a dozen times a day, and only the
        first of those is worth being told about. This is the only place that
        distinction exists.

        The set is rebuilt when the local day rolls over rather than at a
        fixed hour, so it follows whatever "today" means here.

        Silent on the first poll. The window holds a day of recordings, so a
        restart at teatime would otherwise announce everyone who came home
        that morning as if they had just walked in.
        """
        now = int(dt_util.utcnow().timestamp())
        today = local_date(now)
        if self._arrival_day != today:
            self._arrival_day = today
            self._arrived = set()
        # people() holds only faces that have been named, which is the filter
        # this used to apply by hand: an unnamed id is a stranger, and a
        # stranger appearing is what the detection event already reports.
        # "Face 481036337152 has arrived" would be worse than saying nothing.
        for name, person in self.people(clips=clips).items():
            if name in self._arrived:
                continue
            last = person.get("last_seen")
            if last is None or local_date(last) != today:
                continue
            self._arrived.add(name)
            if not self._primed:
                continue
            self.hass.bus.async_fire(EVENT_ARRIVAL, {
                "entry_id": self.entry.entry_id,
                # The cluster that actually saw them, so a caller can still
                # find that sighting's photograph...
                "face_id": person.get("face_id"),
                # ...and every cluster that is this person, because matching
                # on one id would miss half their sightings.
                "face_ids": person.get("ids") or [],
                "name": name,
                "camera": person.get("last_camera"),
                "at": last,
                # Where they were heading, when the cameras have been given an
                # order. Absent otherwise rather than guessed.
                "direction": person.get("direction"),
            })

    def _visit_payload(self, index: int, clips: list[dict],
                       visit: tuple[int, int, int]) -> dict:
        """What one visit looks like to an automation."""
        start, end, count = visit
        during = [clip for clip in clips
                  if start <= (start_of(clip) or -1) <= end]
        codes = sorted({code for clip in during
                        for code in detection_types(clip)})
        names = self.face_names
        faces = sorted({str(face) for clip in during
                        for face in face_ids(clip)})
        camera = (self.cameras[index] if index < len(self.cameras) else {})
        options = self.entry.options
        return {
            "entry_id": self.entry.entry_id,
            "camera": camera.get("alias") or f"Camera {index}",
            "camera_index": index,
            "at": start,
            # Decided here rather than in whatever reads this. A window that
            # wraps midnight is the obvious thing to get wrong -- 23 is inside
            # 22-to-6 and 12 is not, and comparing naively marks the whole day
            # as night -- and every consumer would get it wrong separately.
            "night": in_night(
                local_hour(start),
                options.get(CONF_NIGHT_START, DEFAULT_NIGHT_START),
                options.get(CONF_NIGHT_END, DEFAULT_NIGHT_END)),
            # How many recordings the visit has so far, which at the moment it
            # is announced is one. It grows; the event does not fire again.
            "recordings": count,
            "detections": codes,
            "detection": describe_codes(codes),
            "face_ids": faces,
            # Who, where they have been named. An empty list is the ordinary
            # case and means "nobody the hub matched to a name", not "nobody".
            "names": sorted({names[face] for face in faces if face in names}),
        }

    def _note_visits(self, clips_by_camera: dict[int, list[dict]]) -> None:
        """Fire once when a visit begins, rather than once per recording.

        The detection event is the right grain for a doorbell press and the
        wrong one for a person: the hub reports moments, so four minutes at the
        door is a string of fifteen-second clips and an automation wired to
        detections sends sixteen notifications about one visitor.

        Announced at the start of the visit, because that is the only moment a
        notification is worth sending. Nothing about how it ends is known then
        -- everybody who is about to stay ten minutes has also been there for
        one clip -- which is why the delivery and loitering signals exist
        separately and are both retrospective.

        Silent until primed, like arrivals and for the same reason: the window
        holds a day, so a restart would otherwise announce every visit since
        breakfast at once.
        """
        fresh: list[dict] = []
        for index, clips in clips_by_camera.items():
            visits = sessions(clips, LOITER_GAP)
            if not visits:
                continue
            newest = visits[-1]
            # Only ever forward. A clip arriving late cannot resurrect a visit
            # already announced, and an earlier one appearing in the window is
            # history rather than news.
            if newest[0] <= self._visits.get(index, 0):
                continue
            self._visits[index] = newest[0]
            if not self._primed:
                continue
            fresh.append(self._visit_payload(index, clips, newest))

        for group in merge_visits(fresh, ENCOUNTER_SECONDS, DIRECTION_WINDOW):
            combined = combine_visits(group)
            # Cameras rarely index a shared arrival on the same poll -- at two
            # seconds apart they usually land on consecutive ones -- so the
            # merge above catches only half the cases. The other half is
            # answered by remembering what was just announced.
            if any(same_encounter(before, combined, ENCOUNTER_SECONDS,
                                  DIRECTION_WINDOW)
                   for before in self._encounters):
                continue
            self._encounters.append(combined)
            self.hass.bus.async_fire(EVENT_VISIT, combined)
        # Nothing older than the longest window either rule looks at can
        # suppress anything, and this is memory that would otherwise only grow.
        cutoff = int(dt_util.utcnow().timestamp()) - DIRECTION_WINDOW
        self._encounters = [entry for entry in self._encounters
                            if entry["at"] >= cutoff]

    def clips_for(self, index: int) -> list[dict]:
        return (self.data or {}).get("clips", {}).get(index, [])

    async def async_recordings(self, index: int, start_date: str,
                               end_date: str) -> tuple[Camera, list[dict]]:
        """A camera's recordings over a date range, from what is already
        known before anything is asked of the hub.

        A card lists on first paint and every minute after, and every card
        type does. That listing cost three hub round trips -- one to learn
        which camera was meant, one for the clips, one for the detections
        -- while the poll was already holding the last day of all of it,
        detections attached, and the hub was busy for minutes at a time
        serving a dual-lens 4K camera's downloads. The cards were waiting
        in that queue.

        The camera is the coordinator's own record. The split is by clip,
        not by window: a card covering one local day asks for the UTC dates
        that span it, which west of UTC reaches back past the poll's
        lookback, so "does the window fit the poll" would send the common
        case to the hub. Every clip from the last day is the poll's, fresh,
        on every call. Only the part of the window before that is asked of
        the hub -- scoped to those dates, not the whole window -- and the
        answer is kept a while: past days do not gain clips, they only lose
        them to the hub's loop recording, which a bounded memo tolerates.
        """
        if index < 0 or index >= len(self.cameras):
            raise ValueError(
                f"Camera index must be between 0 and {len(self.cameras) - 1}")
        camera = self.cameras[index]
        first, last = date_window(start_date, end_date)
        now = dt_util.utcnow().timestamp()
        fresh_from = now - LOOKBACK_SECONDS
        recent = [clip for clip in self.clips_for(index)
                  if first <= (start_of(clip) or -1) < last]
        if first >= fresh_from:
            return camera, sorted(recent, key=lambda c: start_of(c) or 0)
        # The hub is asked only up to the day the poll takes over. That date
        # moves once a day, so a card's key is stable between midnights.
        until = min(end_date, dt_util.utc_from_timestamp(fresh_from)
                    .strftime("%Y%m%d"))
        key = (index, start_date, until)
        kept = self._listings.get(key)
        if kept is None or now - kept[0] > LISTING_MEMO_SECONDS:
            listed = await self.hass.async_add_executor_job(
                self.client.search_recordings, camera, start_date, until)
            self._listings[key] = (now, listed)
            for stale in [k for k, (at, _) in self._listings.items()
                          if now - at > LISTING_MEMO_SECONDS]:
                del self._listings[stale]
            kept = self._listings[key]
        older = [clip for clip in kept[1]
                 if (start_of(clip) or -1) < fresh_from]
        seen = {start_of(clip) for clip in recent}
        merged = recent + [c for c in older if start_of(c) not in seen]
        return camera, sorted(merged, key=lambda c: start_of(c) or 0)

    async def async_latest_frame(self, index: int, camera: dict) -> bytes | None:
        """The newest indexed clip's frame, fetched from the hub if need be.

        The camera and latest-event entities promise the newest clip's frame,
        but a thumbnail is written by a download. So whenever the newest clip
        is not downloaded yet -- still in flight, filtered out by mode or
        download type, or failed -- the newest frame on disk is the previous
        event, which is exactly what the notification's Camera button used to
        show: an old photo, at the moment somebody pressed it to see this one.

        The preview machinery makes exactly the missing file and caches it at
        the path the download would use, so one fetch per clip closes the gap.
        One, marked before it starts: this runs on every frontend look at the
        picture, and a hub that would not serve the frame the first time must
        not be asked once per poll -- each ask is a whole media session
        against a device that is easy to overload. The next clip gets its own
        attempt, so a refusal does not stick.

        Marking alone is not enough, because the frontend asks the camera and
        the latest-event picture at the same moment. The second one would find
        the clip already marked, skip the fetch and read the file while the
        first was still writing it -- served the old frame by the very
        bookkeeping meant to stop it. So the fetch is shared: whoever arrives
        during one waits for it and sees what it produced.

        While the hub is still recording there is no indexed clip and no
        frame of it exists anywhere, so nothing is asked for and the previous
        event is served -- that part is physics.
        """
        starts = [start for clip in self.clips_for(index)
                  if (start := start_of(clip)) is not None
                  and (end_of(clip) or 0) > start]
        newest = max(starts, default=None)
        if newest is not None:
            await self._ensure_frame(index, camera, newest)
        return await async_latest_image(self.hass, camera)

    async def async_frame_for(self, index: int, camera: dict,
                              start_time: int) -> bytes | None:
        """One event's own frame, fetched from the hub if need be.

        What the latest-event picture serves once an event has fired: the
        frame of THAT event, addressed by its start time, rather than of
        whatever clip is newest in the index -- which a minute later is the
        next visitor. A notification's Image button opens this picture's
        dialog, so the picture has to be the one the notification was about.

        The same one-attempt-per-clip guard as async_latest_frame, keyed by
        clip rather than by camera, so a look at this event and a look at the
        newest one cannot take turns cancelling each other's attempt.

        Falls back to the newest thumbnail on disk when the hub would not
        produce this one: a picture of the wrong moment beats a dialog with
        nothing in it, and it is what this entity always showed before.
        """
        await self._ensure_frame(index, camera, start_time)
        frame = await self.hass.async_add_executor_job(
            _frame_bytes, clip_path(self.hass, camera, start_time, ".jpg"))
        if frame is not None:
            return frame
        return await async_latest_image(self.hass, camera)

    async def _ensure_frame(self, index: int, camera: dict, start_time: int) -> None:
        """One fetch per clip, shared by everyone who asks while it runs."""
        if self.previews_paused or self.downloading(index, start_time):
            # The download writes the very frame a preview would fetch.
            # Serve what is on disk until it lands rather than open a second
            # session for the same bytes -- and hold every other tile up.
            return
        key = (index, start_time)
        fetch = self._frame_attempts.get(key)
        if fetch is None:
            # Attempts for clips older than the poll window can go: the hub
            # no longer lists them, so nothing will ask for them again.
            for old in [k for k in self._frame_attempts
                        if k[0] == index and k[1] < start_time - LOOKBACK_SECONDS]:
                del self._frame_attempts[old]
            fetch = self.hass.async_create_task(
                self._fetch_frame(index, camera, start_time))
            self._frame_attempts[key] = fetch
        # Shielded, so a viewer closing the tab mid-fetch cancels its own
        # wait and not the fetch: the attempt is already marked, so a
        # cancelled fetch would leave this clip marked as tried and never
        # tried, and the old frame would stay until the next event.
        await asyncio.shield(fetch)

    async def _fetch_frame(self, index: int, camera: dict, start_time: int) -> None:
        """Fetch one clip's frame, then keep the strays in check.

        Here rather than on a timer because this is the only thing that makes
        them: one arrives, one is swept, and a camera nobody looks at costs
        nothing.
        """
        await async_preview_clip(self.hass, self.client, camera, start_time,
                                 coordinator=self, index=index)
        for removed in await async_prune_previews(self.hass, camera, self.entry.options):
            _LOGGER.debug("Pruned stray preview %s", removed)

    def last_activity(self, index: int) -> int | None:
        moments = [start_of(clip) for clip in self.clips_for(index)]
        moments = [moment for moment in moments if moment is not None]
        return max(moments) if moments else None

    @property
    def snoozed(self) -> bool:
        """Whether notifications are muted right now.

        A flag, not a filter. Nothing here stops recording, downloading or
        firing events while it is set -- footage during a snooze is the
        footage most likely to be wanted afterwards. What it mutes is the
        automation, which is where notifications are decided.

        Expiry needs no timer. Every entity reading this redraws on each poll,
        which is every couple of seconds.
        """
        if self.snoozed_until is None:
            return False
        if dt_util.utcnow().timestamp() >= self.snoozed_until:
            # Tidy up so the attribute does not keep showing a past time.
            self.snoozed_until = None
            return False
        return True

    def snooze(self, seconds: float | None) -> float | None:
        """Mute for this long. None is indefinite, 0 cancels.

        Deliberately not written to disk. A snooze is a "not for the next
        hour" decision, and one that outlived a restart would be a silent
        doorbell nobody remembered turning off.
        """
        if seconds is not None and seconds <= 0:
            self.snoozed_until = None
        elif seconds is None:
            self.snoozed_until = float("inf")
        else:
            self.snoozed_until = dt_util.utcnow().timestamp() + seconds
        self.async_update_listeners()
        return self.snoozed_until

    def days_until_full(self) -> float | None:
        """When the hub starts overwriting, at the rate seen so far."""
        hours = hours_until_full(
            self.storage_trend, self.readings.get("storage_used_percent"))
        return None if hours is None else round(hours / 24, 2)

    def silent_seconds(self, index: int) -> int | None:
        """How long this camera has produced nothing, as far as can be told.

        None until the first poll has completed -- before that, an empty list
        means "not asked yet", not "nothing happened", and reporting every
        camera silent on startup would be an alarm about the integration
        rather than the hardware.

        Capped at the poll window. A camera that has produced nothing at all
        is reported as exactly the window, because that is the whole of what
        the hub was asked about; anything longer would be invented.
        """
        if not self._primed:
            return None
        last = self.last_activity(index)
        if last is None:
            return LOOKBACK_SECONDS
        return max(0, int(dt_util.utcnow().timestamp()) - last)

    def latch_silent(self, index: int, tripped: bool) -> bool:
        """Hold a silence alarm until the camera actually records again.

        The adaptive half of the test un-fires as the silence lengthens, and
        that is the opposite of what a watchdog owes anyone. Its baseline is
        drawn from the clips still inside the poll window, so the evidence
        ages out while the camera stays dark: a doorbell doing thirty a day
        trips at nine hours, reads healthy again at twelve as its own history
        scrolls out of the window, and predicts nothing at all past a day.
        Measured against a real outage, not reasoned about.

        The ceiling still catches it at the configured hours, so the fault was
        never invisible -- but an alarm that switches itself off while the
        fault is still there is worse than one that never fired, because the
        dashboard says fine and the automation sees no transition to act on.

        So the trip latches, and only the camera recording again clears it --
        the same rule the restart breaker uses, for the same reason.
        """
        last = self.last_activity(index)
        if index in self._silent_latched:
            # A stamp that has moved is a recording that arrived after the
            # alarm tripped. Nothing else counts as recovery: the expectation
            # falling back under its line is the decay this exists to ignore.
            if last is not None and last != self._silent_latched[index]:
                del self._silent_latched[index]
            else:
                return True
        if tripped:
            self._silent_latched[index] = last
        return tripped

    def silent_latched(self, index: int) -> bool:
        """Whether this camera's alarm is being held rather than re-proved."""
        return index in self._silent_latched

    def tampered(self, within: int) -> list[tuple[str, int]]:
        """Every report of a camera being interfered with, newest first.

        The binary sensor for code 19 holds for thirty seconds and then clears,
        which is right for a history graph and wrong for this: somebody lifting
        a camera off its mount is a fact the owner needs whenever they next
        open Home Assistant, not only if they happened to be looking.
        """
        since = int(dt_util.utcnow().timestamp()) - within
        found: list[tuple[str, int]] = []
        for index, camera in enumerate(self.cameras):
            for clip in self.clips_for(index):
                moment = start_of(clip)
                if moment is None or moment < since:
                    continue
                if has_detection(clip, TAMPER_CODES):
                    found.append(
                        (camera.get("alias") or f"Camera {index}", moment))
        found.sort(key=lambda item: item[1], reverse=True)
        return found

    def silent_cameras(self, threshold: int) -> list[str]:
        """The names of every camera quiet for longer than `threshold`."""
        quiet = []
        for index, camera in enumerate(self.cameras):
            seconds = self.silent_seconds(index)
            if seconds is not None and seconds >= threshold:
                quiet.append(camera.get("alias") or f"Camera {index}")
        return quiet

    async def async_refresh_after_write(self) -> None:
        """Refresh once after a write, and make that poll read status.

        The refresh is the one the caller was already making -- the flag only
        changes what it fetches, never how often. Asking for a second poll
        would be exactly the traffic this hub wedges under.
        """
        self._force_status = True
        await self.async_request_refresh()

    def _pace(self) -> None:
        """Set the poll interval to suit what the hub and the house are doing.

        Three states, in that order of precedence. A hub that is not answering
        backs off hard, because pytapo re-authenticates when its token stops
        working and a stream of fresh logins is what wedges an H500. A house
        where nothing has happened for ten minutes backs off gently, because
        most of this integration's traffic is asking a quiet hub whether
        anything happened yet. Anything else runs at full speed.

        Deliberately one place. Two independent writers of `update_interval`
        would each undo the other depending on which poll finished last.
        """
        if self._failures:
            wanted = backoff_seconds(
                self._base_interval, self._failures, POLL_BACKOFF_MAX)
            why = "hub not answering"
        elif (dt_util.utcnow().timestamp() - self._last_activity_at
                >= POLL_IDLE_AFTER):
            # Never faster than configured: this only ever slows things down.
            wanted = max(self._base_interval, POLL_IDLE_INTERVAL)
            why = "nothing happening"
        else:
            wanted = self._base_interval
            why = "recent activity"
        if wanted != (self.update_interval.total_seconds()
                      if self.update_interval else None):
            _LOGGER.debug("Polling every %ss (%s)", wanted, why)
            self.update_interval = timedelta(seconds=wanted)

    async def _async_update_data(self) -> dict:
        """Poll, paced to what the hub and the house are doing."""
        try:
            data = await self._poll()
        except Exception:
            self._failures += 1
            self._pace()
            raise
        self._failures = 0
        self._pace()
        if (self.entry.options.get("storage_limit_gb") and self.cameras
                and time.monotonic() >= getattr(self, "_next_storage_check", 0)
                and getattr(self.entry, "runtime_data", None) is self):
            from .storage import enforce
            self._next_storage_check = time.monotonic() + 3600
            self.entry.async_create_background_task(
                self.hass, enforce(self.hass), "H500 local media retention")
        return data

    async def _poll(self) -> dict:
        # Counted up front, not on the way out.
        #
        # Every cadence below is `poll % every == 0`, and the counter used to
        # advance only where a poll finished. So it froze the moment the hub
        # stopped answering -- and whichever gates happened to be open at that
        # instant stayed open for the whole outage. A hub that was already
        # failing got its camera list re-fetched, its status read and its
        # media port handshaken on every single retry, which is the opposite
        # of what a struggling device needs. Reading the old value keeps poll
        # zero doing everything, which is what leaves nothing blank on startup.
        poll, self._polls = self._polls, self._polls + 1

        # The paired camera list changes only when a camera is added or
        # removed, and costs 58ms -- more than the detection lookups it used to
        # precede. Fetch it on the first poll and then rarely, but never leave
        # it empty: a failure with nothing cached is still fatal to the poll.
        if not self.cameras or poll % self._cameras_every == 0:
            try:
                self.cameras = await self.hass.async_add_executor_job(
                    self.client.cameras)
            except Exception as err:
                if not self.cameras:
                    raise UpdateFailed(
                        f"Could not list H500 cameras: {err}") from err
                # A refresh failing is survivable; the cached list is still good.
                _LOGGER.debug("Camera list refresh failed, keeping cached: %s", err)
            else:
                from .storage import remember_names
                remember_names(self.hass, self.entry, self.cameras)
        cameras = self.cameras

        now = int(dt_util.utcnow().timestamp())
        window = now - LOOKBACK_SECONDS
        clips_by_camera: dict[int, list[dict]] = {}
        for index, camera in enumerate(cameras):
            try:
                fetch = getattr(self.client, "activity", None)
                if fetch is not None:
                    # One round trip for both searches -- proven on hardware,
                    # and half the per-poll load on a hub that is easy to
                    # overload.
                    clips, detections = await self.hass.async_add_executor_job(
                        fetch, camera, window, now + 60)
                else:
                    # Clients without the batched call: the test doubles, and
                    # the exact behaviour this had before batching existed.
                    clips = await self.hass.async_add_executor_job(
                        self.client.recent, camera, window, now + 60)
                    detections = await self.hass.async_add_executor_job(
                        self.client.detections, camera, window, now + 60)
            except Exception as err:
                raise UpdateFailed(f"Could not poll H500 activity: {err}") from err
            # One record per clip carrying both what was recorded and what
            # triggered it, so every consumer classifies the same way.
            attach_detections(clips, detections)
            clips_by_camera[index] = clips

            # The detection log lands before a clip is indexed, so prefer it as
            # the event source. Downloads always come from the clip index,
            # which is the only place exact clip boundaries exist.
            #
            # No log this poll is one of two things. A firmware without the
            # search never has one, and its clips are the only events there
            # are. A hub that has the search and did not answer this once --
            # a timeout, a reset -- must not have its clips stand in. They
            # carry no codes, and events are keyed on start time AND codes,
            # so every clip in the window already announced with its codes
            # fired again as a fresh, unclassified event: one bad poll
            # delivered a day's motion as "Activity at the door", past any
            # filter that had left motion unticked. Nothing is lost by
            # announcing nothing: the search is asked again next poll, and a
            # detection not yet announced is fresh then.
            if detections is not None:
                announce = detections
            elif self.client.detection_supported:
                announce = []
            else:
                announce = clips
            self._fire(index, announce, self._seen_events, window)
            if camera.get("hub_storage_enabled") is not False:
                # Keep the initial baseline, but do not consume new clips while offline.
                if not self._primed or not self.previews_paused:
                    self._download_new(index, camera, clips, window)
                self._queue_previews(index, clips, now)
            else:
                self._preview_seen.pop(index, None)


        # Status last, and not every poll. It used to run before the detection
        # lookups, so every notification waited on a round trip fetching LED
        # state and storage figures. Poll 0 still fetches it, so nothing is
        # blank on startup.
        if self._force_status or poll % self._status_every == 0:
            self._force_status = False
            try:
                # Kept alongside the parsed readings, for diagnostics. The
                # parser reads the keys it knows and drops the rest, so a
                # field a newer firmware added is invisible to everything --
                # which is how `detect_status` went unnoticed until somebody
                # dumped the JSON by hand.
                self.raw_status = await self.hass.async_add_executor_job(
                    self.client.hub_status)
                self.readings = hub_readings(self.raw_status)
                # One sample per status refresh, which is once a minute. The
                # forecast has nothing else to work from -- the hub reports
                # how full it is and never how full it was.
                self.storage_trend = trend_samples(
                    self.storage_trend, now,
                    self.readings.get("storage_used_percent"),
                    STORAGE_SAMPLES)
            except Exception as err:
                # Status is a bonus; never fail the whole poll over it.
                _LOGGER.debug("Hub status unavailable: %s", err)
        # The media port's handshake, on its own slow cadence. Skipped while
        # a session is open: an extra connection against a hub mid-download
        # is a variable the wedge investigation does not need.
        check = getattr(self.client, "check_media", None)
        lock = getattr(self.client, "_lock", None)
        # A stale pre-restart verdict must not trip the breaker. Wait for
        # fresh evidence after boot and retry an idle, unhealthy port sooner.
        elapsed = now - self.media.restarted_at
        booting = 0 <= elapsed < AUTO_RESTART_RECHECK and self.media.restarted_at > 0
        recovering = (self.media.wedged or self.media.restart_broken
                      or self.media_status in ("silent", "unreachable"))
        check_due = (poll % self._media_every == 0
                     or (recovering and now - self._last_media_check >= MEDIA_RECOVERY_CHECK_SECONDS)
                     or (self.media.recheck_at is not None and now >= self.media.recheck_at))
        fresh_wedge = False
        if (check is not None and check_due and not booting
                and not (lock is not None and lock.locked())):
            self._last_media_check = now
            generation = self.media.served_generation
            try:
                status = await self.hass.async_add_executor_job(check)
                if self.media.served_generation == generation:
                    self.note_media_status(status)
                    fresh_wedge = status == "wedged"
            except Exception as err:  # noqa: BLE001 - a health check must not hurt
                _LOGGER.debug("Media port check failed: %s", err)
            # The case-D experiment: one fresh player_id per wedge episode,
            # so the next session's log line answers whether stale hub state
            # is keyed to the reused id. Once, not per poll -- repeating it
            # would erase the evidence of whether one rotation was enough.
            rotate = getattr(self.client, "rotate_player_id", None)
            if self.media_status == "wedged" and not self.media.rotated:
                if rotate is not None:
                    rotate()
                    self.note_recovery_attempt("player id rotated")
                self.media.rotated = True
            elif self.media_status == "healthy":
                self.media.rotated = False

        # The deep check: when no media session has taught us anything for
        # an hour and an indexed clip exists, fetch two seconds of it in the
        # background and feed the same counters the downloads feed. This is
        # what finds the serving-empty failure on a quiet day -- and what
        # notices recovery without waiting for a download. Skipped while a
        # session is in flight (evidence is already on its way) and for
        # clients without the call (the test doubles).
        # The post-restart recheck: minutes after an automatic restart,
        # force the deep check due. Bytes prove the cure and re-arm
        # everything; an empty answer feeds the breaker while the failure
        # is still inside its cure window.
        if self.media.recheck_at is not None and now >= self.media.recheck_at:
            self.media.recheck_at = None
            self.media.evidence_at = 0.0

        fetchable = getattr(self.client, "iter_recording", None)
        spawn = getattr(self.entry, "async_create_background_task", None)
        lock = getattr(self.client, "_lock", None)
        # A healthy port alone cannot prove that a clip carries video.
        evidence_age = (MEDIA_RECOVERY_CHECK_SECONDS
                        if self.media_serving_empty or self.media.restart_broken
                        else MEDIA_EVIDENCE_MAX_AGE)
        if (fetchable is not None and spawn is not None and not booting
                and self.media_status not in ("wedged", "silent", "unreachable")
                and now - self.media.evidence_at >= evidence_age
                and not (lock is not None and lock.locked())):
            newest = None
            for index in clips_by_camera:
                for clip in clips_by_camera[index]:
                    start, end = start_of(clip), end_of(clip)
                    if (start and end and end > start
                            and (newest is None or start > newest[1])):
                        newest = (index, start, end)
            if newest is not None:
                index, start, end = newest
                # Provisional stamp so the next 2-second poll does not
                # spawn a second fetch while this one runs.
                self.media.evidence_at = now
                spawn(self.hass,
                      self._deep_media_check(cameras[index], start, end),
                      f"{DOMAIN} media health check")

        # Opt-in self-healing. Both media failure modes -- refused sessions
        # and the hollow ones -- are cured by a reboot and by nothing else
        # ever found, so with the owner's say-so the coordinator presses its
        # own restart button: once, loudly, and never inside the cooldown,
        # which makes a reboot loop impossible however long a failure
        # persists. Everything else (dark cameras included) stays hands-off
        # -- rebooting the hub at flat camera batteries gains nothing.
        if self.entry.options.get(CONF_AUTO_RESTART, DEFAULT_AUTO_RESTART):
            reason = None
            if fresh_wedge and self.media_status == "wedged":
                reason = "wedged"
            elif (self.media_serving_empty and
                  self.media.evidence_at >= self.media.restarted_at + AUTO_RESTART_RECHECK):
                reason = "empty"
            reboot = getattr(self.client, "reboot", None)
            # The circuit breaker: a failure back within half an hour of a
            # restart means restarting is not the cure -- a new failure in
            # a familiar coat, which a reboot every six hours would mask
            # forever. Only real recovery (bytes served) re-arms it.
            if (reason is not None and not self.media.restart_broken
                    and AUTO_RESTART_RECHECK <= elapsed <= AUTO_RESTART_CURE_WINDOW):
                self.media.restart_broken = True
                _LOGGER.warning(
                    "The automatic restart did not cure the media failure "
                    "(%s is back within %.0f minutes); automatic restarts "
                    "are paused until recordings actually serve again",
                    reason, elapsed / 60)
            if (reason is not None and reboot is not None
                    and not self.media.restart_broken
                    and elapsed >= AUTO_RESTART_COOLDOWN):
                self.media.restarted_at = now
                self.note_restarting()
                _LOGGER.warning(
                    "Restarting the hub automatically: media service %s. "
                    "Expect about two minutes of downtime. Turn this off "
                    "under Configure if it was not wanted.", reason)
                self.media.recheck_at = now + AUTO_RESTART_RECHECK
                self.hass.bus.async_fire(EVENT_AUTO_RESTART, {
                    "entry_id": self.entry.entry_id, "reason": reason})
                try:
                    await self.hass.async_add_executor_job(reboot)
                except Exception as err:  # noqa: BLE001 - the drop IS the reboot
                    _LOGGER.debug("Restart call ended with %s, which is "
                                  "what a reboot looks like",
                                  type(err).__name__)

        # What the hub already knows about newer firmware, a few times a
        # day. A local read of its cached block -- nothing commands it to
        # contact TP-Link; see H500Client.firmware_update.
        firmware = getattr(self.client, "firmware_update", None)
        if firmware is not None and poll % self._firmware_every == 0:
            try:
                self.firmware_info = await self.hass.async_add_executor_job(
                    firmware)
            except Exception as err:  # noqa: BLE001 - a check must not hurt
                _LOGGER.debug("Firmware check failed: %s", err)

        # Before _primed is set, so a restart mid-afternoon records everyone
        # already seen today without announcing them again.
        try:
            self._note_arrivals(clips_by_camera)
        except Exception as err:  # noqa: BLE001 - never fail a poll over this
            _LOGGER.debug("Could not check arrivals: %s", err)
        try:
            self._note_visits(clips_by_camera)
        except Exception as err:  # noqa: BLE001 - never fail a poll over this
            _LOGGER.debug("Could not check visits: %s", err)
        self._primed = True
        # Raise or clear the repair issues. Called every poll rather than only
        # on failure, because an issue that never clears is worse than none.
        try:
            from .repairs import async_check
            async_check(self.hass, self.entry.entry_id, self)
        except Exception as err:  # noqa: BLE001 - never fail a poll over this
            # Loudly the first time, quietly after. Every repair notice this
            # integration raises comes through here, so one exception silences
            # all nine -- the storage warning, the wedge, the silent camera --
            # and at debug level nobody ever learns why the notices stopped.
            # Warning on every poll would be a line every two seconds, which
            # is its own way of being unreadable, so it is said once and then
            # only again after the checks have worked in between.
            if not self._repairs_broken:
                self._repairs_broken = True
                _LOGGER.warning(
                    "Repair notices are not being updated: %s. Every notice "
                    "this integration raises comes from here, so none of them "
                    "is reliable until this is fixed", err)
            else:
                _LOGGER.debug("Repair notices still failing: %s", err)
        else:
            if self._repairs_broken:
                self._repairs_broken = False
                _LOGGER.warning("Repair notices are being updated again")
        # Run after diagnostics, so an idle probe takes precedence over backfill.
        try:
            await self._maintain_previews(now, clips_by_camera)
        except Exception:
            self._preview_scan_at = now + 300
            _LOGGER.warning("H500 preview maintenance failed", exc_info=True)
        return {"clips": clips_by_camera, "hub": self.readings}

    def _fresh(self, index: int, entries: list[dict],
               seen_map: dict[int, set[int]], window: int,
               revisions: bool = False) -> list[dict]:
        """New detections, and detections the hub has since revised.

        The hub revises an entry in place while an event unfolds: someone
        approaches and the entry is motion and a person, then they press the
        doorbell and the same entry -- same start time -- gains the doorbell
        code. Keying only on the start time dropped that second version, so a
        press that followed motion never raised a ring event at all. Polling
        every 2s made this the normal case rather than a rare one; at 20s the
        event was usually over before the first poll saw it.

        So with revisions=True the key is the start time AND what fired. A
        revision is a genuinely new fact and is announced; an unchanged entry
        is still ignored however many times it is polled.

        Downloads pass revisions=False and stay keyed on the start time alone.
        A clip carries whatever detection was attached to it, so keying those
        on the codes too would make a revised detection look like a new clip
        and start the download again.
        """
        seen = seen_map.setdefault(index, set())
        fresh = []
        for entry in entries:
            moment = start_of(entry)
            if moment is None:
                continue
            key = (moment, tuple(detection_types(entry))) if revisions else (moment,)
            if key in seen:
                continue
            seen.add(key)
            fresh.append((moment, entry))
        # Forget anything the poll window can no longer return.
        seen_map[index] = {
            k for k in seen if k[0] >= window - LOOKBACK_SECONDS}
        if fresh:
            # Set here rather than in the two callers because this is the one
            # place "new" is decided, for detections and for clips alike. It
            # is what keeps the idle backoff off while anything is going on.
            self._last_activity_at = dt_util.utcnow().timestamp()
        return [entry for _, entry in sorted(fresh, key=lambda pair: pair[0])]

    def _fire(self, index: int, entries: list[dict],
              seen_map: dict[int, set[int]], window: int) -> None:
        for entry in self._fresh(index, entries, seen_map, window,
                                 revisions=True):
            if not self._primed:
                continue
            async_dispatcher_send(
                self.hass, self.signal("event", index), event_type(entry), entry)

    @property
    def download_types(self) -> set[int]:
        """Which detections are worth the disk. An empty set means all of them.

        Read live rather than being listed in RELOAD_ON_CHANGE, deliberately.
        Nothing about the hub connection changes when this does, and a reload
        costs a fresh login to a device that wedges under repeated ones.
        """
        codes: set[int] = set()
        for value in self.entry.options.get(CONF_DOWNLOAD_TYPES) or []:
            try:
                codes.add(int(value))
            except (TypeError, ValueError):
                continue
        return codes

    def _preview_allowed(self, camera: dict, clip: dict) -> bool:
        # Follow hub storage, even if an older dashboard saved per-place exclusions.
        options = self.entry.options
        if camera.get("hub_storage_enabled") is False:
            return False
        # Mirror h500History: a matching hidden type excludes the entire clip.
        codes = set(detection_types(clip))
        if alarm := primary_type(clip):
            codes.add(alarm)
        names = {6: "person_detection", 8: "vehicle_detection", 9: "pet_detection",
                 2: "motion_detection", 19: "theft", 20: "face", 22: "unknown_face"}
        types = {names[code] for code in codes if code in names}
        if not types:
            if event_type(clip) == EVENT_RING or codes.intersection({10, 17}):
                return False
            types.add("recording")
        return types.isdisjoint(options.get("thumbnail_hidden_types", []))

    @property
    def previews_paused(self) -> bool:
        return (self.media.wedged or self.media_status in ("silent", "unreachable")
                or dt_util.utcnow().timestamp() < self._preview_rest_until
                or self.media.recheck_at is not None)

    async def _maintain_previews(self, now: int, listings: dict[int, list[dict]]) -> None:
        if not hasattr(self.client, "iter_recording") or self.previews_paused:
            return
        if (not self._preview_busy and now >= self._preview_scan_at
                and self.entry.options.get("thumbnail_auto", True) and listings):
            self._preview_scan_at = now + PREVIEW_SCAN_INTERVAL
            await self._scan_previews(listings, now, manual=False)
        self._start_preview(now)

    async def queue_missing_previews(self) -> int:
        """Explicit requests also work when automatic thumbnails are disabled."""
        listings = {i: self.clips_for(i) for i in range(len(self.cameras))}
        return await self._scan_previews(listings, int(dt_util.utcnow().timestamp()), manual=True)

    def _preview_complete(self, camera: dict, start: int) -> bool:
        """Check disk in the executor. Only require lens 2 on known dual models."""
        from .media import _has_content
        path = clip_path(self.hass, camera, start, ".jpg")
        dual = (self.entry.options.get("thumbnail_both", True)
                and camera.get("device_model") in ("C246D", "C545D"))
        return _has_content(path) and (not dual or _has_content(second_lens(path)))

    async def _scan_previews(self, listings: dict[int, list[dict]], now: int, *, manual: bool) -> int:
        options = self.entry.options
        candidates = []
        for index, clips in listings.items():
            camera = self.cameras[index]
            unique = {}
            for clip in clips:
                start, end = start_of(clip), end_of(clip)
                if (start and end and now - LOOKBACK_SECONDS <= start < end <= now - 5
                        and self._preview_allowed(camera, clip)):
                    unique[start] = max(end, unique.get(start, 0))
            # Never keep re-fetching pictures outside the retention count.
            for start in sorted(unique, reverse=True)[:options.get("thumbnail_count", PREVIEW_KEEP)]:
                key = (index, start)
                if self.downloading(*key) or key in self._download_due:
                    continue
                if not manual and (key in self._preview_pending or
                                   self._preview_retry.get(key, (0, 0))[1] > now):
                    continue
                candidates.append((index, camera, start, unique[start]))

        def missing() -> list[tuple[int, dict, int, int]]:
            return [item for item in candidates if not self._preview_complete(item[1], item[2])]

        queued = 0
        for index, camera, start, end in await self.hass.async_add_executor_job(missing):
            if index >= len(self.cameras) or self.cameras[index] != camera:
                continue
            key = (index, start)
            if key not in self._preview_pending:
                queued += 1
            if manual:
                self._manual_previews.add(key)
                self._preview_retry.pop(key, None)
            self._preview_pending[key] = max(end, self._preview_pending.get(key, 0))
        return queued

    def _queue_previews(self, index: int, clips: list[dict], now: int) -> None:
        # The periodic scan handles history. Live events are queued immediately.
        for key in list(self._preview_retry):
            if key[0] == index and key[1] < now - LOOKBACK_SECONDS:
                del self._preview_retry[key]
        known = self._preview_seen.get(index)
        starts = set()
        for clip in clips:
            start, end = start_of(clip), end_of(clip)
            if start is None or end is None or end <= start:
                continue
            starts.add(start)
            key = (index, start)
            if (not self._preview_allowed(self.cameras[index], clip)
                    or (not self.entry.options.get("thumbnail_auto", True) and key not in self._manual_previews)):
                self._preview_pending.pop(key, None)
                self._manual_previews.discard(key)
                continue
            if key in self._preview_pending or (known is not None and start not in known):
                self._preview_pending[key] = max(end, self._preview_pending.get(key, 0))
        for key in list(self._preview_pending):
            if key[0] == index and key[1] not in starts:
                self._manual_previews.discard(key)
                del self._preview_pending[key]
        self._preview_seen[index] = starts | {
            t for t in (known or ()) if t >= now - LOOKBACK_SECONDS}

    def _start_preview(self, now: int) -> None:
        # One short, low-priority request per poll for the entire hub.
        lock = getattr(self.client, "_lock", None)
        if (self._preview_busy or self.previews_paused or now < self._preview_next
                or not hasattr(self.client, "iter_recording") or (lock and lock.locked())):
            return
        for key, end in sorted(self._preview_pending.items(),
                               key=lambda pair: (pair[0] not in self._manual_previews, -pair[0][1])):
            index, start = key
            if (start < now - LOOKBACK_SECONDS or index >= len(self.cameras)
                    or self.cameras[index].get("hub_storage_enabled") is False
                    or self.downloading(index, start) or key in self._download_due):
                self._manual_previews.discard(key)
                del self._preview_pending[key]
                continue
            if now < max(end + 5, self._preview_retry.get(key, (0, 0))[1]):
                continue
            del self._preview_pending[key]
            self._preview_busy = True
            self._preview_next = now + PREVIEW_SPACING
            self.entry.async_create_background_task(
                self.hass, self._background_preview(index, self.cameras[index], start, end),
                f"{DOMAIN} thumbnail {index} {start}")
            break

    async def _background_preview(self, index: int, camera: dict, start: int, end: int) -> None:
        from .const import PREVIEW_MAX_BYTES, PREVIEW_SECONDS
        from .media import async_stream_thumbnails
        from .bridge_client import BridgePaused

        key = (index, start)
        failed = False
        manual = key in self._manual_previews
        self._manual_previews.discard(key)
        try:
            local = await async_existing_clip(self.hass, camera, start)
            if local:
                from .media import restore_frame
                changed = await restore_frame(self.hass, local)
                if self.entry.options.get("thumbnail_both", True):
                    changed = await restore_frame(self.hass, second_lens(local)) or changed
                if changed:
                    self.hass.bus.async_fire("tapo_h500_thumbnails_ready", {
                        "entry_id": self.entry.entry_id, "camera_index": index, "start_time": start})
                return

            async def cached() -> bool:
                return await self.hass.async_add_executor_job(self._preview_complete, camera, start)

            if await cached() or self.downloading(index, start):
                return
            if self.previews_paused:
                if manual:
                    self._manual_previews.add(key)
                self._preview_pending[key] = end
                return
            if end <= start:
                return
            sample = bytearray()
            async for chunk in self.client.iter_recording(
                    camera, start, min(end, start + PREVIEW_SECONDS), kind="background_preview"):
                if len(sample) < PREVIEW_MAX_BYTES:
                    sample.extend(chunk[:PREVIEW_MAX_BYTES - len(sample)])
            changed = sample and not self.downloading(index, start) and await async_stream_thumbnails(
                    self.hass, camera, start, bytes(sample), options=self.entry.options)
            if changed:
                self.hass.bus.async_fire("tapo_h500_thumbnails_ready", {
                    "entry_id": self.entry.entry_id, "camera_index": index, "start_time": start,
                })
            if not self.downloading(index, start) and (not changed or camera.get("device_model") in ("C246D", "C545D")):
                failed = not await cached()
        except BridgePaused as wait:
            now = int(dt_util.utcnow().timestamp())
            if manual:
                self._manual_previews.add(key)
            self._preview_pending[key] = end
            attempts = self._preview_retry.get(key, (0, 0))[0]
            self._preview_retry[key] = (attempts, now + wait.seconds + 1)
            if not wait.clip_only:
                self._preview_next = max(self._preview_next, now + wait.seconds + 1)
            return
        except Exception:
            failed = True
            _LOGGER.debug("Background H500 preview failed", exc_info=True)
        finally:
            self._preview_busy = False
        if failed:
            now = int(dt_util.utcnow().timestamp())
            attempts = self._preview_retry.get(key, (0, 0))[0]
            self._preview_failures += 1
            if self._preview_failures >= 2:
                self._preview_rest_until = now + 300
                self._preview_failures = 0
                _LOGGER.warning("H500 previews paused for 5 minutes after repeated failures")
            if attempts < len(PREVIEW_RETRY_DELAYS):
                if manual:
                    self._manual_previews.add(key)
                self._preview_retry[key] = (attempts + 1, now + PREVIEW_RETRY_DELAYS[attempts])
                self._preview_pending[key] = end
                return
            self._preview_retry[key] = (0, now + 6 * 3600)
        else:
            self._preview_failures = 0
            self._preview_retry.pop(key, None)

    def _download_new(self, index: int, camera: Camera,
                      clips: list[Clip], window: int) -> None:
        mode = self.entry.options.get(CONF_AUTO_DOWNLOAD, DEFAULT_AUTO_DOWNLOAD)
        wanted = self.download_types
        # The poll's own clock, recovered from the window it asked for.
        now = window + LOOKBACK_SECONDS
        options = self.entry.options
        delay = options.get(CONF_DOWNLOAD_DELAY, DEFAULT_DOWNLOAD_DELAY)
        check = options.get(CONF_CHECK_LENGTH, DEFAULT_CHECK_LENGTH)
        tolerance = options.get(CONF_LENGTH_TOLERANCE, DEFAULT_LENGTH_TOLERANCE)
        # Some listings have a zero-length duplicate before the real record.
        unique = {}
        for clip in clips:
            start, end = start_of(clip), end_of(clip)
            if start is None or end is None or end <= start:
                continue
            if start not in unique or end > end_of(unique[start]):
                unique[start] = clip
        seen = self._seen_clips.setdefault(index, set())
        failed = self._failed_clips.get(index, {})
        for old in list(failed):
            if old < window:
                del failed[old]
        for key, due in list(self._download_due.items()):
            cam, start = key
            if cam != index:
                continue
            if start < window:
                del self._download_due[key]
            elif start in unique and now >= due and not self.downloading(index, start):
                del self._download_due[key]
                if self._failed_clips.get(index, {}).get(start, 0) <= options.get(
                        CONF_DOWNLOAD_RETRIES, DEFAULT_DOWNLOAD_RETRIES):
                    seen.discard((start,))
        for key, old_end in list(self._completed_end.items()):
            cam, start = key
            if cam != index:
                continue
            if start < window:
                del self._completed_end[key]
            elif (check and start in unique and end_of(unique[start]) > old_end + tolerance
                  and not self.downloading(index, start) and key not in self._download_due):
                seen.discard((start,))
                self._completed_end[key] = end_of(unique[start])
        repair = (check and options.get(CONF_REPAIR_SHORT, DEFAULT_REPAIR_SHORT)
                  and mode in (AUTO_DOWNLOAD_ALL, AUTO_DOWNLOAD_RINGS))
        if not repair:
            self._repair_scanned.discard(index)
        elif index not in self._repair_scanned and unique:
            self._repair_scanned.add(index)
            self.entry.async_create_background_task(
                self.hass, self._repair_saved(index, camera, list(unique.values()), now),
                f"{DOMAIN} check saved clips {index}")
        for clip in self._fresh(index, list(unique.values()), self._seen_clips, window):
            if not self._primed or mode not in (AUTO_DOWNLOAD_ALL, AUTO_DOWNLOAD_RINGS):
                continue
            # Nothing chosen means no filter, which is what every installation
            # made before this existed has -- and what it keeps.
            if ((mode == AUTO_DOWNLOAD_RINGS and event_type(clip) != EVENT_RING)
                    or (wanted and not has_detection(clip, wanted))):
                # Turned away on the codes this poll attached to it, and the
                # hub revises those in place while the event unfolds (see
                # _fresh). A recent clip is un-marked and judged again on its
                # next listing -- the move the failed-download retry makes. An
                # old one is finished and stays consumed.
                start = start_of(clip)
                if now - start < DOWNLOAD_RECHECK_SECONDS:
                    self._seen_clips.get(index, set()).discard((start,))
                continue
            start = start_of(clip)
            if self.downloading(index, start) or (index, start) in self._download_due:
                continue
            # Reconsider the latest hub record on the next eligible poll.
            # Do not reserve the media session while the notification wants a preview.
            if delay and end_of(clip) + delay > now:
                self._download_due[index, start] = end_of(clip) + delay
                continue
            # Marked before the task exists, so a preview asked for in the
            # same loop turn already sees the clip as spoken for.
            self._downloading.setdefault(index, set()).add(start_of(clip))
            self.entry.async_create_background_task(
                self.hass, self._download(index, camera, clip),
                f"{DOMAIN} download {start_of(clip)}",
            )

    async def _repair_saved(self, index: int, camera: Camera, clips: list[Clip], now: int) -> None:
        """One local pass per activation, serial across cameras. Never backfill missing files."""
        from .clips import camera_slug
        if sum(camera_slug(c) == camera_slug(camera) for c in self.cameras) > 1:
            return
        async with self._repair_lock:
            for clip in sorted(clips, key=start_of, reverse=True):
                options = self.entry.options
                if not (options.get(CONF_REPAIR_SHORT) and options.get(
                        CONF_CHECK_LENGTH, DEFAULT_CHECK_LENGTH)):
                    return
                mode = options.get(CONF_AUTO_DOWNLOAD, DEFAULT_AUTO_DOWNLOAD)
                if mode not in (AUTO_DOWNLOAD_ALL, AUTO_DOWNLOAD_RINGS):
                    return
                start = start_of(clip)
                if ((index, start) in self._download_due or (index, start) in self._completed_end
                        or start < now - LOOKBACK_SECONDS or self.downloading(index, start)
                        or end_of(clip) + options.get(CONF_DOWNLOAD_DELAY, DEFAULT_DOWNLOAD_DELAY) > now
                        or (mode == AUTO_DOWNLOAD_RINGS and event_type(clip) != EVENT_RING)
                        or (self.download_types and not has_detection(clip, self.download_types))):
                    continue
                stored = await async_existing_clip(self.hass, camera, start)
                if stored is None or self.downloading(index, start):
                    continue
                await self._download(index, camera, clip, repair=True)

    def note_empty_download(self) -> None:
        self.media.note_empty()

    def note_served_download(self) -> None:
        if self.media.note_served():
            self._preview_scan_at = 0
            # Every clip during the outage burned its one frame-fetch
            # attempt on an empty answer. Clearing the marks lets the camera
            # picture repair itself at the next look instead of staying stale
            # until the next event. Only on recovery: a routine download
            # clearing them would invite a redundant refetch per clip.
            self._frame_attempts.clear()
            self._retry_failed_clips()

    def _remember_failed_clip(self, index: int, start_time: int) -> None:
        """Apply bounded backoff without holding the hub or creating sleeping tasks."""
        attempts = self._failed_clips.setdefault(index, {})
        attempts[start_time] = attempts.get(start_time, 0) + 1
        retries = self.entry.options.get(CONF_DOWNLOAD_RETRIES, DEFAULT_DOWNLOAD_RETRIES)
        count = attempts[start_time]
        if count > retries:
            self._download_due.pop((index, start_time), None)
        else:
            wait = 30 * 2 ** (count - 1)
            self._download_due[index, start_time] = dt_util.utcnow().timestamp() + wait
            _LOGGER.info("Clip %s: retry %s/%s in %ss", start_time, count, retries, wait)

    def _retry_failed_clips(self) -> None:
        """A confirmed hub recovery can release pending retries early, within budget."""
        for index, attempts in self._failed_clips.items():
            seen = self._seen_clips.get(index)
            if not seen:
                continue
            for start_time, count in attempts.items():
                if count <= self.entry.options.get(CONF_DOWNLOAD_RETRIES, DEFAULT_DOWNLOAD_RETRIES):
                    self._download_due.pop((index, start_time), None)
                    seen.discard((start_time,))

    def note_media_status(self, status: str) -> None:
        """Record the sentinel's verdict, noticing recovery on the way."""
        if status == "wedged" and self.media_status != "wedged":
            now = time.monotonic()
            recent = [(round(now - at), kind, outcome, end)
                      for at, kind, outcome, end in getattr(self.client, "recent_media", ())]
            _LOGGER.warning("H500 media port closed without reply. Recent sessions "
                            "(seconds ago, type, outcome, end): %s", recent)
        if status == "healthy" and self.media_status in ("silent", "unreachable"):
            self._preview_scan_at = 0
        if self.media.note_status(status):
            self._preview_scan_at = 0
            self._frame_attempts.clear()

    # Everything below reads through `self.media`. Kept on the coordinator
    # because entities, repairs and diagnostics all hold a coordinator and
    # nothing else, and a rename here would be a rename in nine files.
    @property
    def media_status(self) -> str | None:
        return self.media.status

    @property
    def media_wedged(self) -> bool:
        return self.media.wedged

    @property
    def media_serving_empty(self) -> bool:
        return self.media.serving_empty

    @property
    def wedges(self) -> list[dict]:
        return self.media.wedges

    @property
    def healthy_seconds(self) -> float:
        return self.media.healthy_seconds

    @property
    def longest_healthy_seconds(self) -> float:
        return self.media.longest_healthy_seconds

    def wedges_since(self, seconds: float) -> int:
        return self.media.wedges_since(seconds)

    def note_recovery_attempt(self, what: str) -> None:
        self.media.note_attempt(what)

    def note_restarting(self) -> None:
        self.media.note_restarting()

    def recovery_log(self, limit: int = 10) -> list[dict]:
        return self.media.recovery_log(limit)

    async def _deep_media_check(self, camera: Camera, start: int,
                                end: int) -> None:
        """Two bounded seconds of the newest clip, as evidence.

        Bytes are the all-clear -- recovery gets noticed without waiting
        for a download. An empty answer could be one freak clip, so it is
        confirmed with a second fetch moments later rather than a second
        quiet hour later; two empties flag the state exactly as two empty
        downloads do. An error is inconclusive: the wedge has its own
        detector, and a hub mid-reboot must not be miscounted.
        """
        for attempt in range(2):
            received = 0
            try:
                async for chunk in self.client.iter_recording(
                        camera, start, min(end, start + 2),
                        kind="healthcheck"):
                    received += len(chunk)
            except Exception as err:  # noqa: BLE001 - inconclusive by design
                _LOGGER.debug("Media health fetch inconclusive: %s", err)
                return
            if received:
                self.note_served_download()
                return
            self.note_empty_download()
            if self.media_serving_empty:
                return
            await asyncio.sleep(EMPTY_CONFIRM_DELAY)

    @property
    def auto_restart_broken(self) -> bool:
        """An automatic restart failed to cure the failure it fired for."""
        return self.media.restart_broken


    def _note_download_failure(self, index: int, start: int) -> None:
        self._download_failures[index] = self._download_failures.get(index, 0) + 1
        self._failure_starts.setdefault(index, set()).add(start)

    def unique_failed_clips(self, threshold: int) -> int:
        """Count each camera/start pair once in the current failure streaks."""
        return sum(len(self._failure_starts.get(index, ()))
                   for index, attempts in self._download_failures.items()
                   if attempts >= threshold)

    @property
    def download_failures(self) -> dict[str, int]:
        """Camera name -> consecutive failed automatic downloads."""
        found = {}
        for index, count in self._download_failures.items():
            if count <= 0:
                continue
            name = (self.cameras[index].get("alias")
                    if index < len(self.cameras) else None)
            key = name or f"Camera {index}"
            if key in found:
                key = f"{key} ({index})"
            found[key] = count
        return found

    def _protected(self, index: int) -> set[int]:
        """Clip start times retention must leave alone, however old they get.

        Two classes, each with its own count, because they are the two people
        actually go back for: somebody at the door, and somebody there at all.
        A single retention number let a busy afternoon of motion evict the
        press that was the whole reason for keeping anything.

        Nine detection codes exist and only these two get a number. The rest
        would be seven more boxes on a form saying the same thing -- motion is
        a cat, vehicles are the road, and the face codes never fire without
        the person code beside them.
        """
        options = self.entry.options
        clips = self.clips_for(index)
        return newest_matching(
            clips, lambda clip: event_type(clip) == EVENT_RING,
            options.get(CONF_KEEP_RINGS, DEFAULT_KEEP_RINGS),
        ) | newest_matching(
            clips, lambda clip: has_detection(clip, PERSON_CODES),
            options.get(CONF_KEEP_PERSON, DEFAULT_KEEP_PERSON),
        )

    def downloading(self, index: int, start_time: int) -> bool:
        """Whether this clip is queued for download or being downloaded."""
        return start_time in self._downloading.get(index, ())

    def download_progress(self, index: int, start_time: int,
                          end_time: int) -> Callable[[str, int, float], None]:
        """A reporter that publishes one download's progress on the bus.

        One shape for a manual download and an automatic one, so a card
        draws the same bar for both: the entry, camera index and clip start
        it already has, to match its own row; the stage; bytes so far;
        seconds of video received; and a percentage of the clip's indexed
        length -- the hub never says how big a clip is, so bytes cannot be
        turned into one, but the stream's own clock can. Nothing in it
        names the hub, the camera or a file.
        """
        duration = max(0, end_time - start_time)

        def report(stage: str, received: int, seconds: float) -> None:
            if stage in ("converting", "done"):
                percent: int | None = 100
            elif stage == "failed" or not duration:
                percent = None
            else:
                percent = min(100, int(round(100 * seconds / duration)))
            self.hass.bus.async_fire(EVENT_DOWNLOAD_PROGRESS, {
                "entry_id": self.entry.entry_id,
                "camera_index": index,
                "start_time": start_time,
                "duration": duration,
                "stage": stage,
                "bytes": received,
                "seconds": round(seconds, 1),
                "percent": percent,
            })
        return report

    async def _download(self, index: int, camera: Camera,
                        clip: Clip, repair: bool = False) -> None:
        start_time = start_of(clip)
        # Marked here as well as where the task is spawned -- idempotent,
        # and it covers a direct call. Unmarked however it ends: a failed
        # download is unmarked too, so a preview can step in for the frame
        # the download never wrote.
        if start_time is not None:
            self._downloading.setdefault(index, set()).add(start_time)
        try:
            await self._download_clip(index, camera, clip, repair)
        finally:
            self._downloading.get(index, set()).discard(start_time)

    async def _download_clip(self, index: int, camera: Camera,
                             clip: Clip, repair: bool = False) -> None:
        start_time = start_of(clip)
        end_time = end_of(clip)
        if start_time is None or end_time is None or end_time <= start_time:
            return
        options = self.entry.options
        check = options.get(CONF_CHECK_LENGTH, DEFAULT_CHECK_LENGTH)
        tolerance = options.get(CONF_LENGTH_TOLERANCE, DEFAULT_LENGTH_TOLERANCE)
        verify = options.get(CONF_VERIFY_AUTO_DOWNLOADS, DEFAULT_VERIFY_AUTO_DOWNLOADS)
        convert = options.get(CONF_CONVERT_MP4, DEFAULT_CONVERT_MP4)
        stored = await async_existing_clip(self.hass, camera, start_time)
        if repair and stored is None:
            return
        if stored is not None:
            from .clips import camera_slug
            if sum(camera_slug(c) == camera_slug(camera) for c in self.cameras) > 1:
                return
            if not check or not (repair or options.get(CONF_REPAIR_SHORT)
                                 or (index, start_time) in self._completed_end):
                return
            if stored.suffix != (".mp4" if convert else ".ts"):
                return
            try:
                await async_check_length(self.hass, stored, end_time - start_time, "saved clip", tolerance)
                if convert and await self.hass.async_add_executor_job(second_lens(stored).exists):
                    await async_check_length(self.hass, second_lens(stored), end_time - start_time, "saved lens 2", tolerance)
                return
            except ShortRecordingError as err:
                _LOGGER.warning("Replacing short clip %s only after verification: %s", start_time, err)
            except HomeAssistantError as err:
                _LOGGER.warning("Keeping unreadable clip %s: %s", start_time, err)
                return
        report = self.download_progress(index, start_time, end_time)
        try:
            result = await async_download_clip(
                self.hass, self.client, camera, start_time, end_time,
                convert=convert, check_length=check, verify_before_save=verify,
                tolerance=tolerance, automatic=True,
                detected=detection_types(clip), faces=face_ids(clip),
                progress=report,
            )
        except EmptyRecordingError as err:
            _LOGGER.warning("Automatic download of clip %s failed: %s",
                            start_time, err)
            report("failed", 0, 0.0)
            self._note_download_failure(index, start_time)
            self._remember_failed_clip(index, start_time)
            self.note_empty_download()
            return
        except HomeAssistantError as err:
            from .bridge_client import BridgePaused
            if isinstance(err.__cause__, BridgePaused):
                self._download_due[index, start_time] = dt_util.utcnow().timestamp() + err.__cause__.seconds
                return
            _LOGGER.warning("Automatic download of clip %s failed: %s",
                            start_time, err)
            report("failed", 0, 0.0)
            self._note_download_failure(index, start_time)
            self._remember_failed_clip(index, start_time)
            return
        self._completed_end[index, start_time] = end_time
        self._download_due.pop((index, start_time), None)
        _LOGGER.debug("Downloaded %s (%s bytes)", result["path"], result["bytes"])
        # Legacy download providers may not have verified the temporary files.
        stored = (await async_existing_clip(self.hass, camera, start_time)
                  if verify and not result.get("verified_before_save") else None)
        if stored is not None and not await async_verify(self.hass, stored):
            _LOGGER.warning(
                "Downloaded clip %s does not decode; removing it so it can be "
                "fetched again while the hub still has it", stored.name)
            await self.hass.async_add_executor_job(stored.unlink, True)
            # And its second lens, if it has one: written from the same
            # download, it would otherwise outlive the clip it belongs to.
            await self.hass.async_add_executor_job(
                second_lens(stored).unlink, True)
            self._remember_failed_clip(index, start_time)
            report("failed", 0, 0.0)
            if (index, start_time) in self._download_due:
                self._seen_clips.get(index, set()).discard((start_time,))
            # Bytes arrived and did not decode: still a pipeline failing.
            self._note_download_failure(index, start_time)
            return
        report("done", result["bytes"], float(end_time - start_time))
        self._download_failures.pop(index, None)
        self._failure_starts.pop(index, None)
        self._failed_clips.get(index, {}).pop(start_time, None)
        self.note_served_download()
        # Only automatic downloads are pruned. A manual download is a
        # deliberate choice and is left alone.
        keep = self.entry.options.get(CONF_KEEP_DOWNLOADS, DEFAULT_KEEP_DOWNLOADS)
        for removed in await async_prune(self.hass, camera, keep,
                                         self._protected(index)):
            _LOGGER.debug("Pruned %s to keep the newest %s", removed, keep)
        async_dispatcher_send(self.hass, self.signal("image", index))
