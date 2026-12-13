# Runtime data migration

Follow-up to #3771. The Bronze `runtime-data` rule asks for runtime state in
`ConfigEntry.runtime_data`, not in `hass.data`. This document describes the
completed migration in #3773.

## Result

- Every per-entry value lives in `entry.runtime_data` as an
  `AlexaRuntimeData` instance.
- Nothing in `custom_components/alexa_media` reads or writes
  `hass.data[DATA_ALEXAMEDIA]["accounts"]`.
- Platforms, services, the coordinator, diagnostics and the config flow obtain
  an account through `helpers.get_account`, `helpers.get_account_or_none`,
  `helpers.iter_accounts` or `helpers.iter_account_runtime_data`, all of which
  read `ConfigEntry.runtime_data`.
- `AlexaRuntimeData` keeps typed fields for the shared values and a mapping
  facade (`data["key"]`, `data.get`, `data.setdefault`, `data.pop`) for values
  that only one platform owns. The facade stores those values on the runtime
  record, never in `hass.data`.

## What stays in `hass.data`

Only state that is not owned by a config entry remains under
`hass.data[DATA_ALEXAMEDIA]`:

- `services`: the domain service registry, registered once for the lifetime of
  Home Assistant.
- `config_flows`: in-progress flow bookkeeping keyed by email/URL.
- `notify_service`: the domain notification service.
- `metrics`: the per-run boot/API collector.

## Cross-reload display state

Home Assistant deletes `ConfigEntry.runtime_data` on every successful unload,
including the unload half of a reload. The automatic display-reload budget and
the serials whose probe is still unresolved have to outlive a reload to stop a
failing probe from reloading the entry forever, so
`display._DISPLAY_RELOAD_BUDGET` and `display._DISPLAY_PENDING` keep them keyed
by entry id. Both are cleared when the entry is removed; the budget is also
released when its timer never dispatched.

## Lifecycle

- `async_setup_entry` creates `AlexaRuntimeData` before the account is used and
  assigns it to `entry.runtime_data`. A setup retry reuses the existing record,
  so relogin listeners and the last login object survive `ConfigEntryNotReady`.
- `async_unload_entry` stops display polling, cancels notification, last-called
  and service tasks, cancels timers and drops relogin listeners before Home
  Assistant detaches the runtime record.
- `async_remove_entry` stops recovery state and closes the retained login even
  when Home Assistant skipped `async_unload_entry` for an entry in
  `SETUP_RETRY` or `SETUP_ERROR`.
- `update_listener` refreshes the effective options on the runtime record and
  reloads only when a value changed.
- Reauth updates the runtime login and checks that the record belongs to the
  entry being reauthorized.

## Tests

`tests/test_runtime_data.py` covers setup, a second entry, reload, unload,
removal, setup retry, service eligibility, config-flow reuse before an entry
loads and the mapping facade. The display, cookie-cleanup, update-listener,
todo, connectivity, notification and platform suites run against the runtime
record as well.
