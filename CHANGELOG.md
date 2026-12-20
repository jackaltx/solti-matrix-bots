# Changelog

All notable changes to this collection will be documented here.

## [Unreleased]

### Removed
- matrix-watcher (role, script, docs): it was the feedback loop for lint results in
  `#solti-verify`; CI results now reach Matrix through gh-notify in `#solti-ci`. The bot user
  and its rooms are deleted on the homeserver

### Added
- The shared bot pattern in `bot_common.py`: `BotConfig.from_env()`, `load_secret()` /
  `require_secret()`, `load_vault_secrets()` / `load_vault_credentials()` (Vault path
  templates filled from the environment), `matrix_session()` (one saved device per bot),
  `new_client()`, `run_bot()`, `join_room()`, `send_text()`, `is_allowed()`,
  `setup_logging()`, `run()`
- `tests/test_bot_common.py` (stdlib unittest, fake Vault and homeserver) and a CI job
- Inventory vars `vault_matrix_host`, `vault_anthropic_host`; the unit now sets
  `VAULT_ANTHROPIC_HOST`
- `_bot_base` deploy stops before changing the host when a non-Vault bot's secret is unset
  in the deploy shell (an unset one used to render empty and overwrite the working value);
  override with `-e bot_allow_empty_secrets=true`
- brain2 answers real Matrix mentions (`m.mentions`) as well as `@localpart` typed as text
- `bot_common` media helpers, used by salty and card-capture: `fetch_media()` (Matrix download,
  tells the room on failure), `media_key()` / `s3_put()` / `save_media()` (same S3 key layout as
  before), `claude_vision()` (one image + prompt, token stats), `strip_json_fence()`
- `bot_common.require()`: a bot names its packages before importing them; a missing one exits 1
  with one line naming the pip package (replaces each bot's try/except ImportError blocks)

### Changed
- brain2 runs in Vault mode (AppRole `brain2-bot`): MongoDB URI and Anthropic key from Vault,
  Matrix password login on one saved device; no secrets baked from the deploy shell
- matrix-watcher's `MATRIX_BOT_USER_ID` is `@solti-matrix-watcher`, the account its token
  belongs to (was `@matrix-watcher`)
- A refused credential (Vault AppRole login or Matrix password login answering 400/401/403)
  exits 78 (`bot_common.EXIT_AUTH`, `BotAuthError`) and the unit sets
  `RestartPreventExitStatus=78`: no retry loop that trips Vault's user lockout. Vault or the
  homeserver being down still exits 1 and restarts
- card-capture commands are the first word, no slash (voice-friendly): `note [text]` (was
  `/commit`), `rescan` (was `/reextract`), `discard`, `pending`, `event <name>` (2h; the
  trailing hours number is gone), `event clear`, `status`, `help`; `save` and `commit` also
  mean `note`; old slash commands get a hint; other text gets a command reminder only while the
  sender has a card pending
- `card_capture_s3_bucket` / `salty_s3_bucket` replace the shared `s3_bucket` role variable
  (group/host vars apply per host, so two bots on one host got the same bucket)
- salty-bot, card-capture-bot, brain2-bot and matrix-watcher start, read secrets, log in
  and run through `bot_common`; their message handling is unchanged
- Vault mode reuses one Matrix device per bot instead of a password login (and a new
  device) on every start
- No host defaults in code: `VAULT_BOT_HOST` / `VAULT_MATRIX_HOST` / `VAULT_ANTHROPIC_HOST`
  must be set; `vault_bot_host` defaults to the inventory_hostname
- Allowed users: an empty `MATRIX_ALLOWED_USERS` now allows no one in every bot (salty and
  card-capture used to allow everyone); `*` allows everyone on purpose
- The secrets-file fallback for running by hand is the file named by `BOT_SECRETS_FILE`
  (was a fixed path)
- A failed initial sync or room join exits 1, so systemd restarts the bot (some bots used
  to exit 0 or carry on without joining)

## [0.1.0] - 2026-05-05

### Added
- Initial collection release
- `_bot_base` role: shared bot infrastructure (venv, systemd user services, directory setup)
- `matrix_watcher` role: event validation bot using matrix-nio
- `claude_code_bot` role: AI analysis assistant using matrix-nio and Anthropic SDK
- `brain2_bot` role: second brain classifier with MongoDB capture
- State-driven lifecycle: prepare → deploy → verify → remove
- `manage-bot.sh` dynamic playbook generator
- Support for local and remote host deployments
