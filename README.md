> **About this fork**
>
> This repository is a fork of [Sujeom/tapo-h500-local-recordings](https://github.com/Sujeom/tapo-h500-local-recordings).
> We maintain our own version numbers and release schedule. The same version number
> in both projects may refer to different features and fixes.
>
> **Development build 0.131.0** · [Versioning and maintenance](docs/fork.md)

> **H500 recording fixes** - [Settings, defaults and compatibility notes](docs/recording-fixes.md) · [Local storage, cleanup and automatic limits](docs/recording-fixes.md#local-camera-storage) · [Recorder optimization and test results](docs/recording-fixes.md#recorder-optimization)

<img src="https://raw.githubusercontent.com/Sujeom/tapo-h500-local-recordings/main/brand/logo.png" alt="Tapo H500 Local Recordings" width="380">

Home Assistant integration for a Tapo H500 HomeBase. Browse, download and
automate the hub's recordings, entirely over your LAN.

Gives you a camera and an event entity per doorbell, automatic downloads with
thumbnails, eight dashboard cards, a calendar of everything it saw, and hub
controls such as the siren.

> **Work in progress.** Reverse engineered against one setup (firmware `1.3.20`,
> two TD21 doorbells). Entity ids are frozen and held by a test, so an
> automation you write today keeps working; a change to one is a deliberate act
> with a migration attached. There is no live view — see
> [docs/limitations.md](docs/limitations.md).

## What it is for

Four things people actually do with it:

- **Keep the footage the hub would throw away.** The H500 loop-records and
  evicts the oldest clips when it fills. This downloads the ones that mattered
  into Home Assistant, with retention you choose, protecting doorbell presses
  separately from motion — so a busy afternoon of the cat cannot evict the
  press that was the whole point.
- **Be told who is at the door, not that something moved.** The hub recognises
  faces and this puts a name on them, so an automation can greet somebody you
  know and alert on somebody you do not. It can tell a delivery from a
  neighbour walking past, and somebody waiting at the door from somebody
  passing it.
- **Run the whole thing with the internet unplugged.** No cloud account is
  contacted, at setup or ever. Block the hub at the router and everything on
  this page still works.
- **Find one recording without scrubbing an app.** A calendar of everything
  the hub saw, a picture of the day in one image, a media browser filtered by
  what triggered each clip, and eight dashboard cards.

## Local only, by design

The point of this integration is running the hub and cameras **without
giving them internet access**. Everything it does happens on your LAN —
control on `443`, downloads on `8800` — and it never commands the hub to
contact TP-Link: no cloud checks, no telemetry, nothing. The "TP-Link cloud
password" asked for at setup is only used to derive the local
media-encryption key; no cloud account is contacted.

Block the hub and cameras from the WAN freely. Two things to know when you
do:

- **Leave NTP (UDP 123) open if you can.** A hub that cannot set its clock
  drifts, and recordings get filed under the wrong day.
  `sensor.<hub>_clock_offset` shows the drift either way.
- **Turn the auto-upgrade switch off** (`switch.<hub>_automatic_firmware_updates`) — it
  cannot fetch anything without internet, and disabling it stops the hub
  trying on its schedule. The firmware `update` entity only reads what the
  hub already knows and shows "up to date" on a blocked hub, which is the
  truth: no update is coming to an offline device.

## Install

**HACS** → three-dot menu → **Custom repositories** → this repo's URL, category
**Integration** → install → restart Home Assistant.

Not on GitHub, or installing by hand? Clone it on the Home Assistant machine and
run `./tools/install-to-ha.sh /config`, passing whichever directory holds
`configuration.yaml`. Restart afterwards.

## Set up

**Settings → Devices & services → Add integration** → **Tapo H500**.

| Field | Notes |
| --- | --- |
| H500 IP address | Must be reachable from Home Assistant |
| Camera account username | Use `admin` — **not** your TP-Link email |
| Camera account password | |
| TP-Link cloud password | Only derives the local media-encryption key |
| Seconds between activity checks | `2`. This is the whole notification delay |

> **`admin`, not your email.** The hub refuses the cloud email with an error
> indistinguishable from a lockout, so a wrong username here looks exactly like
> a hub that has stopped responding.

Downloads use TCP port `8800`. Don't expose it to the internet.

## Then what

- **Notifications:** import the
  [blueprint](blueprints/automation/tapo_h500/notify_on_detection.yaml) —
  **Settings → Automations → Blueprints → Import**, then paste its URL. Pick
  your cameras, your notify service, and which detections matter. It names
  anyone you have named — "Alice rang the Front Doorbell" — says what happened
  and where, then replaces itself with that event's photograph once the hub has
  finished recording. Turn on **Only notify when there is a photograph** if you
  would rather have one notification with a picture than two, the first without
  — it costs the immediate buzz, since the hub is still recording when the
  detection fires. A plain YAML version is in
  [`examples/`](examples/notify-person-pet-doorbell.yaml) if you would rather
  edit it directly.
- **Faces:** **Configure → Name faces** lists every face the hub has
  recognised, with a link to their photo so you can see who the number is, how
  often and where it saw them, and a box to type a name into — or use the
  **Name this face** button on the faces card. Names are stored on the hub, so
  every card and sensor uses them, and each named face gets sensors for when
  they were last seen and at which camera. The hub keeps one id per person
  across every camera, so a trail of sightings follows them from door to door.
  There is a `tapo_h500.name_face` action too, for automations.
- **Name from the phone:** an alert about an unrecognised face carries a
  **Name this face** button — type a name where you are looking at their photo.
- **Night alerts:** an unfamiliar face between 22:00 and 06:00 gets a
  high-importance channel, so it sounds different from a daytime delivery.
- **Archiving:** `tapo_h500.export_recording` copies a clip somewhere
  retention cannot reach. The destination must be in `allowlist_external_dirs`.
- **Search:** `tapo_h500.find_face` returns every recording someone appears in.
- **Direction:** tell it which camera is nearest the street
  (**Configure → Camera layout**) and a recognised person moving between
  cameras reads as *approaching* or *leaving* — warning before the doorbell.
- **Prompts:** a face the hub keeps seeing but you have not named turns up as a
  repair notice, so regulars get named instead of staying numbers.
- **Everyone at once:** `sensor.<hub>_people_seen_recently` lists who has been
  seen just now, who has been seen today, and who has not — instead of five
  sensors and five timestamps to compare by eye. Named for what it knows: not
  being seen is not evidence of being out.
- **One person, one entity:** the hub clusters the same face more than once.
  Give both clusters the same name and they merge — one sensor, one arrival,
  and a joined-up trail, which is the only way a direction can be worked out
  when the gate and the door were recognised as different people.
- **Ask it:** "who was at the door?" and "what happened today?" work in Assist.
- **Summaries:** call `tapo_h500.daily_summary` from an automation for a digest
  — a service, not a schedule, so nothing arrives unless you ask for it. It
  also returns `highlights`: what was *different* about the day, and usually
  nothing at all, which is the point. Assist leads with the same lines.
- **Captions:** `tapo_h500.describe_recording` asks a vision model what is in a
  clip. Nothing is sent anywhere unless you name an agent.
- **Bug reports:** the integration's three-dot menu offers **Download
  diagnostics** — firmware version, hub state, detection counts and what the
  hub says about each camera's second lens, with no credentials, camera names
  or timestamps in it.
- **Hub settings it reads:** firmware and hardware version on the device page,
  the hour the hub installs updates, and whether it reboots itself on a
  schedule — which is what a gap in recordings usually turns out to be.
- **Unusual activity:** each camera flags an hour that stands out against its
  own recent rate, so a busy street and a back gate are judged separately. Set how
  far above that counts under **Configure → Unusual activity**.
- **In one word:** `sensor.<camera>_activity` — quiet, active, busy or
  unusual — instead of joining a count, a flag and a timestamp up by eye.
- **Do something about it:** a second
  [blueprint](blueprints/automation/tapo_h500/respond_to_activity.yaml) turns
  the lights on, sounds the siren and announces who is at the door. Quiet by
  default: an unrecognised face at night only, and no siren until you pick one.
- **Quiet for an hour:** `tapo_h500.snooze` mutes notifications for a set time
  without disabling the automation. Nothing stops recording.
- **Arrivals:** `tapo_h500_arrival` fires once per named person per day, on
  their first sighting — not the twelfth time they cross the front camera.
- **One notification per visitor:** `tapo_h500_visit` fires once when somebody
  arrives, not once per recording. Four minutes at the door is sixteen clips,
  and sixteen notifications about one person is why people mute integrations.
  Two doorbells watching the same path still fire once between them. A third
  [blueprint](blueprints/automation/tapo_h500/announce_a_visit.yaml) is built
  on it, with a strangers-only filter and an after-dark gate.
- **Waiting, and circling:** a sensor for an unrecognised face that has stayed
  more than three minutes, and one for somebody who came back to a camera they
  had already passed.
- **It works out the layout:** **Configure → Camera layout** arrives already
  filled in — people walk from the street to the door, so whichever camera sees
  them first is the one nearer the street. Change anything that looks wrong;
  nothing is stored until you submit.
- **Calendar:** every detection in the Calendar panel, read from the hub, so
  scrolling back to last Tuesday actually shows last Tuesday.
- **The day at a glance:** `image.<camera>_today` tiles the day's frames into
  one picture.
- **It heals itself, if you let it:** both of the hub's known recording
  failures are cured by a reboot and nothing else, so **Configure →
  "Restart the hub automatically when its recording service fails"** closes
  the loop — at most once every six hours, announced in the log and as a
  `tapo_h500_auto_restart` event. Off by default. A fourth
  [blueprint](blueprints/automation/tapo_h500/watch_health.yaml) sends the
  rest to your phone: a camera gone quiet against its own routine (charge
  it — no reboot fixes a flat battery), storage about to overwrite, and
  the auto-restart having happened.
- **Watchdogs:** a camera that has gone quiet judged against its own rhythm
  — a busy doorbell silent for three hours is flagged in hours, not after a
  day — plus a forecast of when the hub will start overwriting. The hub's
  media service is health-checked every fifteen minutes with one
  unauthenticated TCP exchange, and the known "recordings stop serving until
  a reboot" state raises a repair notice before anyone misses a photograph;
  three failed downloads in a row raise one too. `tools/check-media.py
  <host>` asks the same question from a terminal.
- **Somebody at the camera:** the hub's tamper alarm raises a repair notice
  naming the camera and the time, instead of a sensor that clears after 30
  seconds and is only ever seen by someone who happened to be looking.
- **Backups:** `tapo_h500.backup_names` hands back the face names, camera
  layout and every setting you chose — the things a hub cannot reproduce.
  A [weekly automation](examples/weekly-name-backup.yaml) is in
  `examples/`, next to [casting the doorbell clip to a
  display](examples/cast-last-clip.yaml) seconds after the press.
- **Download what matters:** pick which detections are worth the disk instead
  of choosing between presses and everything — a road-facing camera fills a
  drive with traffic, and the clips people go back for have a person in them.
- **History:** each camera gets a `binary_sensor` per detection — motion,
  person, animal, unfamiliar face, tampering — on for 30 seconds after the
  hub reports it, so activity appears on a history graph and can be used as an
  automation *condition*.
- **Automations:** the doorbells appear under **Device** triggers — *When a
  person is detected*, *was rung*, *saw an unfamiliar face* — so no templates
  are needed. The worked-out signals are there too: someone waiting, a likely
  delivery, a circuit of the house, an arrival, and a visit beginning.
- **Cards:** add a card, search **Tapo**. All eight have a visual editor,
  including one grouped by person rather than by camera.
- **Statistics:** busiest hour, people seen and unfamiliar-face counts per
  camera, plus a hub health sensor — all recorded for long-term graphs.
- **Visitors, not clips:** `sensor.<camera>_visits_24h` counts people rather
  than recordings — one person waiting four minutes files sixteen of those —
  and carries the day's shape hour by hour as an attribute.
- **Clips:** **Media → Tapo H500**, by camera and date — and by what is in
  them: Doorbell presses, People, Vehicles and Pets folders over the whole
  downloaded archive. For dual-lens recordings, MP4 conversion saves a
  separate **lens 2** file when available. Both files can share the same audio.
  [MP4 audio recovery](docs/recording-fixes.md#mp4-audio-recovery-and-video-only-fallback)
  tries AAC before falling back to silent video for the affected lens.
  MPEG-TS keeps both video tracks
  in one file with a thumbnail for each lens. See the
  [dual-lens playback notes](docs/recording-fixes.md#dual-lens-recordings).
- **Keep that one:** the photo notification carries a **Save clip** button —
  one press downloads that exact recording, and manual downloads are never
  pruned.
- **One "days to show" for every card:** set it once under **Configure**;
  any card without its own picks it up.
- **Settings:** the integration's **Configure** page.

## Removing it

**Back up your face names first**, if you have any. They live on the config
entry and go with it — months of opening photographs to work out who a
twelve-digit number is, gone in one click. Call
`tapo_h500.backup_names` and keep what it hands back; `tapo_h500.restore_names`
pastes it straight back in later. The same backup carries the camera layout
and every setting you typed.

Then:

1. **Settings → Devices & services → Tapo H500 → the three dots → Delete.**
   That closes the hub login, removes the devices and entities, and takes the
   face names, the camera layout and the settings with it.
2. **Your recordings stay.** They are under
   `<media>/tapo_h500/<camera>/<date>/`, where `<media>` is Home Assistant's
   `local` media directory — so `/media/tapo_h500/front_doorbell/2026-08-12/`
   for a camera called Front Doorbell. Deleting them is your decision, not the
   uninstaller's: destroying somebody's footage because they removed an
   integration would be indefensible. Delete the folder yourself if you want
   the space back.
3. **Remove the dashboard resource.** Settings → Dashboards → three-dot menu →
   Resources, and delete the one pointing at
   `/tapo_h500_static/tapo-h500-card.js`. The integration adds it and cannot
   remove it once it has been unloaded.
4. **Uninstall from HACS**, then restart Home Assistant.

Reinstalling gives you the recordings back untouched — they are found by path,
not by an index — and everything else comes from the backup.

## Docs

| | |
| --- | --- |
| [reference.md](docs/reference.md) | Every entity, card option and action |
| [troubleshooting.md](docs/troubleshooting.md) | When something stops working, by what you see |
| [recording-fixes.md](docs/recording-fixes.md) | Recording fixes, compatibility notes and [Swedish language support](docs/recording-fixes.md#swedish-translation) |
| [limitations.md](docs/limitations.md) | What doesn't work, and what's verified |
| [protocol-notes.md](docs/protocol-notes.md) | The reverse-engineering evidence |
| [architecture.md](docs/architecture.md) | Which module does what, and which ones go together |

MIT. Depends on the separately distributed MIT-licensed `pytapo`. Not
affiliated with TP-Link; the `brand/` artwork is original to this project.
