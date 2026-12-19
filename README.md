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
- Next alarm, timer and reminder sensors with dismissal events.
- A switch for each repeating alarm.
- Do Not Disturb, shuffle, repeat and Bluetooth switches; a Bluetooth source
  select; alarm and notification volume.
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
  items out.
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
| `alexa_media.update_alarm`                  | Edit an existing Echo alarm's schedule.                 |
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

`alexa_media.update_last_called` waits for a direct history refresh attempt for
each selected account. An active rate-limit cooldown skips the attempt. Amazon
may still return the previous voice interaction because the latest record is
not yet available in Alexa Voice History. Home Assistant can deliver state and
event updates after the action returns. An unchanged result emits no Last Called
change event.

## Editing an existing alarm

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

Omitting `days` keeps the existing recurrence and a future one-off date.
If the requested time has passed on the original date, Alexa uses the next
occurrence of that time, which can move the alarm to a later date.
Setting `days: []` schedules the next one-off occurrence of the requested time.
This can move a future alarm to today.
Individual weekdays and the `today`, `tomorrow`, `weekdays`, `weekends` and
`everyday` presets work as for `create_alarm`. Use each preset alone.

After an edit, wait for the alarm list to refresh before editing again.
If Alexa omits the alarm ID, Home Assistant can still show
a newer schedule by index. Editing requires a stable ID in both the cached
alarm and the fresh Alexa response, even when selecting by index. Check the alarm in Alexa if the ID stays missing.
If the request times out, verify the schedule in Alexa and Home Assistant.
After a timeout, lost response or refusal without an HTTP status, the
service accepts a read showing the requested schedule or another changed
schedule. If only the original schedule returns, the service requires two
reads, the last at least a minute after the failure, before allowing another
edit or enable. After an acknowledged edit,
two reads of the original schedule can also indicate a reversion.
The same waiting period applies to repeated observations of a different
corrected OFF schedule without an ID. The last
must be at least five minutes after the acknowledgement. This is a recovery
heuristic because Amazon does not distinguish cached results from reversions. A dismissal alone does not
confirm the schedule. Avoid reloading the integration during a write. Reloading clears local
coordination. Pending OFF retries stop when the account reloads, but Amazon
may still apply a request already sent. Verify the alarm in Alexa after a reload.
An older background poll cannot replace the updated list.
Monthly alarms (`P1M`) cannot be edited, even with explicit days.
Wait for the next-alarm sensor to show the new time before relying on its
events. The service result confirms the request before that sensor refresh.
Retry an enable after any outstanding cancellation has finished.
Editing requires the Echo's timezone. Before writing, the service checks the
alarm against AlexaPy and rejects a detected change or an unavailable list.
Amazon may return cached data. After changing an alarm in the Alexa app,
wait until Home Assistant shows that change before editing. A stale ON
record can reactivate an alarm. The account shares a read cooldown, so
external or unacknowledged cancellations may reach sensors late. Avoid
editing near a ring deadline, especially when automations rely on it.
Automatic display recovery waits for alarm writes to finish. Once the reload
is queued, wait for the integration to return before editing or enabling.
Converting a repeating alarm to a one-off keeps its existing switch.
Legacy repeating alarms without an ID use their notification index until
an ID appears. A saved ID can preserve switch settings, but commands
targeting that ID wait for Alexa to confirm it again after an index-only
observation. A switch bound to that ID becomes unavailable in the meantime.
Automations using it cannot silence the alarm. Use Alexa or verify the
current index before disabling directly. Editing and deleting require a confirmed ID even when selecting
by index. An explicit index allows immediate cancellation when the latest
list contains that position without conflicting identities. If the alarm
is visible only in cached history, wait for a refresh or use the Alexa app.
Enabling or skipping by index requires a current schedule at that position.

An alarm-only refresh can still publish timer and reminder changes on the
same Echo. If a notification push lacks a recognized type, Home Assistant
waits for the next read before applying either group on that Echo. During
that delay, an automation can miss a short timer or fire for a cancelled one.
Before downgrading, restore the repeat days of converted alarms and back up
the entity registry. Older versions remove switches for one-off alarms.
Editing, enabling and skipping share a lock per alarm. After editing, wait
for the new schedule to appear before skipping the next occurrence. During a schedule edit, Home
Assistant retains the last known state of that alarm while it remains listed.
Disabling takes priority. An acknowledged cancellation updates Home Assistant
immediately if the original alarm snapshot is still current. Otherwise wait
for the refresh. A cancellation during a schedule write is repeated after
that write. If a timed-out write reaches Amazon after a later cancellation,
it may reactivate the alarm. Verify OFF in Alexa after a lost response.
The integration cannot distinguish a delayed write from a manual activation.
If an enable and disable overlap, verify the final status before relying on a
new enable. A delayed cancellation can also override that later request.
A lost cancellation response also triggers a refresh.
During an overlapping edit, disable confirms the immediate request. If both
subsequent OFF attempts fail, the edit reports the failure and Home Assistant
fires `alexa_media_alarm_restore_failed` with `entity_id` and the notification
index in `alarm_id`. Check the alarm in Alexa before relying on its state.
If AlexaPy suppresses the verification read, the service waits ten seconds
and retries once. A second unavailable result stops the edit.

After a confirmed cancellation while a schedule edit is still pending or
after a superseded enable, a cached active result can briefly disagree
with Alexa. Home Assistant keeps the alarm off until it sees OFF or observes
ON twice, the last time at least a minute after cancellation.

Amazon activates an alarm when updating its schedule. For a disabled alarm,
the service subsequently turns it off again, including after an uncertain
update response. Cancellation is retried once on failure. A confirmed deletion stops
retries. A rate-limited edit needs no compensating cancellation. All edits
require a new ring time more than five minutes in the future because a
concurrent disable can arrive while an active alarm is being edited. The service reserves
at least two minutes for cancellation and reports late confirmation even if the request
succeeds. After two failed attempts, it warns that the alarm may be enabled.
Check that alarm in the Alexa app before retrying. Updating a disabled alarm
is a two-request operation and cannot guarantee its disabled state during an
Amazon outage or a Home Assistant shutdown between requests.
AlexaPy targets both edits and cancellations by notification index.
If Amazon reassigns that index after verification, an edit can change the
replacement alarm and activate it with the original alarm's sound. Even if
the edit reaches the right alarm, the separate OFF request for an initially
disabled alarm can silence a replacement. The same risk applies to the final
OFF when a disable overlaps an enable. A visible replacement stops restoration.
A missing alarm or an unconfirmed identity also stops the final OFF, including retries after
an edit. Home Assistant reports that the alarm may still be enabled. Check
the alarm in Alexa immediately. If an index-only alarm gains
an ID during the operation, Home Assistant cannot distinguish it from a
replacement and reports that restoration failed. Check Alexa immediately.
If Amazon reuses an index before
Home Assistant sees the change, the request cannot check the alarm ID on the
server. Avoid deleting and recreating an alarm during these operations.
Verify the final state in Alexa after overlapping enable and disable requests.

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

# Events

- `alexa_media_voice_command`: fired for new voice-history records that pass the
  integration's filters (for example, records from unknown devices are skipped),
  with the command text in `summary` plus `response`, `timestamp`, `serial` and
  `entity_id`.
- `alexa_media_alarm_dismissal_event`: fired when an alarm is dismissed.
- `alexa_media_notification_event`: fired when an alarm, timer or reminder is
  due.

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
