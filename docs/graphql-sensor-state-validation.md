# GraphQL smart-home sensor polling validation

Alexa Media Player uses the account's latest successful discovery to map Echo
temperature and air-quality sensor entities to GraphQL endpoint IDs. The
snapshot is kept in memory by the account coordinator and rebuilt when the
login object changes. Failed rediscovery keeps the current login's snapshot.
Partial state responses preserve the original sample timestamps for metrics
missing from the reply.

Published AlexaPy 1.40.0 provides the GraphQL state API and is pinned by AMP.
Discovery responses without endpoint IDs still use Phoenix. Guard, lights,
switches, and standalone contact and battery sensors also use Phoenix in Phase 1.

## Validation

Install the locked dependencies with Poetry and run the focused tests and the full suite in an isolated environment.

```sh
poetry install
bash tests/setup.sh
poetry run pytest -q tests/test_alexa_entity.py tests/test_update_data_timeout.py tests/test_aqm_led.py tests/test_sensor.py
poetry run pytest -q tests
```

For affected-account testing, compare temperatures and individual AQM metrics
with the Alexa app across multiple polls, then repeat after reload and a
network discovery retry. Include an unaffected account and a setup with two
accounts if available. Share marketplace, device type, and observed behavior
with [AMP #3705](https://github.com/alandtse/alexa_media_player/issues/3705).
