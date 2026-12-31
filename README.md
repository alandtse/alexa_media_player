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

## Alexa mobile app notifications

The independently addressable Android Alexa app endpoints support push
notifications via `notify.alexa_media` with `data.type: push`.

Spoken notifications (`tts` and `announce`) and `dropin_notification` are
not supported for Alexa mobile app endpoints (Android or iOS). Android TTS
was observed only when Alexa was in the foreground on an unlocked phone;
AMP cannot reliably determine those conditions. Amazon's Alexa app also
does not offer the mobile endpoint as a routine announcement destination.
iOS endpoint discovery and push delivery have not been validated.

Use push explicitly instead. AMP does not automatically convert spoken
messages to push, and exclusive delivery to one mobile app on a shared
Amazon account has not been established. The legacy notification action
shares its target list across notification types; selecting a mobile app
for an unsupported type raises an error, including in mixed-device calls.
Mobile endpoints remain eligible for Last Called.

Android alarm sensors and the cached alarm list are read-only: legacy alarm
write actions are not supported for promoted mobile endpoints or projected
alarm records. Use the Alexa app to change those alarms. Amazon Kids
write actions also reject mobile app endpoints.

Android playback state comes from device-addressed events. Account-scoped
track metadata is correlated by matching media ID and a pinned metadata
session; Amazon does not supply a verified endpoint/session mapping in the
observed payloads. Delayed metadata for another run of the same track can
therefore be misattributed.

Mobile timer reads depend on notification push hints. New hints are retried
within a bounded 120-second window; sustained throttling can prevent discovery
until another push arrives. Persisted IDs with an unexpired saved deadline are
revalidated after restart. Timers created while AMP is offline cannot be
enumerated, and timers extended while offline are not recovered if their saved
deadline has already passed at restart. Expiry events are
based on last verified runs; cancellation confirmed before expiry suppresses
the event, but a delayed or failed confirmation can leave the result uncertain.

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
