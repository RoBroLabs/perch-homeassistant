# Perch for Home Assistant: developer notes

## Development

Needs Python 3.14 (Home Assistant 2026.9 needs 3.14.2 or later).

```
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements_test.txt
.venv/bin/pytest -q
```

CI runs the tests against pinned Home Assistant versions (2026.8, 2026.9 and 2026.10 today) and re-runs them monthly. New versions are added by hand when the test tools support them. `protocol/` is a pinned copy of the Perch app's protocol and is not edited here.

See [AGENTS.md](../AGENTS.md) for working rules.

## How the code is laid out

The integration is in `custom_components/perch/`. A TV pairs over HTTP (`views.py`), then keeps one WebSocket open (`endpoint.py`) and sends `perch/*` commands (`commands.py`). `scope.py` decides what each TV may see and use.

| File | What it does |
|---|---|
| `__init__.py` | Sets up and unloads the entry, keeps one device per TV and revokes removed TVs. |
| `config_flow.py` | Adding Perch, pairing a TV, per-TV setup and the options. |
| `views.py` | The pairing and WebSocket web addresses. |
| `pairing.py` | The pending pairing and the rate limits, held in memory. |
| `access.py` | Who may connect: home network only, unless Home Assistant Cloud is allowed. Pairing is always home network only. |
| `endpoint.py` | One TV's WebSocket connection: authentication, frames and closing. |
| `commands.py` | What each command does. |
| `scope.py` | One TV's rooms, lights, cameras, scenes, doorbell and door access, and the manifest sent to it. |
| `hub.py` | Pushes to the TV: doorbell, light states and manifest changes. |
| `moods.py` | Dims the lights while something plays and puts them back. |
| `door.py` | Unlocking the door. |
| `notify.py` | Messages to the household's phones. |
| `crypto.py` | Pairing, authentication and door cryptography. |
| `words.py`, `words.json` | The words for the four-word check. |
| `runtime.py`, `const.py` | Shared state for the entry, and constants. |
| `strings.json`, `translations/` | Interface text. Keep `strings.json` and `translations/en.json` the same. |

Tests are in `tests/`. The fixtures that set up a house with paired TVs are in `tests/test_endpoint.py`, fake lights are in `tests/fakes.py`, and `tests/schema.py` checks messages against `protocol/`.

## Moving the repository

The `OWNER` file is the single source of the GitHub owner name. After transferring the repository on GitHub, run `python3 scripts/set_owner.py NEWOWNER`, then `python3 scripts/check_owner.py` (CI runs it too), and commit the result. Do not edit owner names by hand.

## Licence

MIT. See [LICENSE](../LICENSE). Third-party material, including the word list used for the four-word check, is listed in [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md).
