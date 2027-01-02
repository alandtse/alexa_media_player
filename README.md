[![Validate](https://github.com/alandtse/alexa_media_player/actions/workflows/validate.yaml/badge.svg)](https://github.com/alandtse/alexa_media_player/actions/workflows/validate.yaml)
![semantic_release](https://github.com/alandtse/alexa_media_player/workflows/semantic_release/badge.svg)
[![hacs_badge](https://img.shields.io/badge/HACS-Default-orange.svg)](https://github.com/hacs/integration)
![GitHub all releases](https://img.shields.io/github/downloads/alandtse/alexa_media_player/total)
![GitHub release (latest by SemVer)](https://img.shields.io/github/downloads/alandtse/alexa_media_player/latest/total)

[Alexa Media Player Custom Component](https://github.com/alandtse/alexa_media_player) for homeassistant

# What This Is:

This is a custom component to allow control of Amazon Alexa devices in [Home Assistant](https://home-assistant.io) using the unofficial Alexa API. Please note this mimics the Alexa app but Amazon may cut off access at anytime.

Originally inspired and created by [Keaton Taylor](https://github.com/keatontaylor)

# What It Does:

Allows for control of Amazon Echo products as home assistant media devices with the following features:

- Play/Pause/Stop
- Next/Previous (Track)
- Volume
- Retrieval for displaying in home assistant of:
  - Song Title
  - Artists Name
  - Album Name
  - Album Image

# Features

- Media player controls: play, pause, stop, next/previous, volume, mute,
  shuffle, repeat, Bluetooth source selection and media metadata.
- Send speech, announcements, mobile push notifications and drop-in
  notifications through `notify.alexa_media`.
- Run Alexa routines, skills, sounds and text commands from `play_media`.
- Uncached Home Assistant TTS announcements have a 60-second audio download
  deadline and a 30-second FFmpeg conversion timeout. If either times out,
  the announcement fails without publishing incomplete audio. Cached audio
  skips both steps. For download failures, check that Home Assistant can
  reach the resolved TTS audio URL.
- Next alarm, timer and reminder sensors with dismissal events.
- A switch for each repeating alarm.
- Do Not Disturb, shuffle, repeat and Bluetooth switches; a Bluetooth source
  select; alarm and notification volume. Duplicate Bluetooth source names are
  disambiguated by address, non-source paired entries never share a source
  label, and a label changes when a duplicate is added or removed. Addressless
  duplicates with no distinguishing data follow the snapshot order.
- Ascending alarm switch and alarm sound select.
- Echo temperature, Amazon Indoor Air Quality Monitor sensors and Alexa Guard.
- Amazon Kids child-mode switch, select and binary sensor.
- Optional extended discovery of lights, smart plugs/switches, contact sensors
  and their battery levels through Alexa.
- Echo Show / Echo Dot with clock display power, brightness and adaptive
  brightness controls.
- Restart button for Echo devices that support remote reboot.
- Alexa shopping, to-do and custom lists as to-do lists on the Alexa Account
  device: add, rename, check off and delete items. Changes made by voice or in
  the Alexa app arrive through push while the HTTP2 push connection is up;
  without it they show up with the next poll, within 5 minutes. Disable a list
  entity to stop reading that list. Alexa keeps every completed item, and a list shows its open items
  and the newest completed ones: clearing the completed items removes those,
  and the next older ones show up afterwards.
  Each list also has a diagnostic "last read" sensor, disabled by default: its
  state is the time of the last complete read of the list, which a failed read
  leaves as it is, and its `last_read_items` attribute the item count of that
  read. `older_completed_unread` is true when that read left older completed
  items out. Active items can be reordered in Home Assistant. The order is
  stored locally per account and list; it does not change the order in the Alexa
  app. New and reopened items are appended.
- Button for each enabled Alexa routine.

# Services

| Service                                     | Description                                             |
| ------------------------------------------- | ------------------------------------------------------- |
| `alexa_media.force_logout`                  | Mark one or all accounts for reauthentication.          |
| `alexa_media.restore_volume`                | Restore the previous volume of a media player.          |
| `alexa_media.get_history_records`           | Store recent voice-history records on a media player.   |
| `alexa_media.update_last_called`            | Refresh which Echo received the last voice command.     |
| `alexa_media.enable_network_discovery`      | Re-run Alexa network discovery.                         |
| `alexa_media.amazon_kids_enable`            | Assign an Echo to an Amazon Kids child profile.         |
| `alexa_media.amazon_kids_disable`           | Release an Echo from Amazon Kids.                       |
| `alexa_media.repeat_last_message`           | Repeat the last message sent to a media player.         |
| `alexa_media.create_alarm`                  | Create an alarm on an Echo.                             |
| `alexa_media.update_alarm`                  | Edit an active Echo alarm's schedule.                   |
| `alexa_media.list_alarms`                   | Return cached alarm metadata for one Echo.              |
| `alexa_media.enable_alarm`                  | Turn on an Echo alarm.                                  |
| `alexa_media.disable_alarm`                 | Turn off an Echo alarm without deleting it.             |
| `alexa_media.delete_alarm`                  | Delete an Echo alarm.                                   |
| `alexa_media.skip_next_alarm`               | Skip the next scheduled alarm.                          |
| `alexa_media.get_smart_home_groups`         | Return the smart-home groups and devices of an account. |
| `alexa_media.create_smart_home_group`       | Create a smart-home group (room).                       |
| `alexa_media.rename_smart_home_group`       | Rename a smart-home group.                              |
| `alexa_media.set_smart_home_group_members`  | Replace the devices of a smart-home group.              |
| `alexa_media.delete_smart_home_group`       | Delete a smart-home group.                              |
| `alexa_media.rename_smart_home_device`      | Rename a smart-home device in the Alexa account.        |
| `alexa_media.set_smart_home_device_enabled` | Enable or disable a smart-home device.                  |
| `alexa_media.forget_smart_home_device`      | Remove a smart-home device from the Alexa account.      |
| `alexa_media.discover_smart_home_devices`   | Start an Alexa smart-home device search.                |
| `alexa_media.get_lists`                     | Return an account's Alexa lists, archived ones too.     |
| `alexa_media.create_list`                   | Create a custom Alexa list.                             |
| `alexa_media.rename_list`                   | Rename a custom Alexa list.                             |
| `alexa_media.archive_list`                  | Archive a custom Alexa list, or restore it.             |
| `alexa_media.delete_list`                   | Delete a custom Alexa list.                             |

## Last Called event

AMP fires `alexa_media_last_called_event` after writing the affected media
player states and refreshing the legacy notify targets when available. The
event includes the selected player's `entity_id` and its existing
`last_called` serial, `name`, `timestamp`, `summary`, and `response` fields.

The `alexa_media.update_last_called` action waits for each selected account's
history refresh to finish. It reads directly even if a push probe is pending,
and shares the account's API lock and rate-limit cooldown. During an active
cooldown the action can return without a history read. The background startup
lookup retries a reported throttle up to twice, after the shared cooldown,
without blocking setup. Both paths opt out of AlexaPy RVH HTTP 429 retries
so throttling is raised immediately, while the ten-second history deadline
continues to bound stalled requests. The throttle streak resets only on a confirmed history
page or usable direct lookup result. The action uses
AlexaPy's paginated Last Called lookup and stops at the first result AlexaPy
considers eligible. Manual refresh and push activity
submit independent selections. AMP advances Last Called only when the parent
timestamp is newer than the current selection. Equal timestamps retain the
current selection, including when a response has been revised. A state change
writes player states, refreshes notify targets, and fires the public Last
Called event. Alias changes can reconcile cached states and notify targets
without replaying that event. Awaiting the action does not guarantee Amazon
has made the latest voice interaction available.

AMP uses the alexa-remote2 8.1.1 activity queue. A first or unchanged volume
or EQ push qualifies, as does a push received less than two seconds after the
other type on the same device. Hints use local receipt time. A distinct hint
restarts the debounce using the interval captured at the start of the cycle. The same device/profile hint is coalesced
while that timer is armed.

AMP reads one shared history page per probe, starting 60 seconds before the
oldest hint. AlexaPy may perform transport retries within a single logical page
read. It matches the live queue, including hints received during a read,
by device serial and customer ID. A record must be at most ten seconds older
than the hint. A non-wake record newer than the device watermark (initially 30
seconds before the page is processed) advances that watermark and retires its
hint. Newly discovered meaningful records older than a warm watermark can
still publish individual events within the live hint and initial age bounds. An unresolved queue uses the same captured interval between reads. The shared
miss counter resets on a match and retires only hints covered by the exhausted
read on the third ordinary miss or sixth wake-only miss. Later arrivals can
match the current page or receive their own probe. Hints received during timing
persistence begin a new acquisition cycle.

The default acquisition interval is 3.00 seconds. Five clean first-read
successes reduce the interval by 0.25 seconds. Clean second- and third-read
successes increase it by 0.25 and 0.50 seconds, respectively. The interval
stays between 1.00 and 5.00 seconds. Misses, transport trouble, lock contention
with direct history, and cycles joined by another device/profile do not change
the learner. The Activity Acquisition Interval account diagnostic reports
its current value and last adjustment. The learned interval, previous interval,
and adjustment reason are stored per config entry when the interval changes.
Core restarts and integration reloads restore these values even if the
diagnostic sensor is disabled. The first-probe success streak, hints, and
outstanding requests are not restored. Invalid or missing data falls back to
the default interval.

AlexaPy 1.41.0 supplies the RVH customer ID and masks both customer identifiers
in debug payloads. A missing customer ID cannot match a push hint. The shared
AlexaPy classifier provisionally classifies GENERAL, CIF and
NO_TEXT_OR_AUDIO_STORED
as voice only when a meaningful transcript is present. ROUTINES_3P counts
as activity, not voice, and does not require a transcript. Arbitration,
wake-only, ASR timeouts and unknown types are excluded.

Normalized RVH records can also contain Amazon device names and person
metadata. AMP preserves those records through matching but does not copy
these additional fields into public events, selected state or DEBUG logs.

The same matched records produce individual events oldest first:

| Event                           | Selection                                                  |
| ------------------------------- | ---------------------------------------------------------- |
| `alexa_media_activity`          | Each newly acquired meaningful parent record               |
| `alexa_media_voice_command`     | Each newly acquired eligible voice record (legacy schema)  |
| `alexa_media_last_active_event` | Newest meaningful record, when it advances Last Active     |
| `alexa_media_last_called_event` | Newest eligible voice record, when it advances Last Called |

Last Active exposes `last_active`, `last_active_timestamp`,
`last_active_summary`, `last_active_response`, and
`last_active_utterance_type` on media players. It does not create a notify
target or change the legacy Last Called notify target. Both individual event
streams deduplicate overlapping live pages by parent record key, device serial
and timestamp (serial and timestamp if no key was supplied). A delayed matched
record can emit individual events without moving either latest state backwards. The order across separate requests
depends on when Amazon makes the records available.

Startup, explicit refresh and polling retain the direct historical lookup
and do not replay live Activity events or initialize Last Active. The
direct lookup and live acquisition use the same AlexaPy voice classification;
ROUTINES_3P cannot terminate pagination or advance Last Called.

These rules have the same limits as NR. A non-wake record can retire a hint
even if HA filters the record. A second command that shares a retired hint can
remain unseen until a later push, and a device without its own hint cannot
match another device's. A physical volume or EQ adjustment can qualify and
spend the miss budget without producing a command record. Explicit refresh can
read history independently when it is already available.

### Troubleshooting missing voice activity

An audible Alexa response can occur without a matching record in Review Alexa
History. Check Amazon's history across all devices and profiles, then compare
the command time with AMP's push, probe, and activity-selection logs. If AMP
accepts hints and finishes its retries, an empty page or a page with no eligible
activity can explain why no event was emitted. In an Echo Dot validation trial,
both AMP and an independent client missed the same interaction. A later command
appeared in Amazon history and both clients detected it without an AMP reload.

For live troubleshooting, enable DEBUG for only the acquisition and publication
modules to limit unrelated log traffic:

```yaml
logger:
  logs:
    custom_components.alexa_media.activity: debug
    custom_components.alexa_media.last_called: debug
```

Each probe reports the timestamp, redacted device serial, known utterance type,
eligibility reason and hint-match count for each returned record. Publication
logs distinguish rejected and duplicate records from actual events, and report
whether the latest selections advance or remain unchanged. Cycle summaries show
the attempt of the first publication, retry exhaustion, and whether adaptive
timing accepted the cycle as a sample. Hint-match counts are not unique record
or event counts. These diagnostics omit transcripts, responses, profile IDs,
record keys and device names.

A newly discovered eligible record within the live hint window can emit an
individual event even if a newer interaction on that device has already
been published. Only a record newer than its device watermark can retire
a non-wake hint. That watermark is independent of the parent timestamps
used for account-wide Last Called and Last Active state.
`alexa_media.get_history_records` updates the selected player's `history_records`
only after every account read succeeds. If any account read fails (a connection,
login, or rate-limit error, or no usable response from Amazon), existing records
are preserved rather than replaced by empty or partial history, and the action
raises a Home Assistant error. A successful empty read still clears the records.

`alexa_media.update_last_called` waits for a direct history refresh attempt for
each selected account. An active rate-limit cooldown skips the attempt. Amazon
may still return the previous voice interaction because the latest record is
not yet available in Alexa Voice History. Home Assistant can deliver state and
event updates after the action returns. An unchanged result emits no Last Called
change event.

Automatic Last Called updates fall back to polling when the HTTP/2 stream
disconnects or goes stale. Keepalives count as stream activity, but they
don't reset the ten-minute timeout after the last push command.

## Editing an active alarm

Use the alarm's ID or notification index from the next-alarm sensor's
`sorted_all` attribute. The service checks control permission on the selected
Echo and preserves the alarm's tone or music asset, including radio stations.

```yaml
action: alexa_media.update_alarm
data:
  entity_id: media_player.kitchen_echo
  alarm_id: "<id from sorted_all>"
  time: "08:30:00"
```

`create_alarm` and `update_alarm` accept an optional `sound_id`: a tone ID from
the `sound_ids` attribute of the Echo's alarm sound select, or `MUSIC-<UUID>` for
music that an alarm on the same Echo already uses. Without it, an edited alarm
keeps its sound and a new alarm uses the default.

Omitting `days` or setting `days: null` keeps the existing recurrence and a future one-off date.
If the requested time has passed on the original date, Alexa uses the next
occurrence of that time, which can move the alarm to a later date.
Setting `days: []` schedules the next one-off occurrence of the requested time.
This can move a future alarm to today.
A repeating alarm converted to a one-off keeps its registered Home Assistant
switch while the notification index stays the same. New one-off alarms do not
get a switch.
Individual weekdays and the `today`, `tomorrow`, `weekdays`, `weekends` and
`everyday` presets work as for `create_alarm`. Use each preset alone.

Amazon turns alarms on when it changes their schedule. A disabled alarm is
turned off again after the edit, so its new time must be more than five minutes
ahead. Don't turn the same alarm on in the Alexa app meanwhile. If the action
reports an error, or Home Assistant stops during the edit, check in the Alexa app
that the alarm is off. The action requires the Echo's timezone and a stable alarm ID.
Monthly alarms are unsupported. The action checks the alarm with Alexa
before writing. If the Alexa login changes during this check, refresh the
alarm list and retry the edit. An overlapping action on the same alarm is
rejected while a change is in progress. Wait for it to finish before retrying. Alexa can
return cached data, so wait for the alarm list to
refresh after changes. If a request times out, check the alarm in Alexa
before retrying.

## Smart-home groups and devices

The smart-home services change the Alexa account itself, so a call made by a
user needs a Home Assistant administrator. Calls without a user, such as from
automations and scripts, are allowed too. Each call uses one account: set
`email` when more than one account is set up.

`alexa_media.get_smart_home_groups` returns the groups (rooms) with their `id`,
`name`, `appliance_ids` and `echo_devices`, and the devices with their `endpoint_id`,
`appliance_id` and `name`. Groups list their devices by `appliance_id`, so use
these IDs for `create_smart_home_group` and `set_smart_home_group_members`. The
device services take the `endpoint_id`.

`set_smart_home_group_members` replaces the `appliance_ids` of a group. Read the
group with `get_smart_home_groups` first, keep the IDs that should stay and add
or remove only what should change. Echo devices assigned to the room are not in
`appliance_ids`; they are listed as `echo_devices` and keep their room. Change
the room of an Echo in the Alexa app. Members that `get_smart_home_groups`
cannot list are kept.

```yaml
action: alexa_media.create_smart_home_group
data:
  name: Office
  appliance_ids:
    - "<appliance_id from get_smart_home_groups>"
response_variable: group
```

Alexa does not accept device names with an underscore.
`discover_smart_home_devices` works like the device search in the Alexa app:
Echo devices with a Zigbee hub search as well, so it can add new devices to the
account.

## Lists

The list services change the Alexa account too, with the same rules: a call
made by a user needs an administrator, and `email` chooses the account when
more than one is set up. `rename_list`, `archive_list` and `delete_list` take
either the `entity_id` of a list's to-do entity or a `list_id` from
`get_lists`; a list that was archived before Home Assistant read it has no
entity, so restore it by `list_id`. Alexa does not let the shopping list and
the to-do list be renamed, archived or deleted. Each change reads the list
first and sends its current version, so a list changed in the Alexa app in the
meantime is not overwritten.

`archive_list` archives by default; set `archived: false` to restore a list.
The entity of an archived list is unavailable until the list is restored.
`delete_list` deletes the list and its items and removes its entity; it cannot
be undone.

The list actions are refused for an account that has **Include Alexa shopping
and to-do lists** turned off.

```yaml
action: alexa_media.create_list
data:
  name: Hardware store
response_variable: new_list
```

# Events

- `alexa_media_voice_command`: fired for new voice-history records that pass the
  integration's filters (for example, records from unknown devices are skipped),
  with the command text in `summary` plus `response`, `timestamp`, `serial` and
  `entity_id`.
- `alexa_media_alarm_dismissal_event`: fired when an alarm is dismissed.
- `alexa_media_notification_event`: fired when an alarm, timer or reminder is
  due.

If the outcome of a `delete_timer` request is uncertain, the action reports an error
and holds the affected timer's expiration event until a fresh notification
snapshot reconciles it. If no fresh snapshot arrives within 60 seconds, a held
expiration event is released rather than suppressed indefinitely.

There are no integration-specific conditions.

# Installation and Configuration

Install through HACS or copy the `custom_components/alexa_media` directory to
`<config>/custom_components/alexa_media`, restart Home Assistant, then add the
integration from **Settings > Devices & services**. You need an Amazon account
with access to the Alexa devices. Two-step verification must be enabled with an
authenticator app, and you need the authenticator app key (the setup secret),
not a one-time password.

The **Include Alexa shopping and to-do lists** option is enabled by default.
Disable it in the account's integration options to skip discovery and
synchronization of shopping, to-do and custom Alexa lists, including list API
requests. Other Alexa Media Player functionality remains available.

Detailed configuration options are documented in the
[wiki](https://github.com/alandtse/alexa_media_player/wiki/Configuration).

# Removal

1. Remove the integration from **Settings > Devices & services**.
2. Remove the `alexa_media` custom component directory.
3. Restart Home Assistant.

Removing the config entry normally deletes the login cookie file
`.storage/alexa_media.<email>.cookies` and the runtime entities. If automatic
cleanup fails, delete that file manually to discard the Amazon session.

## Authentication cookie storage

Since alexapy 1.33, authentication cookies are stored in
`<config>/.storage/alexa_media.<account>.cookies` using alexapy's versioned JSON
format (`alexapy.cookies`), replacing the legacy `.pickle` format. Renaming the
file does not convert it to a pickle; companion tools must support the JSON
format to import the session. alexapy can migrate supported legacy cookie files
when loading them.

Removing a config entry deletes its current `.cookies` file. If removal reports
an error, the log identifies the cookie file to delete manually before re-adding
the integration (with the account name obscured). The `force_logout` action marks
accounts for reauthentication; it does not delete their cookie files. Cookie
files contain authentication credentials and should not be shared or attached to
issues.

# Quality scale

This integration declares the Home Assistant **Bronze** quality scale. The
status of every rule is tracked in
[`quality_scale.yaml`](custom_components/alexa_media/quality_scale.yaml), so the
remaining Silver, Gold and Platinum work stays visible. See the
[Home Assistant quality scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/)
for what each tier requires.

# Further Documentation

Please see the [wiki](https://github.com/alandtse/alexa_media_player/wiki)

# Changelog

Please reference the [release history](https://github.com/alandtse/alexa_media_player/releases).

# How to Help

While it'd be nice to have more developers, you can contribute without knowing how to code. You can [file bugs/feature requests](https://github.com/alandtse/alexa_media_player/issues), help answer questions here and on the HA [forums](https://community.home-assistant.io/t/echo-devices-alexa-as-media-player-testers-needed/58639), or you can help with other tasks like [translations](##translations) and updating the [wiki](https://github.com/alandtse/alexa_media_player/wiki).

## Translations

We are now on [Lokalise](https://app.lokalise.com/project/465185555eee18dd537ca6.39714580/). If you're a native speaker, please [join the team](https://app.lokalise.com/public/465185555eee18dd537ca6.39714580/). See [Translations page](https://github.com/alandtse/alexa_media_player/wiki/Translations) for more details.

## Documentation

The [wiki](https://github.com/alandtse/alexa_media_player/wiki) is a group effort to document how to use the component and other useful [automations](https://github.com/alandtse/alexa_media_player/wiki/Examples%3A-Automation). Don't worry about making mistakes as we can revert using the history.

# License

[Apache-2.0](LICENSE). By providing a contribution, you agree the contribution is licensed under Apache-2.0. This is required for Home Assistant contributions.
