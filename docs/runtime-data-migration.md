# Runtime data migration plan

Follow-up to #3771. The Bronze `runtime-data` rule asks for runtime state in
`ConfigEntry.runtime_data`, not in `hass.data`. This integration already sets
`entry.runtime_data = AlexaRuntimeData(...)`, so the hassfest validator passes,
but the account dictionary in `hass.data[DATA_ALEXAMEDIA]["accounts"][email]`
is still the source of truth for most platforms (more than 200 references).

This document is the working plan for the migration. The draft pull request that
contains it is a tracking PR, not a merge candidate until the phases below are
complete.

## Goal

- Per-entry runtime state lives in `entry.runtime_data` only.
- `hass.data` keeps only state that is genuinely shared across entries for the
  same Amazon account, with that exception documented and justified.
- `quality_scale.yaml` can mark `runtime-data` as `done` without a caveat, or
  the rule stays `todo` until the migration lands.

## Phases

1. **Inventory and typed fields**
   - List every per-entry key in the account dictionary.
   - Add the missing fields to `AlexaRuntimeData`, with types and defaults.
   - Add a small compatibility accessor for code that still receives an email
     instead of a config entry.

2. **Make runtime_data the source**
   - Create `AlexaRuntimeData` before the account dictionary is populated.
   - Populate it directly in `async_setup_entry`; keep the account dictionary as
     a temporary read-only view while platforms are migrated.
   - Test setup, reload and unload with one and two entries for the same account.

3. **Migrate platforms one at a time**
   - `alarm_control_panel`, `binary_sensor`, `button`, `light`, `media_player`,
     `notify`, `number`, `select`, `sensor`, `switch`, `todo`, and `services`.
   - Each platform PR replaces account-dictionary reads with
     `entry.runtime_data`, keeps tests green, and removes its `hass.data` use.

4. **Remove the per-entry hass.data storage**
   - Delete the account dictionary for per-entry state.
   - Keep only a shared cross-entry lookup if it is still required, and document
     why it cannot live in a single entry.

5. **Enable the checks**
   - Run hassfest's `runtime-data` validator and the Pylint rules
     (`home-assistant-use-runtime-data`,
     `home-assistant-coordinator-untyped-config-entry`).
   - Update `quality_scale.yaml` and the PR that declares Bronze.

## Tests

- Two entries for the same Amazon account do not share per-entry state.
- Reload and unload remove listeners, tasks and timers from the entry.
- A retired entry cannot write state after unload.
- The shared account lookup, if kept, survives one entry unloading.
- `config_flow` keeps working before an entry exists.

## Risks

- The account cache is shared by every entry for the same Amazon account; the
  migration must keep that behavior or prove it is not needed.
- Reauth and reload paths move data between `entry.data` and `entry.options`;
  runtime data must follow the same ownership rules.
- `config_flow` and setup retries run before a loaded entry has runtime data.
