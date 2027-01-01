# H500 recording fixes

This branch is based on Tapo H500 Local Recordings 0.129.0.

## Recorder optimization

Home Assistant records attribute changes even when the main state stays
the same. Previously, a poll could create history entries just because
the latest image or the last camera activity was a few seconds older.

The integration now reports three elapsed times in completed minutes.
The units and entity IDs stay the same.

| Value | Reported unit | Example after 95 seconds |
| --- | --- | --- |
| Latest event image, `frame_age_seconds` | seconds | 60 |
| Camera inactivity, `silent_seconds` | seconds | 60 |
| Media service health, `media_healthy_for` | hours | 1/60 |

Automations reading these values may see up to 59 seconds of rounding.
Use `frame_taken` for the precise image timestamp. Polling, event dispatch,
camera silence checks and the media watchdog still use the original timing.
No Recorder exclusions or configuration changes are required.

### Test results

On one Home Assistant installation with MariaDB, seven entities (the latest
image and inactivity sensor for each of three cameras, plus one hub health
sensor) produced **395 history entries before the change and 16 after it**
in separate two-minute samples. That is about **96% fewer entries** for
these entities. This short measurement does not predict total database
size or daily savings.

All 180 targeted integration tests passed, including a regression test
that distinguishes two events in the same minute. Five separate notification
tests passed with a simulated mobile service. After restart, all three
configured cameras were registered for notifications. No new camera event
occurred during the post-restart sample, so delivery to a physical phone
remains unverified.

## Local camera storage

Use **Developer Tools → Actions** to run `tapo_h500.storage` as a Home
Assistant administrator. It requires a single configured H500 with the
integration loaded. The action reads the local `tapo_h500` directory under
Home Assistant's configured local media root. It does not contact the hub
or delete recordings on the hub.

### Inspect disk usage

```yaml
action: tapo_h500.storage
data:
  mode: stats
```

The response lists totals and a breakdown by camera folder. `bytes` counts
videos and JPEG images. Subtract `video_bytes` to get image bytes. Metadata
and filesystem overhead are excluded. Both lenses and both video formats
for the same start time in the same folder count as one clip. Cameras that
share a folder also share its totals.

### Review before deleting

```yaml
action: tapo_h500.storage
data:
  mode: preview
  days: 7
  videos: true
  previews: false
  legacy: false
```

- Choose 1, 3, 7, 14 or 30 days based on the recording start time. To
  restrict the selection, pass a `folder` value returned by `stats`.
- `videos` selects recordings together with the other lens, thumbnails
  and metadata. `previews` selects standalone thumbnails without video.
- New downloads have an `.origin` marker. Manually downloaded clips are
  protected. Older unmarked videos are excluded unless you set `legacy`
  to true. **That option may include older manual downloads.**
- Review `preview.bytes`, `preview.clips`, `preview.videos` and
  `preview.images`. To permanently delete the selected local copies, repeat
  the same request with `mode: clean` and put the returned `preview.token`
  in the top-level `token` field under `data`. If the selection has changed,
  run a fresh preview. Check `removed_bytes` and `failed` afterwards.

### Set an automatic limit

```yaml
action: tapo_h500.storage
data:
  mode: limit
  limit: 0
```

The default is **0 (off)**. Set 5, 10 or 20 for a shared limit in decimal
GB. Enabling this allows unattended deletion. The integration checks the
limit on a successful poll about once an hour, removing the oldest eligible
automatic downloads first. The existing per-camera count setting is separate.

The limit is a target. Manual and unmarked recordings, standalone previews
and protected events still count toward usage. The size policy skips them,
as well as active downloads, recently written files and folders that cannot
be matched to a configured camera. Usage can therefore stay above the limit.

## Automatic downloads and notification previews

Open **Tapo H500 Local Recordings > Configure > Settings**. These controls
apply to automatic downloads. Manual requests still start immediately.

- **Automatic download delay (seconds)** defaults to 30. The next poll
  after the delay starts the download. If the hub extends a recording,
  the wait follows the new end time. Choose 0 to disable or up to 300 seconds.
- **Check recording length** is on by default. FFmpeg checks the duration
  of each TS video track before conversion and each output MP4 before
  saving. Each track must also pass the configured duration check.
- **Duration tolerance (seconds)** defaults to 3. Choose 0–5 seconds.
  Each track is compared with the hub's indexed duration. The same
  tolerance applies when checking existing files for repair.
- **Automatic retries per clip** defaults to three additional attempts.
  Polls normally retry after 30, 60 and 120 seconds. A confirmed hub recovery
  can release a retry sooner. Choose 0 to disable retries.
- **Repair short recordings from the last 24 hours** is off by default.
  With length checks enabled, turning it on or reloading the integration
  scans existing recordings matching the download filters and format once.
  A short file stays in place until its replacement passes the checks.
  Cameras sharing a download folder are skipped.

Notification previews can be requested while the timer runs. During an
active transfer the preview endpoint serves a cached JPEG if available.
Without a cached frame it can still return HTTP 404 to avoid opening a
second media session on the hub.

The download warning lists distinct clips and total attempts across affected
cameras. Each camera's counters reset after its next successful automatic download.

## Media health and recovery

A completed manual or automatic download clears stale media and restart
warnings on the next poll. A successful background clip check also counts.
An older port check cannot override a more recent successful download.
After an automatic hub restart the integration allows three minutes for
startup before evaluating new failures. During an outage it checks again
after a minute when the media connection is idle. The six-hour restart
cooldown remains in force.

## Swedish translation

Select **Svenska** in your Home Assistant profile to view the integration's
setup and settings in Swedish. The translation also covers entity names,
detection types, automation triggers, repair notices and error messages.

The [Swedish language file](../custom_components/tapo_h500/translations/sv.json)
covers all entries in the English translation for this version.
The translation tests check that both files use the same keys and preserve
placeholders such as `{camera}` and `{hours}`.

## Dual-lens recordings

Turn off **Convert downloads to MP4** to keep both video tracks in the
original MPEG-TS file. On each new download, FFmpeg extracts a JPEG for
each available lens. For example, `193638.ts` can have two previews,
`193638.jpg` and `193638.lens2.jpg`. Download older TS clips again while
they are still on the hub to generate the second preview.

Both `tapo_h500.download_recording` and `tapo_h500.list_recordings` expose
an optional `second_lens` object for saved clips. For TS, its `url` points
to the same file, `thumbnail` points to the second JPEG, and `video_index`
is `1`. The index is zero-based and counts only video tracks. A player
must support track selection to display the second lens. Listing checks
local files and does not request new previews from the hub.

With MP4 conversion enabled, a successful second-track conversion creates
a separate `.lens2.mp4` file. Its URL and thumbnail are available under
`second_lens`, and the media browser lists it as **lens 2**.

## Compatibility with Tapo Control

The integration pins PyTapo to 3.4.46 so it can share the same dependency
version as Tapo Control versions that require that release. The H500
handshake uses its own AES helper for hub-specific responses. Other PyTapo
sessions in the same Home Assistant process continue to use the stock
helper.

## MP4 audio recovery and video-only fallback

Enable **Convert downloads to MP4** to save each lens as a separate video.
Both files can use the same microphone recording. No extra setting is needed.

For each lens, FFmpeg first tries to copy the video into MP4 and convert
the audio. If conversion fails or the result fails a decoding check, the
integration supports G.711 A-law (0x90, 8 kHz) and μ-law (0x91, 16 kHz)
in single-lens and dual-lens recordings. When available, it uses the packet timestamps to align the audio
and encodes it as AAC alongside H.264 video at 15 fps.

A stream table can advertise audio even when a clip contains no audio packets.
In that case there is no recorded sound to recover.

If audio recovery is unavailable or fails, FFmpeg tries a video-only MP4.
Every conversion attempt must pass a decoding check before the file is saved.
With automatic length checks enabled, a missing second MP4 from a dual-track TS triggers a retry before either file is published.

The `tapo_h500.download_recording` response reports `recovered_audio: true`
for successful audio recovery or `video_only: true` for the silent fallback.
Check the top level for lens 1 and `second_lens` for lens 2. These flags
describe the conversion attempt. Existing files are unchanged.

## Optional FFmpeg verification after automatic downloads

Open **Tapo H500 Local Recordings → Configure → Settings** and find
**Verify automatic downloads with FFmpeg**. The check is on by default.
Turn it off to retain fully transferred files even when FFmpeg would
reject them during the post-download decoding check. This can help with
TS recordings whose video plays but whose audio cannot be decoded. A
download still needs to finish successfully, and MP4 conversion always runs its own
decoding checks.

## Optional shared-folder warning

**Warn when cameras share a download folder** is on by default, per hub.
Turning it off clears the existing repair notice as soon as the setting
is saved and skips the check on later polls. Cameras with matching folder
names still share storage, so recordings can show up under either camera.
