"""Only touch files inside a temporary media directory."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))
import test_coordinator  # noqa: E402,F401
import ha_stubs  # noqa: E402
from homeassistant.exceptions import HomeAssistantError

storage = ha_stubs.real_module("storage")
media = ha_stubs.real_module("media")


class Storage(unittest.TestCase):
    def test_invalid_layout_and_unsafe_companion(self):
        def scan(root):
            return storage._scan(root, self.camera, media._start_from_path)
        self.assertFalse(scan(self.root / "missing"))
        link = self.root / "alias"
        link.symlink_to(self.root)
        with self.assertRaises(HomeAssistantError):
            scan(link)
        saved = self.write("120000.mp4")
        saved.with_suffix(".jpg").symlink_to(saved)
        (saved.parent.parent / "other").mkdir()
        self.write("other.txt")
        groups = scan(self.root)
        self.assertEqual(len(groups), 1)
        self.assertTrue(groups[0].unsafe)
        self.assertFalse(storage._missing_videos(self.root, self.camera, media._start_from_path))

    def test_move_rolls_back_links_and_checks_for_changed_sources(self):
        saved = self.write("120000.mp4")
        frame = self.write("120000.jpg")
        groups = storage._scan(self.root, self.camera, media._start_from_path)
        original = os.link
        def fail_second(source, target, **kwargs):
            if source == saved:
                raise OSError()
            original(source, target, **kwargs)

        def move():
            self.assertEqual(storage._move(self.root, groups, "garage")["failed"], 1)

        with patch.object(os, "link", fail_second):
            move()
        self.assertFalse(list((self.root / "garage").rglob("*.jpg")))
        saved.write_bytes(b"changed")
        move()
        self.assertEqual(storage._remove(groups, self.root)["failed"], 1)
        self.write("120000.mp4", folder="garage")
        move()
        with patch.object(Path, "unlink", side_effect=PermissionError()):
            fresh = storage._scan(self.root, self.camera, media._start_from_path)
            self.assertEqual(storage._remove(fresh, self.root)["failed"], 2)
        self.assertTrue(frame.exists() and saved.exists())

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.camera = {"front": set(), "garage": set()}

    def write(self, name, content=b"test", folder="front"):
        p = self.root / folder / "2024-01-02" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        os.utime(p, (1000, 1000))
        return p

    def request(self, mode="preview", **kw):
        return storage._process(self.root, self.camera, {}, dict(
            {"mode": mode, "days": 7, "videos": True}, **kw), 5, media._start_from_path)

    def test_orphan_move_and_collisions(self):
        old = [self.write("110000." + ext, folder="old") for ext in ("mp4", "lens2.jpg", "json")]
        other = self.write("120000.ts", folder="old")
        self.write("120000.jpg")
        self.assertEqual(self.request("stats")["orphans"][0]["videos"], 2)
        opts = dict(orphan_action="move", folder="old", destination="front")
        preview = self.request(**opts)["preview"]
        self.assertEqual(preview["bytes"], 8)
        with self.assertRaises(HomeAssistantError):
            self.request("clean", orphan_action="delete", folder="old", token=preview["token"])
        self.assertEqual(self.request("clean", token=preview["token"], **opts)["moved_bytes"], 8)
        for path in old:
            self.assertFalse(path.exists())
            self.assertTrue((self.root / "front" / path.parent.name / path.name).exists())
        self.assertTrue(other.exists())

    def test_orphan_delete_requires_explicit_scope(self):
        active = self.write("100000.jpg")
        files = [self.write("100000.jpg", folder=f) for f in ("old", "other")]
        self.write("110000.ts", folder="old").touch()
        opts = dict(orphan_action="delete", all_orphans=True)
        for bad in [dict(folder="front"), {}, dict(folder="old", all_orphans=True)]:
            with self.assertRaises(HomeAssistantError):
                self.request(orphan_action="delete", **bad)
        preview = self.request(**opts)["preview"]
        self.assertEqual(preview["images"], 2)
        self.assertEqual(preview["videos"], 0)
        self.camera["old"] = set()
        with self.assertRaises(HomeAssistantError):
            self.request("clean", token=preview["token"], **opts)
        del self.camera["old"]
        self.request("clean", token=preview["token"], **opts)
        self.assertTrue(active.exists())
        self.assertFalse(any(p.exists() for p in files))

    def test_both_formats_lenses_and_metadata(self):
        for suffix in ["mp4", "lens2.mp4", "ts", "jpg", "lens2.jpg", "json"]:
            self.write("120000." + suffix)
        self.write("120000.origin", b"auto")
        self.write("130000.jpg")
        self.write("120000.ts", folder="garage")
        data = self.request(folder="front")
        self.assertEqual((data["bytes"], data["clips"], data["videos"], data["images"]), (28, 2, 4, 3))
        self.assertEqual(data["preview"]["bytes"], 20)
        result = self.request("clean", folder="front", token=data["preview"]["token"])
        self.assertEqual(result["removed_bytes"], 20)
        self.assertEqual(result["bytes"], 8)
        self.assertFalse(list((self.root / "front").rglob("120000.*")))

    def test_no_manual_protected_recent_or_unknown(self):
        self.write("100000.ts")
        self.write("100000.origin", b"manual")
        self.write("110000.mp4", folder="unlinked")
        p = self.write("120000.mp4")
        self.camera["front"].add(media._start_from_path(p))
        self.write("130000.ts")
        self.write("140000.ts").touch()
        self.assertEqual(self.request()["preview"]["clips"], 0)
        self.assertEqual(self.request(legacy=True)["preview"]["clips"], 1)
        self.assertEqual(self.request(legacy=True, folder="..")["preview"]["clips"], 0)

    def test_changed_selection_rejected(self):
        path = self.write("110000.jpg")
        token = self.request(previews=True)["preview"]["token"]
        self.write("110000.jpg", b"changed")
        with self.assertRaises(HomeAssistantError):
            self.request("clean", previews=True, token=token)
        self.assertTrue(path.exists())

    def test_limit_oldest_first_excluding_manual_and_legacy(self):
        for key in ["010000", "020000", "030000", "040000"]:
            self.write(key + ".ts")
        self.write("010000.origin", b"manual")
        self.write("030000.origin", b"auto")
        self.write("040000.origin", b"auto")
        with patch.object(storage, "GB", 3):
            result = self.request("automatic")
        self.assertEqual(result["bytes"], 12)
        self.assertFalse(list(self.root.rglob("030000.ts")))
        self.assertTrue(list(self.root.rglob("040000.ts")))

    def test_repair_does_not_make_manual_or_legacy_eligible(self):
        p = self.write("100000.ts")
        media._record_origin(p, True)
        self.assertFalse(p.with_suffix(".origin").exists())
        media._record_origin(p, False)
        media._record_origin(p, True)
        self.assertEqual(p.with_suffix(".origin").read_bytes(), b"manual")
        self.assertEqual(media._prunable(p.parent.parent), [])

    def test_ambiguous_names_and_unassigned_files(self):
        entry = SimpleNamespace(options={})
        storage.remember_names(None, entry, [{"alias": "test"}])
        entry.options[storage.FOLDER_HISTORY] = {"previous": {"old": {"key": storage._identity({"device_id": "sample"})}}}
        self.assertFalse(storage.rename_candidates(entry, [], set(), set()))
        camera = {"device_id": "sample", "alias": "front"}
        self.assertFalse(storage.rename_candidates(entry, [camera], {"front"}, {"front"}))
        for index in range(8):
            self.write(f"10000{index}.ts", folder="old")
        self.write("120000_ch1.mp4", folder="old")
        samples = self.request("stats")["orphans"][0]["samples"]
        self.assertEqual(len(samples), 6)
        self.assertFalse(any("_ch" in name for name in samples))
        with self.assertRaises(HomeAssistantError):
            storage.camera_selection([], {"camera_scope": "both"}, 1000)
        self.write("120000.jpg")
        groups = storage._scan(self.root, self.camera, media._start_from_path)
        self.assertFalse(storage.select(groups, {}, 2000, cap=1))

    def test_rename_after_restart_with_wifi_only_camera(self):
        async def exercise():
            old = {"alias": "North", "device_id": "main", "hub_storage_enabled": True}
            wifi = {"alias": "North", "device_id": "wifi", "hub_storage_enabled": False}
            new = {**old, "alias": "South"}
            entry = SimpleNamespace(options={"other": True})
            hass = SimpleNamespace(data={}, config=SimpleNamespace(media_dirs={"local":str(self.root.parent)}),
                async_add_executor_job=asyncio.to_thread, config_entries=SimpleNamespace(
                    async_entries=lambda _: [entry], async_update_entry=lambda e, options: setattr(e,"options",options)))
            storage.remember_names(hass, entry, [old, wifi])
            entry = SimpleNamespace(options=dict(entry.options), runtime_data=SimpleNamespace(
                cameras=[wifi, new], _downloading={}, _protected=lambda i: set()))
            storage.remember_names(hass, entry, [wifi,new])
            storage.remember_names(hass, entry, [new,wifi])
            path = self.write("090000.mp4", folder="north")
            conflict = self.write("100000.mp4", folder="north")
            self.write("100000.mp4", folder="south")
            with patch.object(sys.modules["tapo_h500.media"], "MEDIA_DIR", self.root.name), \
                    patch.object(sys.modules["tapo_h500.media"], "media_root", media.media_root):
                async def call(**data):
                    return await storage.run(hass, data)
                result = await call(mode="stats")
                change = result["folders"][0]["rename"]
                self.assertEqual(change["new_name"], "South")
                self.assertTrue(change["shared"])
                args = dict(folder="north", destination="south", rename_id=change["id"])
                opts = dict(**args, orphan_action="move")
                preview = (await call(mode="preview", **opts))["preview"]
                self.assertEqual(preview["clips"], 1)
                self.assertTrue(path.exists())
                with self.assertRaises(HomeAssistantError):
                    await call(mode="clean", **opts, token="wrong")
                await call(mode="clean", **opts, token=preview["token"])
                self.assertFalse(path.exists())
                self.assertTrue((self.root/"south"/"2024-01-02"/path.name).exists())
                self.assertTrue(conflict.exists())
                await call(mode="keep", **args)
                storage.remember_names(hass, entry, [new,wifi])
                self.assertFalse(any("rename" in r for r in (await call(mode="stats"))["folders"]))
                self.assertTrue(conflict.exists() and entry.options["other"])
                with self.assertRaises(HomeAssistantError):
                    await call(mode="preview", **opts)
        asyncio.run(exercise())

    def test_camera_swap_does_not_suggest_moving_active_folders(self):
        entry = SimpleNamespace(options={})
        hass = SimpleNamespace(config_entries=SimpleNamespace(
            async_update_entry=lambda e, options: setattr(e,"options",options)))
        a = {"alias":"Front", "device_id":"a"}
        b = {"alias":"Side", "device_id":"b"}
        storage.remember_names(hass, entry, [a,b])
        storage.remember_names(hass, entry, [b,a])
        active = {"front", "side"}
        self.assertFalse(storage.rename_candidates(entry,[a,b],active,set()))
        swapped = [{**a,"alias":"Side"}, {**b,"alias":"Front"}]
        path = self.write("090000.mp4", folder="front")
        storage.remember_names(hass, entry, swapped)
        self.assertFalse(storage.rename_candidates(entry,swapped,active,set()))
        self.assertFalse(entry.options[storage.FOLDER_HISTORY]["previous"])
        self.assertTrue(path.exists())
        # A replacement at the same location also needs no migration.
        replacement = [swapped[0], {"alias":"Front", "device_id":"c"}]
        storage.remember_names(hass, entry, replacement)
        self.assertFalse(storage.rename_candidates(entry,replacement,active,set()))
        # A temporary name during a swap must not leave a stale proposal.
        storage.remember_names(hass, entry, [swapped[0], {"alias":"Temp", "device_id":"c"}])
        storage.remember_names(hass, entry, [a, {"alias":"Side", "device_id":"c"}])
        self.assertNotIn("front", entry.options[storage.FOLDER_HISTORY]["previous"])
        self.assertNotIn("side", entry.options[storage.FOLDER_HISTORY]["previous"])

    def test_wifi_only_camera_sharing_active_folder(self):
        hit = self.write("090000.mp4")
        old = self.write("080000.mp4")
        disabled = self.write("070000.mp4", folder="side")
        # No client is available. Folder cleanup must work entirely locally.
        async def exercise():
            coord = SimpleNamespace(cameras=[
                {"alias": "front", "device_id": "old", "hub_storage_enabled": False},
                {"alias": "front", "device_id": "new", "hub_storage_enabled": True},
                {"alias": "side", "hub_storage_enabled": False}],
                _downloading={}, _protected=lambda i: set())
            entry = SimpleNamespace(options={}, runtime_data=coord)
            hass = SimpleNamespace(data={}, config=SimpleNamespace(media_dirs={"local": str(self.root.parent)}),
                async_add_executor_job=asyncio.to_thread,
                config_entries=SimpleNamespace(async_entries=lambda _: [entry]))
            with patch.object(sys.modules["tapo_h500.media"], "MEDIA_DIR", self.root.name), \
                    patch.object(sys.modules["tapo_h500.media"], "media_root", media.media_root):
                opts = dict(mode="preview", camera_scope="both", folder="front", include_saved=True)
                result = await storage.run(hass, opts)
                self.assertEqual(result["preview"]["clips"], 2)
                self.assertTrue(result["preview"]["shared_storage"])
                self.assertEqual(result["orphans"], [])
                self.assertTrue(result["folders"][0]["shared_storage"])
                self.assertTrue(result["folders"][1]["storage_locked"])
                general = await storage.run(hass, dict(mode="preview", days=1, videos=True, legacy=True))
                self.assertEqual(general["preview"]["clips"], 2)
                coord.cameras[0]["hub_storage_enabled"] = True
                self.assertEqual((await storage.run(hass, opts))["preview"]["clips"], 2)
                coord.cameras[0]["hub_storage_enabled"] = False
                await storage.run(hass, dict(opts, mode="clean", token=result["preview"]["token"]))
                self.assertTrue(disabled.exists())
                self.assertFalse(old.exists() or hit.exists())
        asyncio.run(exercise())

    def test_shared_settings_validate_and_preserve_unrelated_options(self):
        entry = SimpleNamespace(options={"auto_download":"off",storage.LIMIT:10,"other":3})
        coord = SimpleNamespace(cameras=[{"alias":"Front"},{"alias":"Old","hub_storage_enabled":False}])
        hass = SimpleNamespace(config_entries=SimpleNamespace(
            async_update_entry=lambda e, options: setattr(e,"options",options)))
        policy = storage._policy(entry,coord)
        self.assertEqual(policy["places"], {"front":"Front"})
        old = policy["settings"]
        with self.assertRaises(HomeAssistantError):
            storage._configure(hass,entry,coord,dict(previous=old,settings=dict(old,thumbnail_hidden_types=["invalid"])))
        data = {"previous":old,"settings":dict(old,thumbnail_auto=False,thumbnail_count=500,thumbnail_hidden_types=["recording"])}
        result = storage._configure(hass,entry,coord,data)
        self.assertEqual(result["settings"]["thumbnail_count"],500)
        self.assertEqual(result["settings"]["thumbnail_hidden_types"],["recording"])
        self.assertEqual(entry.options["other"],3)
        self.assertEqual(result["limit"],10)
        with self.assertRaises(HomeAssistantError):
            storage._configure(hass,entry,coord,data)
        with self.assertRaises(HomeAssistantError):
            storage._configure(hass,entry,coord,dict(previous=result["settings"],
                settings=dict(old,thumbnail_count=-1)))

    def test_service_limit_persists_without_cleaning_or_losing_options(self):
        async def exercise():
            async def user(_):
                return SimpleNamespace(is_admin=True)

            def save(entry, options):
                entry.options = options

            entry = SimpleNamespace(options={"other": True}, runtime_data=SimpleNamespace(
                cameras=[{"alias": "front"}], _downloading={}, _protected=lambda i: set()))
            hass = SimpleNamespace(data={}, auth=SimpleNamespace(async_get_user=user),
                config=SimpleNamespace(media_dirs={"local": str(self.root.parent)}),
                async_add_executor_job=asyncio.to_thread,
                config_entries=SimpleNamespace(async_entries=lambda _: [entry], async_update_entry=save))
            call = SimpleNamespace(context=SimpleNamespace(user_id="owner"),
                                   data={"mode": "limit", "limit": 5})
            self.write("090000.ts")
            with patch.object(sys.modules["tapo_h500.media"], "MEDIA_DIR", self.root.name), \
                    patch.object(sys.modules["tapo_h500.media"], "media_root", media.media_root):
                result = await storage.handle(hass, call)
                self.assertEqual(result["bytes"], 4)
                self.assertEqual(entry.options, {"other": True, storage.LIMIT: 5})
                call.data = {"mode": "stats"}
                self.assertEqual((await storage.handle(hass, call))["limit"], 5)
                call.data = {"mode": "limit", "limit": 0}
                self.assertEqual((await storage.handle(hass, call))["limit"], 0)
        asyncio.run(exercise())

    def test_no_anonymous_or_automatic_service_mode(self):
        call = SimpleNamespace(context=SimpleNamespace(user_id=None), data={"mode": "clean"})
        with self.assertRaises(HomeAssistantError):
            asyncio.run(storage.handle(None, call))
        async def user(_):
            return SimpleNamespace(is_admin=True)
        call.context.user_id = "test"
        call.data["mode"] = "automatic"
        with self.assertRaises(HomeAssistantError):
            asyncio.run(storage.handle(SimpleNamespace(auth=SimpleNamespace(async_get_user=user)), call))

    def test_admin_validation_and_recovery(self):
        from unittest.mock import AsyncMock
        tasks = []
        coord = SimpleNamespace(cameras=[{"alias":"front"}, {"alias":"disabled",
            "hub_storage_enabled":False}], _downloading={}, _protected=lambda i:set(),
            queue_missing_previews=AsyncMock(return_value=2))
        entry = SimpleNamespace(options={},runtime_data=coord,
            async_create_background_task=lambda hass, coro, name: tasks.append(coro))
        hass = SimpleNamespace(data={},auth=SimpleNamespace(
            async_get_user=AsyncMock(return_value=SimpleNamespace(is_admin=True))),
            config=SimpleNamespace(media_dirs={"local":str(self.root.parent)}),
            async_add_executor_job=asyncio.to_thread,
            config_entries=SimpleNamespace(async_entries=lambda _: [entry]))
        async def service(mode, **kwargs):
            call = SimpleNamespace(context=SimpleNamespace(user_id="owner"),
                                   data=dict(mode=mode, **kwargs))
            return await storage.handle(hass, call)

        async def scenario():
            self.assertEqual((await service("generate"))["queued"],2)
            self.assertIn("settings", await service("settings"))
            for mode, fields in [
                ("settings", {"extra":1}), ("configure", {"settings":{}, "previous":{}}),
                ("keep",{}), ("limit",{"limit":-1}), ("stats",{"include_saved":True}),
                ("stats",{"rename_id":"fake"}), ("preview",{"days":-1}),
                ("preview",{"camera_scope":"both"}),
                ("preview",{"camera_scope":"both","folder":"disabled"}),
                ("preview",{"orphan_action":"move","destination":"disabled"}),
                ("stats",{"all_orphans":True}),
                ("keep",{"rename_id":"fake","folder":"gone","destination":"front"})]:
                with self.assertRaises(HomeAssistantError):
                    await service(mode, **fields)
            self.write("090000.mp4")
            self.write("100000.mp4")
            self.write("110000.mp4")
            self.write("110000.jpg")
            await service("restore_images")
            await service("restore_images")
            self.assertEqual(len(tasks),1)
            self.assertEqual(coord.frame_progress["remaining"],2)
            with patch.object(sys.modules["tapo_h500.media"],"restore_frame",
                              AsyncMock(side_effect=[OSError(), True])), self.assertLogs(storage._LOGGER):
                await tasks.pop()
            self.assertEqual(coord.frame_progress,dict(running=False,remaining=0,created=1))
            await storage.enforce(hass)
            with patch.object(storage,"run",AsyncMock(side_effect=[{"failed":1},OSError()])), self.assertLogs(storage._LOGGER):
                await storage.enforce(hass)
                await storage.enforce(hass)
            hass.config_entries.async_entries=lambda _: []
            with self.assertRaises(HomeAssistantError):
                await service("stats")

        with patch.object(sys.modules["tapo_h500.media"],"MEDIA_DIR",self.root.name), patch.object(
                sys.modules["tapo_h500.media"],"media_root",media.media_root):
            asyncio.run(scenario())

    def test_gallery_targets_only_one_standalone_pair(self):
        photo = self.write("100000.jpg")
        second = self.write("100000.lens2.jpg")
        meta = self.write("100000.json")
        others = [self.write("100000.jpg", folder="garage"), self.write("110000.jpg"),
                  self.write("120000.ts"), self.write("120000.jpg")]
        gallery = self.request("stats")["thumbnails"]
        self.assertEqual(len(gallery), 3)
        start = media._start_from_path(photo)
        options = dict(folder="front", preview_start=start, videos=False, previews=True)
        preview = self.request(**options)["preview"]
        self.assertEqual((preview["images"], preview["videos"]), (2, 0))
        self.request("clean", token=preview["token"], **options)
        self.assertFalse(photo.exists() or second.exists())
        self.assertTrue(all(path.exists() for path in [meta, *others]))
        self.assertEqual(self.request(preview_start=media._start_from_path(others[-1]),
                                      folder="front", previews=True, legacy=True)["preview"]["bytes"], 0)

    def test_gallery_rejects_changed_or_recent_files(self):
        photo = self.write("100000.jpg")
        options = dict(folder="front", preview_start=media._start_from_path(photo), videos=False, previews=True)
        preview = self.request(**options)["preview"]
        photo.touch()
        self.assertEqual(self.request(**options)["preview"]["images"], 0)
        with self.assertRaises(HomeAssistantError):
            self.request("clean", token=preview["token"], **options)
        self.assertTrue(photo.exists())


    def test_counts_and_clean_camera(self):
        for name in ("120000.mp4", "120000.lens2.mp4", "120000.jpg", "120000.lens2.jpg", "110000.jpg"):
            self.write(name)
        self.write("120000.origin", b"auto")
        other = self.write("120000.jpg", folder="garage")
        data = self.request("stats")
        self.assertEqual((data["images"], data["linked_images"], data["standalone_images"]), (4, 2, 2))
        options = dict(camera_scope="both", folder="front")
        preview = self.request(**options)["preview"]
        self.assertEqual((preview["videos"], preview["images"]), (2, 3))
        self.request("clean", **options, token=preview["token"])
        self.assertTrue(other.exists())
        self.assertFalse(list((self.root / "front").rglob("*.*")))

    def test_camera_only_images_or_only_videos(self):
        video = self.write("120000.ts")
        marker = self.write("120000.origin", b"auto")
        image = self.write("120000.lens2.jpg")
        standalone = self.write("110000.jpg")
        def clean(scope):
            options = dict(camera_scope=scope, folder="front")
            token = self.request(**options)["preview"]["token"]
            self.request("clean", **options, token=token)
        clean("standalone")
        self.assertFalse(standalone.exists())
        self.assertTrue(image.exists())
        clean("images")
        self.assertFalse(image.exists())
        self.assertTrue(video.exists() and marker.exists())
        self.write("120000.lens2.jpg")
        clean("videos")
        self.assertTrue(image.exists())
        self.assertFalse(video.exists() or marker.exists())

    def test_camera_manual_fresh_and_changed(self):
        self.write("110000.mp4")
        self.write("110000.origin", b"manual")
        self.write("120000.ts")
        fresh = self.write("130000.jpg")
        fresh.touch()
        options = dict(camera_scope="both", folder="front")
        self.assertEqual(self.request(**options)["preview"]["bytes"], 0)
        options["include_saved"] = True
        preview = self.request(**options)["preview"]
        self.assertEqual((preview["videos"], preview["images"]), (2, 0))
        self.write("140000.jpg")
        with self.assertRaises(HomeAssistantError):
            self.request("clean", token=preview["token"], **options)
        with self.assertRaises(HomeAssistantError):
            self.request(camera_scope="both", folder="")
        self.assertTrue(fresh.exists())


    def test_selected_camera_period_excludes_recent_recordings(self):
        old = self.write("100000.jpg")
        recent = self.write("120000.jpg")
        options = dict(camera_scope="images", folder="front", days=1)
        with patch.object(storage.time, "time", return_value=media._start_from_path(old) + 90000):
            preview = self.request(**options)["preview"]
            self.assertEqual(preview["images"], 1)
            self.request("clean", token=preview["token"], **options)
        self.assertTrue(recent.exists())
        self.assertFalse(old.exists())
