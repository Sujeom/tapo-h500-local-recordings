"""Local H500 media only. Never accept paths or contact the recorder."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from collections.abc import Callable

if TYPE_CHECKING:
    from .coordinator import H500Coordinator
    from homeassistant.core import HomeAssistant, ServiceCall
    from homeassistant.config_entries import ConfigEntry

import hashlib
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)
LIMIT = "storage_limit_gb"
GB = 1_000_000_000
FILE = re.compile(r"(\d{6}b?(?:_ch\d+(?:-\d+)*)?)(?:\.lens2)?\.(?:mp4|ts|jpg|origin|json)")
VIDEO = {".mp4", ".ts"}


FOLDER_HISTORY = "camera_folder_history"


def _identity(camera: dict) -> str | None:
    device = camera.get("device_id")
    return hashlib.sha256(device.encode()).hexdigest() if isinstance(device, str) and device else None


def remember_names(hass: HomeAssistant, entry: ConfigEntry, cameras: list[dict]) -> None:
    """Persist the last observed name by device across HA restarts, not by list index."""
    from .clips import camera_slug

    history = entry.options.get(FOLDER_HISTORY, {})
    latest = dict(history.get("latest", {}))
    previous = dict(history.get("previous", {}))
    folders = [camera_slug(c) for c in cameras]
    ids = [_identity(c) for c in cameras]
    for camera, folder, key in zip(cameras, folders, ids):
        if not key or ids.count(key) != 1 or not camera.get("alias"):
            continue
        old = latest.get(key)
        if old and old["folder"] != folder and old["active"]:
            previous[old["folder"]] = {**old, "key": key}
        latest[key] = dict(folder=folder, name=camera["alias"],
                           active=camera.get("hub_storage_enabled") is not False,
                           shared=folders.count(folder) > 1 or bool(
                               old and old["folder"] == folder and old["shared"]))
    # A name denotes a location. Replacements and swaps keep the existing
    # location archive, even if both devices changed aliases in the same poll.
    for camera, folder in zip(cameras, folders):
        if camera.get("hub_storage_enabled") is not False:
            previous.pop(folder, None)
    updated = {"latest": latest, "previous": previous}
    if latest and updated != history:
        hass.config_entries.async_update_entry(entry, options={**entry.options, FOLDER_HISTORY: updated})


def rename_candidates(entry: ConfigEntry, cameras: list[dict], active: set[str], shared: set[str]) -> dict:
    from .clips import camera_slug

    changes = {}
    for folder, old in entry.options.get(FOLDER_HISTORY, {}).get("previous", {}).items():
        matches = [c for c in cameras if _identity(c) == old["key"]]
        if len(matches) != 1 or folder in active:
            continue
        camera = matches[0]
        target = camera_slug(camera)
        if target not in active or target in shared or not camera.get("alias"):
            continue
        change_id = hashlib.sha256(repr((old["key"], folder, target)).encode()).hexdigest()
        if old.get("kept") != change_id:
            changes[folder] = dict(id=change_id, old_name=old["name"], new_name=camera["alias"],
                                   destination=target, shared=old["shared"] or any(
                                       camera_slug(c) == folder for c in cameras))
    return changes


@dataclass
class Group:
    folder: str
    start: int
    files: dict
    source: str
    protected: bool
    unsafe: bool = False

    def bytes_for(self, suffixes: set[str]) -> int:
        return sum(size for path, (size, _) in self.files.items() if path.suffix in suffixes)

    @property
    def video(self) -> bool:
        return any(p.suffix in VIDEO for p in self.files)

    @property
    def size(self) -> int:
        return self.bytes_for(VIDEO | {".jpg"})


def _regular(path: Path) -> tuple[int, int] | None:
    if path.is_symlink() or not path.is_file():
        return None
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def _scan(root: Path, cameras: dict[str, set[int]], start_from_path: Callable[[Path], int | None]) -> list[Group]:
    if root.is_symlink():
        raise HomeAssistantError("Invalid media directory")
    if not root.is_dir():
        return []
    groups = []
    for folder in sorted(root.iterdir()):
        if folder.is_symlink() or not folder.is_dir():
            continue
        for day in sorted(folder.iterdir()):
            if (not re.fullmatch(r"\d{4}-\d\d-\d\d", day.name)
                    or day.is_symlink() or not day.is_dir()):
                continue
            buckets = {}
            unsafe = set()
            for path in sorted(day.iterdir()):
                match = FILE.fullmatch(path.name)
                if not match:
                    continue
                key = match[1]
                identity = _regular(path)
                if identity is None:
                    unsafe.add(key)
                else:
                    buckets.setdefault(key, {})[path] = identity
            for key, files in buckets.items():
                if not any(p.suffix in VIDEO | {".jpg"} for p in files):
                    continue
                start = start_from_path(day / (key + ".mp4"))
                marker = day / (key + ".origin")
                origin = "legacy"
                if marker in files:
                    origin = "manual"
                    if files[marker][0] == 4 and marker.read_bytes() == b"auto":
                        origin = "auto"
                invalid = (key in unsafe or not start or "_ch" in key
                           or not re.fullmatch(r"[a-z0-9_-]{1,60}", folder.name))
                locked = invalid or folder.name not in cameras or start in cameras[folder.name]
                groups.append(Group(folder.name, start or 0, files, origin, locked, invalid))
    return sorted(groups, key=lambda g: (g.start, g.folder))


def summary(groups: list[Group]) -> dict:
    linked = sum(p.suffix == ".jpg" for g in groups if g.video for p in g.files)
    standalone = sum(p.suffix == ".jpg" for g in groups if not g.video for p in g.files)
    auto = sum(g.size for g in groups if g.video and g.source == "auto")
    manual = sum(g.size for g in groups if g.video and g.source == "manual")
    legacy = sum(g.size for g in groups if g.video and g.source == "legacy")
    protected = sum(g.size for g in groups if g.protected or g.source == "manual")
    missing = sum(1 for g in groups if g.video and not any(p.suffix == ".jpg" for p in g.files))
    return dict(bytes=sum(g.size for g in groups), auto_bytes=auto, manual_bytes=manual,
                legacy_bytes=legacy, protected_bytes=protected, missing_images=missing,
                video_bytes=sum(g.bytes_for(VIDEO) for g in groups),
                images=linked + standalone, linked_images=linked, standalone_images=standalone,
                standalone_bytes=sum(g.size for g in groups if not g.video),
                videos=sum(p.suffix in VIDEO for g in groups for p in g.files),
                clips=sum(g.video for g in groups))


def camera_selection(groups: list[Group], options: dict, now: int) -> list[Group]:
    """Select one camera, never accepting paths or expanding to other folders."""
    folder, scope = options.get("folder"), options["camera_scope"]
    if not folder or scope not in ("images", "videos", "both", "standalone"):
        raise HomeAssistantError("Välj en kamera och filtyp.")
    selected = []
    for group in groups:
        if options.get("days") and group.start >= now - options["days"] * 86400:
            continue
        if group.folder != folder or group.protected or not group.size:
            continue
        if not options.get("include_saved") and (group.source == "manual" or
                (group.video and group.source != "auto")):
            continue
        if max(mtime for _, mtime in group.files.values()) / 1e9 > now - 300:
            continue
        if (scope == "standalone" and group.video) or (scope == "videos" and not group.video):
            continue
        # Origin and detection metadata belong to the video. A JPEG-only
        # operation must never remove them or either video track.
        files = {path: identity for path, identity in group.files.items()
                 if (scope != "videos" if path.suffix == ".jpg"
                     else group.video and scope in ("videos", "both"))}
        if files:
            selected.append(Group(folder, group.start, files, group.source, False))
    return selected


def select(groups: list[Group], options: dict, now: int, cap: int=0) -> list[Group]:
    excess = sum(g.size for g in groups) - cap
    selected = []
    for g in groups:
        if cap and excess <= 0:
            break
        if "preview_start" in options and (g.video or not options.get("folder")
                or g.start != options["preview_start"]):
            continue
        if g.protected or g.source == "manual" or not g.size:
            continue
        if g.video and g.source != "auto" and (cap or not options.get("legacy")):
            continue
        # Avoid fresh files even when a delayed download has an old start time.
        if max(mtime for _, mtime in g.files.values()) / 1e9 > now - 300:
            continue
        if cap:
            if not g.video:
                continue
        elif (options.get("folder") not in (None, "", g.folder)
              or ("preview_start" not in options and g.start >= now - options["days"] * 86400)
              or not options.get("videos" if g.video else "previews")):
            continue
        if "preview_start" in options:
            images = {p: info for p, info in g.files.items() if p.suffix == ".jpg"}
            g = Group(g.folder, g.start, images, g.source, g.protected)
        selected.append(g)
        excess -= g.size
    return selected


def fingerprint(groups: list[Group]) -> str:
    digest = hashlib.sha256()
    for g in groups:
        for path, identity in g.files.items():
            digest.update(repr((str(path), identity)).encode())
    return digest.hexdigest()


def _remove(groups: list[Group], root: Path) -> dict:
    removed = failures = 0
    for g in groups:
        try:
            if any(not p.resolve().is_relative_to(root) or _regular(p) != identity
                   for p, identity in g.files.items()):
                failures += 1
                continue
            for p in sorted(g.files, key=lambda p: p.suffix not in VIDEO):
                p.unlink()
                if p.suffix in VIDEO | {".jpg"}:
                    removed += g.files[p][0]
        except OSError:
            failures += 1
    return {"removed_bytes": removed, "failed": failures}


def _vacant(root: Path, group: Group, destination: str) -> bool:
    sample = next(iter(group.files))
    folder = root / destination
    day = folder / sample.parent.name
    prefix = sample.name.split(".")[0] + "."
    return (not folder.is_symlink() and not day.is_symlink()
            and (not day.exists() or (day.is_dir() and not any(day.glob(prefix + "*")))))


def _orphan_selection(root: Path, groups: list[Group], cameras: dict[str, set[int]], options: dict) -> list[Group]:
    folder, target = options.get("folder"), options.get("destination")
    action, bulk = options["orphan_action"], options.get("all_orphans", False)
    if (not cameras or bool(folder) == bulk or folder in cameras
            or (action == "move" and (bulk or target not in cameras
                or not re.fullmatch(r"[a-z0-9_-]{1,60}", target)))
            or (action == "delete" and target) or action not in ("move", "delete")):
        raise HomeAssistantError("Kontrollera kameramapp och mål.")
    cutoff = time.time() - 300
    return [g for g in groups if g.folder not in cameras and (bulk or g.folder == folder)
            and not g.unsafe and all(t / 1e9 <= cutoff for _, t in g.files.values())
            and (not target or (g.start not in cameras[target] and _vacant(root, g, target)))]


def _move(root: Path, groups: list[Group], destination: str) -> dict:
    """Link the entire event without overwriting anything before releasing originals."""
    moved = failed = 0
    for group in groups:
        links = []
        try:
            day = root / destination / next(iter(group.files)).parent.name
            if not _vacant(root, group, destination):
                raise FileExistsError
            day.mkdir(parents=True, exist_ok=True)
            for path, identity in group.files.items():
                target = day / path.name
                if (day.resolve() != day or path.resolve() != path or _regular(path) != identity):
                    raise OSError
                os.link(path, target, follow_symlinks=False)
                links.append(target)
        except OSError:
            for path in links:
                path.unlink(missing_ok=True)
            failed += 1
            continue
        result = _remove([group], root)
        moved += result["removed_bytes"]
        failed += result["failed"]
    return {"moved_bytes": moved, "failed": failed}


def _process(root: Path, cameras: dict[str, set[int]], names: dict[str, str], options: dict, limit: int | float, start_from_path: Callable[[Path], int | None],
             restricted: set[str] | None=None, shared: set[str] | None=None, pending: tuple | list=()) -> dict:
    restricted = restricted or set()
    shared = shared or set()

    groups = _scan(root, cameras, start_from_path)
    mode = options["mode"]
    # Shared folders are selected as a unit only during manual cleanup.
    for group in groups:
        if group.folder in restricted or (mode == "automatic" and group.folder in shared):
            group.protected = True
    result = {}
    if mode in ("preview", "clean", "automatic"):
        cap = limit * GB if mode == "automatic" else 0
        if mode == "automatic" and not cap:
            return {}
        action = options.get("orphan_action") if mode != "automatic" else None
        if action:
            sources = cameras
            if options.get("all_orphans"):
                sources = {**cameras, **dict.fromkeys(pending)}
            if options.get("rename_id"):
                # run() validates the ID and destination. A Wi-Fi-only device
                # may still reference the former folder, even after a rename.
                source = options["folder"]
                sources = {k: v for k, v in cameras.items() if k != source}
            chosen = _orphan_selection(root, groups, sources, options)
            if options.get("rename_id"):
                chosen = [g for g in chosen if g.start not in cameras.get(source, set())]
        elif mode in ("preview", "clean") and "camera_scope" in options:
            if options.get("folder") not in cameras or "preview_start" in options:
                raise HomeAssistantError("Välj exakt en aktiv kamera.")
            chosen = camera_selection(groups, options, time.time())
        else:
            chosen = select(groups, options, time.time(), cap)
        token = fingerprint(chosen)
        shared_selection = any(g.folder in shared for g in chosen)
        if shared_selection:
            token = hashlib.sha256(("shared:" + token).encode()).hexdigest()
        if action:
            scope = (action, options.get("folder"), options.get("all_orphans"),
                     options.get("destination"), options.get("rename_id"), token)
            token = hashlib.sha256(repr(scope).encode()).hexdigest()
        if mode == "preview":
            result["preview"] = {**summary(chosen), "token": token, "shared_storage": shared_selection}
        else:
            if mode == "clean" and (not chosen or token != options.get("token")):
                raise HomeAssistantError("Urvalet har ändrats. Granska igen.")
            result.update(_move(root, chosen, options["destination"]) if action == "move"
                          else _remove(chosen, root))
            if chosen:
                _LOGGER.info("H500 local cleanup (%s): %s", mode, result)
                groups = _scan(root, cameras, start_from_path)
    if mode != "automatic":
        gallery = []
        for g in reversed(groups):
            if g.video or not g.start or g.folder not in cameras:
                continue
            images = [p.relative_to(root).as_posix() for p in g.files
                      if p.suffix == ".jpg" and p.resolve().is_relative_to(root)]
            if images:
                gallery.append(dict(folder=g.folder, start=g.start, images=images,
                                    size=g.size, protected=g.protected or g.source == "manual"
                                    or g.folder in restricted))
        result["thumbnails"] = gallery
    rows, orphans = [], []
    for folder in sorted({g.folder for g in groups}):
        items = [g for g in groups if g.folder == folder]
        if folder in cameras:
            rows.append(dict(folder=folder, name=names.get(folder, folder), camera_cleanup=folder not in restricted,
                             shared_storage=folder in shared, storage_locked=folder in restricted,
                             **summary(items)))
        else:
            samples = []
            for group in reversed(items):
                if group.unsafe:
                    continue
                for path in group.files:
                    if path.suffix in VIDEO | {".jpg"} and path.resolve() == path:
                        samples.append(path.relative_to(root).as_posix())
                if len(samples) >= 6:
                    break
            orphans.append(dict(folder=folder, samples=samples, **summary(items)))
    result["orphans"] = orphans
    result["eligible_bytes"] = sum(g.size for g in groups if g.video and g.source == "auto"
        and not g.protected and g.folder not in restricted and g.folder not in shared
        and all(t / 1e9 <= time.time()-300 for _, t in g.files.values()))
    return dict(**summary(groups), folders=sorted(rows, key=lambda r: -r["bytes"]),
                limit=limit, camera_period=True, **result)


def _missing_videos(root: Path, cameras: dict[str, set[int]], start_from_path: Callable[[Path], int | None]) -> list[Path]:
    missing = []
    for group in _scan(root, cameras, start_from_path):
        if group.protected or not group.video:
            continue
        for path in group.files:
            if path.suffix in VIDEO and not path.with_suffix(".jpg").exists():
                missing.append(path)
    return missing


async def _restore_frames(hass: HomeAssistant, videos: list[Path], progress: dict) -> None:
    from .media import restore_frame
    try:
        for path in videos:
            try:
                if await restore_frame(hass, path):
                    progress["created"] += 1
            except Exception:
                _LOGGER.warning("Could not restore a local thumbnail", exc_info=True)
            progress["remaining"] -= 1
    finally:
        progress["running"] = False


def _policy(entry: ConfigEntry, coord: H500Coordinator) -> dict:
    from .clips import camera_slug
    from .const import DEFAULT_AUTO_DOWNLOAD, DEFAULT_CONVERT_MP4, PREVIEW_KEEP

    options = entry.options
    settings = dict(auto_download=options.get("auto_download", DEFAULT_AUTO_DOWNLOAD),
                    convert_mp4=options.get("convert_mp4", DEFAULT_CONVERT_MP4),
                    thumbnail_auto=options.get("thumbnail_auto", True),
                    thumbnail_both=options.get("thumbnail_both", True),
                    thumbnail_days=options.get("thumbnail_days", 0),
                    thumbnail_count=options.get("thumbnail_count", PREVIEW_KEEP),
                    thumbnail_excluded=options.get("thumbnail_excluded", []),
                    thumbnail_hidden_types=options.get("thumbnail_hidden_types", []))
    places = {camera_slug(c): c.get("alias") or camera_slug(c) for c in coord.cameras
              if c.get("hub_storage_enabled") is not False}
    return dict(settings=settings, places=places, limit=options.get(LIMIT, 0),
                keep=options.get("keep_downloads", 0), types=options.get("download_types", []),
                pending=len(getattr(coord, "_preview_pending", {})))


def _configure(hass: HomeAssistant, entry: ConfigEntry, coord: H500Coordinator, data: dict) -> dict:
    current = _policy(entry, coord)
    values = data.get("settings", {})
    if not isinstance(values, dict) or set(values) != set(current["settings"]):
        raise HomeAssistantError("Ofullständiga H500-inställningar.")
    if data.get("previous") != current["settings"]:
        raise HomeAssistantError("Inställningarna har ändrats. Hämta på nytt.")
    excluded = values["thumbnail_excluded"]
    types = values["thumbnail_hidden_types"]
    if (values["auto_download"] not in ("all", "off", "rings")
            or any(type(values[k]) is not bool for k in ("thumbnail_auto", "thumbnail_both", "convert_mp4"))
            or type(values["thumbnail_count"]) is not int or values["thumbnail_count"] not in (100, 200, 500, 1000)
            or type(values["thumbnail_days"]) is not int or values["thumbnail_days"] not in (0, 7, 14, 30, 60, 90)
            or not isinstance(excluded, list) or not all(isinstance(k, str) for k in excluded)
            or set(excluded) - set(current["places"]) - set(current["settings"]["thumbnail_excluded"])
            or not isinstance(types, list) or any(k not in (
                "person_detection", "vehicle_detection", "pet_detection", "motion_detection",
                "theft", "face", "unknown_face", "recording") for k in types)):
        raise HomeAssistantError("Ogiltiga H500-inställningar.")
    hass.config_entries.async_update_entry(entry, options={**entry.options, **values})
    return _policy(entry, coord)


async def run(hass: HomeAssistant, options: dict) -> dict:
    from .clips import camera_slug
    from .const import DOMAIN
    from .media import media_root, MEDIA_DIR, _start_from_path, sign

    # All hubs share the same namespace on disk. Never guess ownership.
    lock = hass.data.setdefault("tapo_h500_storage_lock", asyncio.Lock())
    async with lock:
        entries = hass.config_entries.async_entries(DOMAIN)
        if len(entries) != 1 or not (coord := getattr(entries[0], "runtime_data", None)):
            raise HomeAssistantError("Kräver en aktiv H500-hubb utan delad lagring.")
        entry = entries[0]
        if options["mode"] == "settings":
            return _policy(entry, coord)
        if options["mode"] == "configure":
            return _configure(hass, entry, coord, options)
        if options["mode"] == "generate":
            queued = await coord.queue_missing_previews()
            return dict(**_policy(entry, coord), queued=queued)
        cameras, names, active, shared = {}, {}, set(), set()
        for index, camera in enumerate(coord.cameras):
            slug = camera_slug(camera)
            if slug in cameras:
                shared.add(slug)
            names[slug] = camera.get("alias") or slug
            protected = cameras.setdefault(slug, set())
            protected.update(coord._downloading.get(index, ()))
            if camera.get("hub_storage_enabled") is not False:
                active.add(slug)
            if not (options.get("camera_scope") and options.get("include_saved")):
                protected.update(coord._protected(index))
        # Never classify a disabled camera's archive as an orphan.
        restricted = cameras.keys() - active
        if options.get("destination") in restricted | shared:
            raise HomeAssistantError("Välj en unik aktiv kameramapp för flytt.")
        if options.get("camera_scope") and options.get("folder") in restricted:
            raise HomeAssistantError("Mappen saknar en aktiv lagringskamera.")
        if options["mode"] == "restore_images":
            progress = getattr(coord, "frame_progress", {})
            if not progress.get("running"):
                files = await hass.async_add_executor_job(_missing_videos, media_root(hass) / MEDIA_DIR,
                    {k:v for k,v in cameras.items() if k in active}, _start_from_path)
                coord.frame_progress = dict(running=True, remaining=len(files), created=0)
                entry.async_create_background_task(hass, _restore_frames(hass, files, coord.frame_progress),
                                                   "H500 local thumbnails")
        changes = rename_candidates(entry, coord.cameras, active, shared)
        if "rename_id" in options:
            folder = options.get("folder")
            change = changes.get(folder)
            if (not change or change["id"] != options["rename_id"]
                    or options.get("destination") != change["destination"]):
                raise HomeAssistantError("Kamerans namn har ändrats. Uppdatera lagringen.")
            if options["mode"] == "keep":
                history = entry.options[FOLDER_HISTORY]
                previous = dict(history["previous"])
                previous[folder] = {**previous[folder], "kept": change["id"]}
                hass.config_entries.async_update_entry(entry, options={**entry.options,
                    FOLDER_HISTORY: {**history, "previous": previous}})
                del changes[folder]
        if options["mode"] in ("clean", "preview") and options.get("orphan_action"):
            if options.get("folder") in changes and not options.get("rename_id"):
                raise HomeAssistantError("Granska kamerans namnbyte först.")
        limit = entry.options.get(LIMIT, 0)
        if options["mode"] == "limit":
            limit = options.get("limit")
            if limit not in (0, 5, 10, 20):
                raise HomeAssistantError("Invalid storage limit")
        result = await hass.async_add_executor_job(
            _process, media_root(hass) / MEDIA_DIR, cameras, names, options, limit, _start_from_path,
            restricted, shared, tuple(changes))
        if options["mode"] == "automatic":
            return result
        result["frame_progress"] = getattr(coord, "frame_progress", None)
        for row in result["folders"] + result["orphans"]:
            if row["folder"] in changes:
                row["rename"] = changes[row["folder"]]
        result["targets"] = [dict(folder=k, name=v) for k, v in names.items() if k not in restricted and k not in shared]
        for row in result.get("orphans", []):
            row["samples"] = [sign(hass, f"/media/local/{MEDIA_DIR}/{path}") for path in row["samples"]]
        for group in result.get("thumbnails", []):
            group["images"] = [sign(hass, f"/media/local/{MEDIA_DIR}/{path}")
                               for path in group["images"]]
        if options["mode"] == "limit":
            hass.config_entries.async_update_entry(entry, options={**entry.options, LIMIT: limit})
        return result


async def handle(hass: HomeAssistant, call: ServiceCall) -> dict:
    user = await hass.auth.async_get_user(call.context.user_id) if call.context.user_id else None
    if not user or not user.is_admin:
        raise HomeAssistantError("Endast administratörer kan hantera kameralagring.")
    data = call.data
    if data["mode"] == "restore_images" and set(data) == {"mode"}:
        return await run(hass, data)
    if data["mode"] in ("settings", "configure", "generate"):
        fields = {"mode", "settings", "previous"} if data["mode"] == "configure" else {"mode"}
        if set(data) != fields:
            raise HomeAssistantError("Felaktig begäran.")
        return await run(hass, data)
    if data["mode"] == "keep":
        if set(data) != {"mode", "folder", "destination", "rename_id"}:
            raise HomeAssistantError("Välj ett namnbyte.")
        return await run(hass, data)
    if "rename_id" in data and (data.get("orphan_action") != "move" or data.get("all_orphans")):
        raise HomeAssistantError("Ogiltig flytt efter namnbyte.")
    if data["mode"] not in ("stats", "preview", "clean", "limit"):
        raise HomeAssistantError("Invalid mode")
    if any(k in data for k in ("orphan_action", "destination", "all_orphans")):
        if (data["mode"] not in ("preview", "clean") or "orphan_action" not in data
                or set(data) - {"mode", "token", "orphan_action", "folder", "destination", "all_orphans", "rename_id"}):
            raise HomeAssistantError("Ogiltigt val för filer utan kamera.")
    elif "camera_scope" in data:
        if data["mode"] not in ("preview", "clean") or not data.get("folder") or any(
                k in data for k in ("videos", "previews", "legacy", "preview_start")) or (
                "days" in data and data["days"] not in (1, 3, 7, 14, 30)):
            raise HomeAssistantError("Välj exakt en kameramapp och en filtyp.")
    elif "include_saved" in data:
        raise HomeAssistantError("Välj en kameramapp först.")
    elif data["mode"] in ("preview", "clean") and data.get("days") not in (1, 3, 7, 14, 30):
        raise HomeAssistantError("Invalid age")
    return await run(hass, data)


async def enforce(hass: HomeAssistant) -> None:
    try:
        result = await run(hass, {"mode": "automatic"})
        if result.get("failed"):
            _LOGGER.warning("H500 cleanup skipped %s changed or inaccessible groups", result["failed"])
    except Exception:
        _LOGGER.exception("Could not enforce H500 storage limit")
