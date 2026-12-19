# Testing local Alexa list ordering

The repository's `.devcontainer` provides Python 3.13 and Poetry. After opening
the checkout in the devcontainer, run:

```sh
bash tests/setup.sh
poetry install
poetry run pytest tests/test_todo.py tests/test_todo_order.py
```

The tests mock Alexa and do not require Amazon credentials. The normal CI suite
and pre-commit hooks should also pass before submitting changes.

## Separate Home Assistant instance

For interactive testing, use a separate Home Assistant installation, not a
production configuration. For example, on a machine with Docker:

```sh
mkdir -p "$HOME/.local/share/alexa-ha-test"
docker run -d --name alexa-ha-test --restart=no \
  -p 127.0.0.1:8124:8123 \
  -v "$HOME/.local/share/alexa-ha-test:/config" \
  -v "$PWD/custom_components/alexa_media:/config/custom_components/alexa_media:ro" \
  ghcr.io/home-assistant/home-assistant:stable
```

Run this from the repository root and open <http://localhost:8124>. Complete
Home Assistant onboarding, add Alexa Media Player, and use a disposable custom
Alexa list. The Home Assistant configuration contains account credentials and
cookies: keep it private and never commit or share it. Restart the container
after changing integration Python files with `docker restart alexa-ha-test`.

Check that moving active items, refreshing the browser, reloading the
integration, and restarting Home Assistant preserve the Home Assistant order.
Add an item in each app, rename an item, and complete and reopen another; check
the resulting order and confirm that Alexa's order was not changed. The live
checks require an authenticated account and should be done separately from the
automated tests.
