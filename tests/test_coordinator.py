"""Poll ordering and cadence, without a Home Assistant runtime.

Home Assistant is stubbed to the handful of names coordinator.py imports, so
the poll sequence can be driven directly and its call order observed. What is
being protected here is latency: hub status used to be fetched before the
detection lookups, which put a round trip in front of every notification.
"""
import asyncio
import importlib
import re
import sys
import unittest
from pathlib import Path

COMPONENT = Path(__file__).parents[1] / "custom_components" / "tapo_h500"


# The stubs live in ha_stubs so every platform test can install the same ones;
# they used to sit in this file, which meant a test of the switch entity had to
# import a test of poll ordering to get Home Assistant stood up.
sys.path.insert(0, str(Path(__file__).parent))
import ha_stubs  # noqa: E402  (must follow the path insert)

_StubCoordinatorBase = ha_stubs._StubCoordinatorBase
DISPATCHER = ha_stubs.install(COMPONENT)
coordinator_mod = importlib.import_module("tapo_h500.coordinator")
const = importlib.import_module("tapo_h500.const")


class _Bus:
    """Records what was fired, which is how the arrival tests observe it."""

    def __init__(self):
        self.fired = []

    def async_listen_once(self, name, callback):
        self.listener = (name, callback)

    def async_fire(self, event_type, data=None):
        self.fired.append((event_type, data or {}))


class _Services:
    """hass.services, recorded. Handlers land in `registered` by name."""

    def __init__(self):
        self.registered: dict[str, object] = {}
        self.available: set[tuple[str, str]] = set()
        self.calls: list[tuple] = []
        self.responses: dict[tuple[str, str], object] = {}

    def async_register(self, domain, service, handler, schema=None,
                       supports_response=None):
        # Registration makes has_service true, as it does in the real one --
        # unload's "last hub out removes the services" reads it back.
        self.registered[service] = handler
        self.available.add((domain, service))

    def has_service(self, domain, service):
        return (domain, service) in self.available

    async def async_call(self, domain, service, data, blocking=False,
                         return_response=False):
        self.calls.append((domain, service, data))
        return self.responses.get((domain, service))


class _Hass:
    def __init__(self):
        self.bus = _Bus()
        self.services = _Services()
        # The repair checks read the hub registry through here. Empty is a
        # true state -- one hub, nothing else paired -- and giving them a
        # real dict lets them actually run during a poll rather than raise
        # and be skipped.
        self.data = {}
        # The config-entry registry, as much of it as a flow reads.
        self.config_entries = _ConfigEntries()

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)

    def async_create_task(self, target, name=None, eager_start=True):
        """Home Assistant's own signature. Real one is eager by default, so
        the coroutine runs up to its first suspension before this returns."""
        if sys.version_info < (3, 14):
            return asyncio.Task(target, loop=asyncio.get_running_loop(), name=name, eager_start=eager_start)
        return asyncio.get_running_loop().create_task(target, name=name,
                                                      eager_start=eager_start)


class _ConfigEntries:
    """What `hass.config_entries` offers. Empty unless a test fills it."""

    def __init__(self, entries=()):
        self.entries = list(entries)

    def async_entries(self, domain=None):
        return list(self.entries)

    def async_loaded_entries(self, domain=None):
        """Entries in the loaded state.

        Deliberately not "entries that have a coordinator": those are the
        same thing in a healthy installation and different during setup and
        after a setup that failed, and filtering here on runtime_data would
        have hidden whether the code under test does its own checking.
        """
        return [entry for entry in self.entries
                if getattr(entry, "loaded", True)]

    def async_get_entry(self, entry_id):
        return next((entry for entry in self.entries
                     if entry.entry_id == entry_id), None)

    def async_update_entry(self, entry, options=None, **kwargs):
        # Applied, not merely recorded: the handlers read the entry back to
        # build their responses, and a recorder that does not apply would
        # pass a handler that saves nothing.
        self.updates = getattr(self, "updates", [])
        self.updates.append((entry, options))
        if options is not None:
            entry.options = options


class _Entry:
    entry_id = "test"
    title = "Test hub"
    data: dict = {"host": "192.168.11.5"}

    def __init__(self, interval, **options):
        self.options = {"poll_interval": interval, **options}
        # Where the coordinator lives. Home Assistant sets this at the end of
        # setup and clears it on unload; None here is an entry that is not
        # loaded, which several code paths have to survive.
        self.runtime_data = None
        # Real, not a no-op: platforms register their teardown here, and a
        # test that never runs one cannot notice a listener outliving its
        # entry.
        self.unloaders: list = []

    def async_on_unload(self, unsubscribe):
        self.unloaders.append(unsubscribe)
        return unsubscribe


class _Client:
    """Records the order calls arrive in."""

    # What pytapo learned at connect. Hub entities build their DeviceInfo from
    # it, so anything constructing one needs it present -- and deliberately
    # sparse, because the real hub omits fields and the code has to survive
    # that rather than only the complete answer.
    info: dict = {"device_model": "H500"}

    def __init__(self):
        self.calls = []

    def cameras(self):
        self.calls.append("cameras")
        return [{"device_id": "cam0", "alias": "Front"}]

    next_clips: list = []

    def recent(self, camera, start, end, channel=0):
        self.calls.append("recent")
        return list(self.next_clips)

    # None is the real client's answer to a search that failed this once;
    # detection_supported says whether the hub has the search at all.
    next_detections: list | None = []
    detection_supported = True

    def detections(self, camera, start, end):
        self.calls.append("detections")
        if self.next_detections is None:
            return None
        return list(self.next_detections)

    def hub_status(self):
        self.calls.append("hub_status")
        return {}


def _hass_with(*coords):
    """A hass that can find these hubs the way Home Assistant does.

    Entities read their coordinator off the entry; everything that needs all
    of them walks the loaded entries. Both go through hass.config_entries, so
    a test that only filled hass.data was testing a hub nothing could reach.
    """
    hass = _Hass()
    entries = []
    for index, coord in enumerate(coords):
        entry = coord.entry
        entry.runtime_data = coord
        # _Entry carries a class-level id, so two hubs built the same way
        # would otherwise be the same entry.
        if index and entry.entry_id == _Entry.entry_id:
            entry.entry_id = f"{_Entry.entry_id}{index}"
        entries.append(entry)
    hass.config_entries = _ConfigEntries(entries)
    return hass


def _build(interval=20):
    """A 20s interval by default: STATUS_MAX_AGE 60 / 20 makes status every 3rd
    poll, which keeps the cadence assertions short and readable."""
    client = _Client()
    hass = _Hass()
    entry = _Entry(interval)
    coord = coordinator_mod.H500Coordinator(hass, entry, client)
    # What setup does last, and what everything reads the coordinator back
    # out of. Wiring it here rather than in every test is what keeps a test
    # from passing against a hub nothing could actually reach.
    entry.runtime_data = coord
    hass.config_entries = _ConfigEntries([entry])
    # The download path is out of scope; neutralise it.
    coord._download_new = lambda *a, **k: None
    return coord, client


class PollOrdering(unittest.TestCase):
    def test_events_are_fetched_before_hub_status(self):
        """Status must not sit in front of the detection lookup.

        This is the whole latency fix. If hub_status runs first, every
        notification waits on a round trip fetching LED state and storage.
        """
        coord, client = _build()
        asyncio.run(coord._async_update_data())
        self.assertIn("hub_status", client.calls)
        self.assertLess(client.calls.index("detections"),
                        client.calls.index("hub_status"))

    def test_status_is_not_fetched_on_every_poll(self):
        """Polls 0 and 3 fetch it; 1, 2, 4 and 5 do not."""
        coord, client = _build()
        fetched = []
        for _ in range(6):
            before = client.calls.count("hub_status")
            asyncio.run(coord._async_update_data())
            fetched.append(client.calls.count("hub_status") > before)
        self.assertEqual(fetched, [True, False, False, True, False, False])

    def test_first_poll_still_fetches_status(self):
        """Nothing may be blank on startup waiting for poll 3."""
        coord, client = _build()
        asyncio.run(coord._async_update_data())
        self.assertIn("hub_status", client.calls)

    def test_a_status_failure_does_not_fail_the_poll(self):
        """Status is a bonus; events must survive it raising."""
        coord, client = _build()

        def boom():
            client.calls.append("hub_status")
            raise RuntimeError("hub busy")
        client.hub_status = boom
        result = asyncio.run(coord._async_update_data())
        self.assertIn("clips", result)


class ALogThatDidNotAnswer(unittest.TestCase):
    """A detection search that fails this once must not make the clip index
    the poll's event source.

    Since ed02f7e a timeout, a reset or a body that will not parse returns
    None for the detection list once, and the clips still arrive beside it.
    Announcing those clips as the poll's events replayed the window: a clip
    carries no codes without its detection, events are keyed on start time
    AND codes, so every clip already announced as `(start, (2,))` fired
    again as a fresh `(start, ())` -- an unclassified event, hours after the
    fact, that a notification filter excluding motion could not tell from a
    visitor. One bad poll a day was a day's motion delivered as "Activity".
    """

    AT = 1_786_600_000 - 10

    @staticmethod
    def _events(coord, client, polls):
        """Run one poll per (clips, detections) pair; count events fired."""
        DISPATCHER.sent.clear()
        fired = []
        for clips, detections in polls:
            # Fresh dicts per poll, as the hub answers: attach_detections
            # writes the mask onto the clip, and a dict shared across polls
            # would carry it into the poll that is meant to have none.
            client.next_clips = [dict(clip) for clip in clips]
            client.next_detections = (None if detections is None
                                      else [dict(d) for d in detections])
            asyncio.run(coord._async_update_data())
            fired.append(sum(1 for signal, _ in DISPATCHER.sent
                             if "event" in signal))
            DISPATCHER.sent.clear()
        return fired

    def test_one_failed_search_does_not_replay_the_window_as_events(self):
        coord, client = _build()
        coord._primed = True
        clip = {"startTime": self.AT, "endTime": self.AT + 15}
        motion = {"start_time": self.AT, "events_1": 0b10}
        self.assertEqual(
            self._events(coord, client, [([clip], [motion]), ([clip], None)]),
            [1, 0], "the clip was announced again, without its codes")

    def test_a_clip_seen_only_by_the_failed_poll_waits_for_the_log(self):
        """Nothing is lost by announcing nothing: the search is asked again
        on the next poll, and the detection is fresh then."""
        coord, client = _build()
        coord._primed = True
        clip = {"startTime": self.AT, "endTime": self.AT + 15}
        motion = {"start_time": self.AT, "events_1": 0b10}
        self.assertEqual(
            self._events(coord, client, [([clip], None), ([clip], [motion])]),
            [0, 1])

    def test_clips_are_the_events_only_where_the_hub_has_no_search(self):
        """The fallback stays for a firmware without searchDetectionList:
        there the clips are the only events there are."""
        coord, client = _build()
        coord._primed = True
        client.detection_supported = False
        clip = {"startTime": self.AT, "endTime": self.AT + 15}
        self.assertEqual(self._events(coord, client, [([clip], None)]), [1])


class RevisedDetections(unittest.TestCase):
    """The hub rewrites an entry in place while an event is still happening."""

    @staticmethod
    def _events(coord, client, sequence):
        """Run one poll per detection-list in sequence; return codes announced."""
        DISPATCHER.sent.clear()
        fired = []
        for detections in sequence:
            client.next_detections = detections
            asyncio.run(coord._async_update_data())
            for signal, args in DISPATCHER.sent:
                if "event" in signal:
                    fired.append(tuple(args[1].get("events_1_codes", ())))
            DISPATCHER.sent.clear()
        return fired

    def test_a_press_after_motion_still_raises_an_event(self):
        """The reported bug. Someone walks up (motion, person), then presses
        the doorbell and the SAME entry gains code 17. Keyed on start time
        alone the press was dropped and no ring ever reached the phone.
        """
        coord, client = _build()
        coord._primed = True
        # Inside the poll window, or `seen` discards it before the next poll.
        at = 1_786_600_000 - 10
        approach = [{"start_time": at, "events_1": 0b100010}]        # 2, 6
        press = [{"start_time": at, "events_1": 0b1_0000_0010_0010}]  # 2, 6, 17
        fired = self._events(coord, client, [approach, press])
        self.assertEqual(len(fired), 2, "the revised entry was dropped")

    def test_an_unchanged_entry_is_not_announced_twice(self):
        """Polling every 2s sees the same entry many times over."""
        coord, client = _build()
        coord._primed = True
        same = [{"start_time": 1_786_600_000 - 10, "events_1": 0b100010}]
        fired = self._events(coord, client, [same, same, same, same])
        self.assertEqual(len(fired), 1)

    def test_downloads_are_not_restarted_by_a_revision(self):
        """Clips stay keyed on start time; a revised detection attached to a
        clip must not make it look like a new clip."""
        coord, client = _build()
        coord._primed = True
        clip = {"startTime": 1000, "endTime": 1015}
        first = coord._fresh(0, [dict(clip, events_1=0b10)], coord._seen_clips, 0)
        second = coord._fresh(0, [dict(clip, events_1=0b1_0000_0010_0010)],
                              coord._seen_clips, 0)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [], "a revision restarted the download")


class Backoff(unittest.TestCase):
    """A hub that stops answering must be asked less, not the same.

    At 2s a failing hub is polled thirty times a minute, and pytapo
    re-authenticates when its token stops working -- so a wedged hub gets a
    stream of fresh logins exactly when it can least afford them.
    """

    def test_the_first_failure_slows_the_poll(self):
        coord, client = _build(interval=2)

        def boom():
            raise RuntimeError("hub gone")
        client.cameras = boom
        with self.assertRaises(Exception):
            asyncio.run(coord._async_update_data())
        self.assertGreater(coord.update_interval.total_seconds(), 2)

    def test_it_keeps_slowing_while_the_hub_stays_down(self):
        coord, client = _build(interval=2)

        def boom():
            raise RuntimeError("hub gone")
        client.cameras = boom
        seen = []
        for _ in range(4):
            with self.assertRaises(Exception):
                asyncio.run(coord._async_update_data())
            seen.append(coord.update_interval.total_seconds())
        self.assertEqual(seen, sorted(seen))
        self.assertGreater(seen[-1], seen[0])

    def test_it_snaps_back_on_the_first_success(self):
        """Not gradually: the hub is answering, so there is nothing to be
        careful about any more."""
        coord, client = _build(interval=2)
        original = client.cameras

        def boom():
            raise RuntimeError("hub gone")
        client.cameras = boom
        for _ in range(3):
            with self.assertRaises(Exception):
                asyncio.run(coord._async_update_data())
        client.cameras = original
        asyncio.run(coord._async_update_data())
        self.assertEqual(coord.update_interval.total_seconds(), 2)

    def test_the_wait_is_capped(self):
        """An hour between polls would mean a recovered hub goes unnoticed."""
        capped = coordinator_mod.backoff_seconds(2, 30, const.POLL_BACKOFF_MAX)
        self.assertEqual(capped, const.POLL_BACKOFF_MAX)

    def test_the_cap_is_minutes_not_hours(self):
        self.assertLessEqual(const.POLL_BACKOFF_MAX, 900)

    def test_no_failures_means_the_base_interval(self):
        self.assertEqual(coordinator_mod.backoff_seconds(2, 0, 300), 2)


class CameraList(unittest.TestCase):
    def test_the_camera_list_is_not_refetched_every_poll(self):
        """58ms, more than the detection lookups it precedes, for a list that
        changes only when a camera is paired or removed."""
        coord, client = _build(interval=20)   # 300 / 20 -> every 15th poll
        for _ in range(6):
            asyncio.run(coord._async_update_data())
        self.assertEqual(client.calls.count("cameras"), 1)
        # ...but the detections still happen on every one of those polls.
        self.assertEqual(client.calls.count("detections"), 6)

    def test_a_failed_refresh_keeps_the_cached_list(self):
        """Losing a refresh must not blind the integration to its cameras."""
        coord, client = _build(interval=20)
        asyncio.run(coord._async_update_data())

        def boom():
            raise RuntimeError("hub busy")
        client.cameras = boom
        coord._polls = 0                       # force a refresh attempt
        asyncio.run(coord._async_update_data())
        self.assertEqual(len(coord.cameras), 1)

    def test_failing_with_nothing_cached_is_still_fatal(self):
        """A first poll that cannot list cameras has no data to work from."""
        coord, client = _build()

        def boom():
            raise RuntimeError("hub unreachable")
        client.cameras = boom
        with self.assertRaises(Exception):
            asyncio.run(coord._async_update_data())


class PollInterval(unittest.TestCase):
    def test_default_interval_is_short_enough_to_notify_promptly(self):
        """The interval is the entire notification latency budget. The hub
        answers a detection lookup in 19ms, so seconds here are all ours."""
        self.assertLessEqual(const.DEFAULT_POLL_INTERVAL, 3)

    def test_the_default_interval_is_one_the_options_form_accepts(self):
        """The form once enforced min=5 while the default was 2, so the
        default could not be re-saved. Read the bound out of config_flow.py
        rather than restating it, or the two drift apart again.
        """
        source = (COMPONENT / "config_flow.py").read_text()
        bound = re.search(r"vol\.Range\(min=(\d+), max=(\d+)\)", source)
        low, high = int(bound.group(1)), int(bound.group(2))
        self.assertGreaterEqual(const.DEFAULT_POLL_INTERVAL, low)
        self.assertLessEqual(const.DEFAULT_POLL_INTERVAL, high)

    def test_refresh_ages_survive_a_changed_interval(self):
        """Status every Nth poll must track the configured interval, not a
        fixed count -- otherwise a 60s interval means status every 30min."""
        fast, _ = _build(interval=2)
        slow, _ = _build(interval=60)
        self.assertEqual(fast._status_every, round(const.STATUS_MAX_AGE / 2))
        self.assertEqual(slow._status_every, 1)


class BatchedActivity(unittest.TestCase):
    """A client offering activity() is asked once, not twice.

    The harness client deliberately has no activity(), so every other test
    exercises the unbatched fallback -- which is also exactly the pre-batch
    behaviour. This one proves the batch is preferred when it exists.
    """

    def test_the_batched_call_replaces_both_singles(self):
        coord, client = _build()
        client.batched = []

        def activity(camera, start, end):
            client.batched.append((start, end))
            return [], []

        client.activity = activity
        asyncio.run(coord._async_update_data())
        self.assertEqual(len(client.batched), 1)
        self.assertNotIn("recent", client.calls)
        self.assertNotIn("detections", client.calls)


class WriteConfirmation(unittest.TestCase):
    """A write must be confirmed by the poll it already schedules.

    Status is read every 30th poll at the default 2s interval, so the refresh
    a switch or a number asks for after a write usually skips the one read
    that would confirm it -- and the control snaps back in the frontend for
    up to a minute. The flag changes what that poll fetches. It must never
    add a second poll, and it must never stay on: this hub wedges under a
    stream of sessions.
    """

    def test_a_write_forces_the_status_read_on_a_poll_that_would_skip(self):
        """Poll 1 of 3 is a skipping poll; the write makes it read anyway."""
        coord, client = _build(interval=20)     # status every 3rd poll
        coord._polls = 1                        # 1 % 3 != 0, due to skip
        coord._force_status = True
        asyncio.run(coord._async_update_data())
        self.assertIn("hub_status", client.calls)

    def test_the_write_helper_refreshes_exactly_once(self):
        """The refresh the caller was already making, not an extra one."""
        coord, _ = _build(interval=20)
        refreshes = []

        async def record():
            refreshes.append(1)
        # On the instance: the shared stub base is carried into every other
        # test file by sys.modules and must not gain a method here.
        coord.async_request_refresh = record
        asyncio.run(coord.async_refresh_after_write())
        self.assertEqual(len(refreshes), 1)
        self.assertTrue(coord._force_status)

    def test_status_is_still_skipped_when_no_write_asked_for_it(self):
        """The ordinary poll gains no round trip. Making the read
        unconditional would be per-poll session churn on a hub that wedges."""
        coord, client = _build(interval=20)
        coord._polls = 1
        asyncio.run(coord._async_update_data())
        self.assertEqual(client.calls.count("hub_status"), 0)

    def test_the_forced_read_happens_once_not_forever(self):
        """One write, one forced read. The flag is cleared inside the branch
        it triggers, so it cannot latch the read permanently on."""
        coord, client = _build(interval=20)
        coord._polls = 1
        coord._force_status = True
        asyncio.run(coord._async_update_data())
        self.assertFalse(coord._force_status)
        asyncio.run(coord._async_update_data())   # 2 % 3 != 0, still skipping
        self.assertEqual(client.calls.count("hub_status"), 1)


if __name__ == "__main__":
    unittest.main()
