# _bot_base

Shared base role used by all Matrix bots in this collection. Handles common infrastructure so individual bot roles stay focused on their specific logic.

## What it does

- Creates shared bot data directories
- Sets up a shared Python virtual environment
- Installs per-bot Python requirements into the venv
- Deploys bot scripts as systemd user services
- Manages service lifecycle (start, stop, enable, disable)

## States

| State | Action |
|-------|--------|
| `prepare` | One-time setup: directories, venv creation |
| `present` | Deploy and start the systemd service |
| `absent` | Stop and remove the service (data preserved) |
| `verify` | Check service status and recent logs |

## `bot_properties` contract

Each bot role defines a `bot_properties` dict in its `defaults/main.yml`. `_bot_base` consumes it:

```yaml
bot_properties:
  root: "my-bot"                          # directory name under data_dir
  name: "my-bot.service"                  # systemd unit name
  script_name: "my-bot.py"               # script filename
  data_dir: "{{ real_user_dir }}/matrix-bots"
  bot_dir:  "{{ real_user_dir }}/matrix-bots/my-bot"
  venv_dir: "{{ real_user_dir }}/matrix-bots/venv"
  requirements:
    - "matrix-nio>=0.25.2"
  environment:
    MATRIX_HOMESERVER_URL: "{{ matrix_homeserver_url }}"
  secrets:
    - MY_BOT_TOKEN
```

Secrets are resolved from the shell environment at deploy time via `lookup('env', name)` and written into the systemd service unit.

With `vault_approle: true` the unit carries no secrets. It carries the AppRole credential
paths and the Vault path keys instead, and the bot reads its secrets from Vault at startup:

```yaml
  vault_approle: true
  vault_bot_host: "{{ vault_bot_host | default(inventory_hostname) }}"
  vault_matrix_host: "{{ vault_matrix_host | default('') }}"
  vault_anthropic_host: "{{ vault_anthropic_host | default('') }}"
```

`vault_matrix_host` and `vault_anthropic_host` come from the inventory (`group_vars/all.yml`);
the deploy stops with a clear message if one is empty.

## The bot pattern (`files/bot_common.py`)

`_bot_base` also deploys `bot_common.py` to `<data_dir>/common/`, next to every bot's own
folder. It holds everything bots used to copy from each other, so a bot's script holds only
what makes it different: its handlers and its own storage.

| A bot writes | `bot_common` gives it |
|---|---|
| `VAULT_SECRETS`: which Vault paths fill which env vars | `BotConfig.from_env()`: homeserver, room, bot user, checked |
| its event handlers (`client.add_event_callback`) | `load_vault_credentials()`: AppRole login, secrets into the environment, Matrix login on one saved device |
| an optional `on_ready(room_id)` (recover state, start timers) | `require_secret()` / `load_secret()`: env first, then `BOT_SECRETS_FILE` when run by hand |
| its startup banner | `new_client()`, `run_bot()`: initial sync, join by alias or ID, listen, close |
| | `is_allowed()`: deny by default; `*` allows everyone on purpose |
| | `send_text()`: plain text, optional length cap, never raises |
| | `setup_logging()`, `run(main)`: one log format; config errors exit 1 with one line |
| | `get_db()`, `get_s3()`, `ensure_bucket()`, `estimate_cost()`, `new_stats()` |
| | media: `fetch_media()` (tells the room on failure), `save_media()` (S3 key `[prefix/]YYYY/MM/<id>.<ext>`), `claude_vision()`, `strip_json_fence()` |
| | `require("nio", ...)`: missing packages exit 1 with one line, before the bot's imports |

A minimal bot:

```python
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'common'))
import bot_common

bot_common.require("nio")

from nio import RoomMessageText

bot_common.setup_logging()
VAULT_SECRETS = [("infrastructure/{anthropic_host}/anthropic", {"api_key": "ANTHROPIC_API_KEY"})]
TOKEN_ENV = "MY_BOT_TOKEN"

async def main():
    cfg = bot_common.BotConfig.from_env()
    device_id = None
    if bot_common.vault_mode():
        device_id = bot_common.load_vault_credentials(cfg, VAULT_SECRETS, TOKEN_ENV)["device_id"]
    client = bot_common.new_client(cfg, bot_common.require_secret(TOKEN_ENV), device_id)

    async def on_message(room, event):
        if event.sender != cfg.bot_user_id and bot_common.is_allowed(event.sender):
            await bot_common.send_text(client, room.room_id, f"heard: {event.body}")

    client.add_event_callback(on_message, RoomMessageText)
    await bot_common.run_bot(client, cfg.room)

if __name__ == "__main__":
    bot_common.run(main)
```

**Vault path templates** use `{bot_host}`, `{matrix_host}`, `{anthropic_host}` and `{bot_name}`,
filled from `VAULT_BOT_HOST`, `VAULT_MATRIX_HOST`, `VAULT_ANTHROPIC_HOST` and `VAULT_BOT_NAME`
(set by the template above). There are no host defaults in code: a missing one stops the bot
with an error naming the variable. The Matrix password is read from
`infrastructure/{matrix_host}/synapse/bots/<bot localpart>`.

**One device per bot.** In Vault mode the access token and device ID are saved in
`.matrix-session.json` (mode 0600) in the bot's folder. A restart reuses the token while the
homeserver accepts it; a fresh password login reuses the saved device ID. Delete the file to
force a new device.

Tests: `python3 -m unittest discover -s tests -v` from the collection root (stdlib only).
