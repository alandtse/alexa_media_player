# Phase 2 GraphQL live validation

Use a disposable Linux Home Assistant Container with its own configuration directory and a test Amazon account with safe test loads. These instructions use a fresh Home Assistant 2026.11.3 configuration. See the [Home Assistant Container documentation](https://www.home-assistant.io/installation/linux#install-home-assistant-container).

AMP pins published AlexaPy 1.41.0, which includes both GraphQL APIs. Use the
Phase 2 branch and record the exact AMP commit and installed AlexaPy version
with each result.

## Install

1. On a disposable Linux host, run the commands below in a fresh directory.
2. Open the container on loopback, finish onboarding and add Alexa Media Player with the test account. Enable **Extended entity discovery** for lights and plugs.
3. Verify the installed AlexaPy version and both APIs after adding the integration.

```sh
set -eu
git clone --branch draft/graphql-smart-home-control https://github.com/danielbrunt57/alexa_media_player.git amp
git -C amp rev-parse HEAD
mkdir -p ha-phase2-config/custom_components
cp -a amp/custom_components/alexa_media ha-phase2-config/custom_components/
docker run -d --name ha-alexa-phase2   -p 127.0.0.1:18123:8123   --mount "type=bind,source=$PWD/ha-phase2-config,target=/config"   ghcr.io/home-assistant/home-assistant:2026.11.3
```

```sh
docker exec ha-alexa-phase2 python -c 'import alexapy; from importlib.metadata import version; assert version("alexapy") == "1.41.0"; assert hasattr(alexapy.AlexaAPI, "get_entity_state_gql"); assert hasattr(alexapy.AlexaAPI, "set_light_state_gql")'
```

## Live test matrix

Record pass, fail or unsupported for each row. Record marketplace, device model, exact AMP and AlexaPy revisions, UTC timestamps, the Alexa app's displayed values and Home Assistant's observed values. Use a colour-capable bulb for the colour rows.

| Case                      | How to exercise it                                                                                                                              | Observe                                                                                    |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| Echo temperature          | Compare with the Alexa app across several polls and one reload.                                                                                 | Value, units, freshness and availability                                                   |
| Seven AQM metrics         | Compare temperature, humidity, CO, PM2.5, PM10, VOC and AQI individually. Repeat after reload.                                                  | Each value and unit, with a separate result for all seven                                  |
| AQM LED                   | Turn it off and on from HA and repeat from the Alexa app if available.                                                                          | Physical indicator and switch feedback                                                     |
| Smart plug                | Toggle off and on in HA with a safe test load.                                                                                                  | Physical response and switch feedback                                                      |
| Bulb power                | Toggle off and on in HA.                                                                                                                        | Physical response and light feedback                                                       |
| Brightness                | Test zero, intermediate and maximum. Record whether the HA UI converts zero to off.                                                             | Values sent and read back, including integer HA brightness and device-specific clamping    |
| Colour                    | Set two distinct hues and a lower saturation.                                                                                                   | Colour feedback and brightness retained or explicitly updated                              |
| Colour mode               | On a bulb supporting both modes, set a saturated RGB colour, then warm and cool white, then a different saturated RGB colour.                   | Physical output, HA `color_mode` in both directions, and reported kelvin or colour         |
| External changes          | Change plug, light and supported attributes in the Alexa app while HA is idle.                                                                  | HA feedback on the next poll                                                               |
| Post-mutation convergence | Make successive changes, including after integration reload.                                                                                    | Time to confirmed state and any old sample shown after a newer one                         |
| Rejection and offline     | Disconnect a test endpoint and issue a command. Capture any naturally rejected or unsupported command.                                          | HA error, no optimistic state change and no Phoenix retry for the rejected GraphQL command |
| Unmapped device           | If available, toggle a discovered light or plug with no GraphQL endpoint mapping.                                                               | Phoenix control is used directly, with no GraphQL mutation for that entity                 |
| Accounts and recovery     | If a second test account is available, use different devices and reauthenticate one account. Disable and re-enable a test entity during a poll. | Each account and entity retains only its own eligible samples                              |

For zero brightness, distinguish an HA service call that becomes a power-off command from an actual GraphQL brightness payload of zero. The latter is covered by the AlexaPy mock even if the HA frontend converts zero to off.

For a rapid-command smoke test, start at 20% brightness, set brightness to 80%,
then send two colour-only commands in quick succession. Confirm the bulb stays
at 80%. The coordinator cooldown governs refresh scheduling. A completed refresh
can still retain the previous brightness sample. Count the live result as
evidence of stale-sample handling only if the coordinator demonstrably still
holds the 20% sample when each colour command is sent. The
[automated regression tests](../tests/test_graphql_smart_home_control.py)
deterministically hold the sample at 20% and verify that the colour arguments
passed to `set_light_state_gql` specify 80% brightness for both commands,
including when the confirmation refresh raises.

For power and colour commands, compare the Home Assistant state immediately
after Alexa accepts the write and after the coordinator receives a newer
sample. An accepted colour-temperature write should switch HA to
`color_temp` mode even while the coordinator still holds the previous HS
sample. A power-only or colour-temperature command should not establish a new
brightness cutoff unless it also writes brightness. An accepted RGB command
establishes a brightness cutoff even when it inferred the level; a delayed
pre-dispatch poll must not undo that level. A genuinely newer brightness
observation remains eligible, including during the command.

Repeat the rapid-command test after the 15-second requested-state window while
the coordinator still holds the pre-write brightness sample. A colour-only
GraphQL command should keep the accepted brightness until a newer reading
supersedes it. On a dual-mode bulb, also switch from RGB to white and back
using the Alexa app and check that HA follows each external mode change.

When a bulb reports brightness only within its colour property, check that
a colour-only command keeps that level, including zero. Rapid commands to one
light should use the last accepted brightness when building the next colour
payload. A pending confirmation refresh should still allow the next write.
When only one brightness property has a usable timestamp, check that the
latest coordinator poll determines which value the colour-only command uses.
If dispatch and confirmation both fail, Home Assistant should surface the
dispatch error and log the confirmation failure.

GraphQL colour, displayed brightness on mapped colour lights and outgoing
brightness use device timestamps when available.
An untimestamped reading can supersede an accepted write only when its
original poll started after dispatch and it was absent from the pre-write
snapshot. The display TTL does not establish freshness. Nested brightness
keeps the original colour property's observation and retention lifetime even
when temperature wins colour-mode selection.

For displayed and outgoing brightness on mapped colour lights, keep at most
one timestamped and one untimestamped
reading per brightness source, with each reading's own retention lifetime.
Rank timestamped readings by newest device timestamp, then later poll
sequence, then dedicated brightness if both tie. Compare that winner with
the latest untimestamped reading by poll sequence, with dedicated brightness
breaking a tie. For example, nested 50% at device time 20 from poll 1,
untimestamped nested 60% from poll 2, and dedicated 20% at device time 10
from poll 3 always produce 60%, regardless of delivery order. Explicit
brightness always takes precedence. When no eligible or accepted brightness
is available, the pinned AlexaPy API cannot send RGB without specifying a
level. AMP refuses a colour-only command and requests a confirmation refresh;
retry after brightness is known, or provide an explicit brightness. It does
not substitute full brightness or retry through Phoenix.

After authentication recovery or ordinary rediscovery, a partial discovery
response must not route a previously mapped light or plug through Phoenix.
Confirm that a missing control triggers at most three successful incomplete
discovery snapshots per recovery episode (the initial omission and two
automatic retries). The control remains unavailable and non-writable afterward, but unrelated
devices no longer require full discovery each poll. A later independently
requested discovery may restore the mapping. Newly missing controls have
their own retry budget, and never-mapped devices remain eligible for Phoenix.
Authentication changes retire old control
samples immediately; a replacement endpoint must not inherit old power, colour
or brightness. Confirm that a Phoenix command already in flight does not
publish its acknowledgement to a newly mapped GraphQL endpoint.

## Abbotsford HAOS smoke test

Use only `light.alexa_test_bulb` (Alexa Test Bulb, Sengled Z01-A19NAE26,
paired directly with an Echo Zigbee hub). The combined development build
already installed on Abbotsford cannot establish a result for this PR.
Obtain separate approval before installing, restarting, or controlling
the bulb. Record the exact candidate SHA, compare the running component
with the candidate, and record the installed AlexaPy version. Keep its
published pin for the candidate test.

1. Check discovery under the current `amazon.ca` login. Confirm a unique
   GraphQL endpoint and the bulb's power, brightness, and temperature
   capabilities. Record a redacted mapping and the initial physical state.
2. Turn the test bulb on and off from HA. Check the GraphQL operation,
   acknowledgement, physical result, and subsequent coordinator readback.
3. Set two distinct brightness levels and switch between supported warm
   and cool temperatures. Record requested, physically observed, and
   coordinator-reported values. Check that HA stays in temperature mode.
4. Change power, brightness, and temperature in the Alexa app. Refresh HA
   and check that newer readback supersedes accepted state from earlier HA
   commands.
5. Send rapid successive brightness and temperature changes from HA. Check
   local dispatch order, accepted-state publication, and convergence to the
   observed endpoint state. Restore the starting state when finished.

RGB and smart-plug control require other devices. Keep these paths covered
by the automated suite.

## Diagnostics and evidence

- Record the command time and collect only the surrounding lines from the disposable container. For example, retrieve recent logs locally with `docker logs --since 5m ha-alexa-phase2`. Use normal logging first and enable integration debug logging only while reproducing a specific failure.
- Share a hand-redacted excerpt with HTTP method, path, status, GraphQL operation name, error code, and command-to-feedback latency. Replace endpoint, appliance, device, account and serial IDs with consistent labels. Remove email addresses, cookies, tokens, CSRF fields, authorization headers, credentials, request or response bodies, and any login or proxy URLs containing query strings. Keep HA backups, diagnostics bundles and Amazon login files private. Unrelated devices may independently poll Phoenix. Attribute requests to the tested endpoint and operation before concluding that a retry occurred.
- Linux regression tests use mocked device responses. The [US report](https://github.com/alandtse/alexa_media_player/issues/3705#issuecomment-7228471047) supplies observed Phoenix 403 evidence. Existing clients corroborate the proposed [GraphQL command shapes](https://github.com/johnccarroll/homebridge-alexa-sync/tree/bcefdd00f8e4615fa06f6793fd7d22fb823c0d7c/src/providers/alexa), while AMP's AQM LED supplies the instance-specific precedent. Record successful live results only from the exact combined revisions and account tested.

## Rollback

Stop the test container with `docker stop ha-alexa-phase2`. Preserve its config and private logs if needed. To return the disposable instance to a previously working version, start a fresh container with the prior AMP release and a matching pretest config backup, without the draft integration files. Restore the config only into the disposable instance. If no prior working version exists, leave the test instance stopped or create a clean published-build comparison.
