# GraphQL smart-home sensor polling validation

Alexa Media Player uses the account's latest successful discovery to map Echo
temperature and air-quality sensor entities to GraphQL endpoint IDs. The
snapshot is kept in memory by the account coordinator and rebuilt when the
login object changes. Failed rediscovery keeps the current login's snapshot.
Partial state responses preserve the original sample timestamps for metrics
missing from the reply.

Published AlexaPy 1.40.0 provides both GraphQL APIs and is pinned by AMP.
Mapped Echo temperatures, AQM entities, lights, and smart switches use GraphQL. Without a usable mapping or the
required APIs, lights and smart switches continue to poll through Phoenix.
Guard and standalone contact and battery sensors remain on Phoenix.

Light and smart switch writes use GraphQL when current account discovery
provides one unambiguous endpoint. Unmapped devices use legacy Phoenix
control. Conflicting endpoint IDs raise a mapping error. A rejected GraphQL
dispatch is reconciled without a Phoenix retry.

[AlexaPy !541](https://gitlab.com/keatontaylor/alexapy/-/merge_requests/541)
addresses a transport issue separately from AMP. In
[authenticated amazon.ca testing](https://gitlab.com/keatontaylor/alexapy/-/merge_requests/541#note_4400676814),
Phoenix POST and PUT returned HTTP 403 with the hardcoded `DNT: 1` header
and HTTP 200 when the header was omitted. Physical bulb control was
confirmed under those conditions. Results may differ for other accounts and
request configurations. AMP continues to pin AlexaPy 1.40.0.

## Validation

Install the locked dependencies with Poetry and run the focused tests and the full suite in an isolated environment.

```sh
poetry install
bash tests/setup.sh
poetry run pytest -q tests/test_alexa_entity.py tests/test_update_data_timeout.py tests/test_aqm_led.py tests/test_sensor.py tests/test_graphql_smart_home_control.py
poetry run pytest -q tests
```

For affected-account testing, compare temperatures and individual AQM metrics
with the Alexa app across multiple polls, then repeat after reload and a
network discovery retry. Include an unaffected account and a setup with two
accounts if available. Share marketplace, device type, and observed behavior
with [AMP #3705](https://github.com/alandtse/alexa_media_player/issues/3705).
