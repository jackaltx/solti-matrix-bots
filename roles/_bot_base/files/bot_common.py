"""
bot_common — the shared bot pattern for solti-matrix-bots.

Deployed by _bot_base into <data_dir>/common/, a fixed sibling of every bot's own
<data_dir>/<bot-name>/ directory. Bots import it with a relative sys.path bootstrap:

    import sys, os
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'common'))
    import bot_common

What a bot gets from here, so its own file holds only what makes it different:

    bot_common.setup_logging()
    cfg = bot_common.BotConfig.from_env()            # MATRIX_HOMESERVER_URL / ROOM_ID / BOT_USER_ID
    if bot_common.vault_mode():                      # VAULT_ROLE_ID_FILE set by the role
        session = bot_common.load_vault_credentials(cfg, VAULT_SECRETS, token_env="MY_BOT_TOKEN")
    token = bot_common.require_secret("MY_BOT_TOKEN")
    client = bot_common.new_client(cfg, token, device_id=...)
    client.add_event_callback(...)                   # the bot's own handlers
    await bot_common.run_bot(client, cfg.room, on_ready=...)

    if __name__ == "__main__":
        bot_common.run(main)                         # one clear error line and exit 1 on bad config

Inside handlers: bot_common.is_allowed(sender), await bot_common.send_text(client, room_id, body).
Media (Matrix → S3 → Claude): fetch_media(), save_media(), claude_vision(), strip_json_fence().

Before its third-party imports a bot calls bot_common.require("nio", "anthropic", ...), so a
missing package stops it with one clear line instead of a traceback.

Vault paths are templates filled from the environment the role sets, never from defaults
baked into code: {bot_host} ← VAULT_BOT_HOST, {matrix_host} ← VAULT_MATRIX_HOST,
{anthropic_host} ← VAULT_ANTHROPIC_HOST, {bot_name} ← VAULT_BOT_NAME. A missing one stops the
bot with an error that names the variable.

Matrix login in Vault mode keeps one device per bot: the token and device ID are saved in a
0600 file next to the bot script and reused while the homeserver accepts them; a fresh
password login reuses the saved device ID instead of creating a new device.

Extracted 2026-08-21 (Mongo/S3/cost helpers) and 2026-12-19 (startup, secrets, Vault, Matrix
session, run loop) from code duplicated across the bots. Deploy-injected on purpose, not a
pip package. Only stdlib is imported at module level; pymongo, boto3 and nio are imported
inside the functions that need them.
"""

import base64
import importlib.util
import json
import logging
import os
import re
import string
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger(__name__)


# ── Startup: errors, logging, config ─────────────────────────────────────────────

# Import name → the pip package that provides it, for the error message.
_PACKAGES = {"nio": "matrix-nio", "bson": "pymongo", "pymongo": "pymongo",
             "anthropic": "anthropic", "boto3": "boto3"}


def require(*modules: str) -> None:
    """Exit 1 with one line naming the missing packages. Call before the bot's own imports."""
    missing = [m for m in modules if importlib.util.find_spec(m) is None]
    if missing:
        pkgs = ", ".join(_PACKAGES.get(m, m) for m in missing)
        print(f"Error: Python package(s) not installed: {pkgs} "
              f"(the role installs them into the bot's venv)", file=sys.stderr)
        sys.exit(1)


class BotStartupError(RuntimeError):
    """A configuration or credential problem that stops the bot before it listens."""


class CredentialRefused(RuntimeError):
    """Vault or the homeserver answered and said no (HTTP 400/401/403) — not an outage."""


class BotAuthError(BotStartupError):
    """
    A credential was refused. Restarting can't fix it, and retrying a refused login every
    few seconds trips Vault's user lockout, so run() exits EXIT_AUTH and the unit's
    RestartPreventExitStatus stops systemd from restarting.
    """


EXIT_AUTH = 78   # EX_CONFIG; bot.service.j2 sets RestartPreventExitStatus=78


LOG_FORMAT = '%(asctime)s | %(levelname)s | %(message)s'


def setup_logging(level: int = logging.INFO) -> None:
    """The one log format every bot uses (journald adds host and unit)."""
    logging.basicConfig(level=level, format=LOG_FORMAT, stream=sys.stderr,
                        datefmt='%Y-%m-%d %H:%M:%S')


def run(main) -> None:
    """
    Run a bot's async main(). A BotStartupError ends it with one clear log line and exit 1,
    so systemd's Restart=on-failure applies; a BotAuthError exits EXIT_AUTH, which the unit
    does not restart; Ctrl-C exits 0.
    """
    import asyncio
    try:
        asyncio.run(main())
    except BotAuthError as e:
        logger.error(f"Startup failed, credentials refused (not restarting): {e}")
        sys.exit(EXIT_AUTH)
    except BotStartupError as e:
        logger.error(f"Startup failed: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(0)


@dataclass(frozen=True)
class BotConfig:
    """The three settings every bot needs, from the environment the role writes."""
    homeserver_url: str
    room: str            # room alias (#name:domain) or room ID (!id:domain)
    bot_user_id: str     # @localpart:domain

    REQUIRED = ('MATRIX_HOMESERVER_URL', 'MATRIX_ROOM_ID', 'MATRIX_BOT_USER_ID')

    @classmethod
    def from_env(cls) -> "BotConfig":
        missing = [name for name in cls.REQUIRED if not os.getenv(name)]
        if missing:
            raise BotStartupError(f"required environment not set: {', '.join(missing)}")
        return cls(os.environ['MATRIX_HOMESERVER_URL'], os.environ['MATRIX_ROOM_ID'],
                   os.environ['MATRIX_BOT_USER_ID'])

    @property
    def localpart(self) -> str:
        return self.bot_user_id.lstrip('@').split(':')[0]


def state_file(name: str) -> str:
    """A path for bot state, in BOT_STATE_DIR or else next to the running bot script."""
    base = os.getenv('BOT_STATE_DIR') or os.path.dirname(os.path.abspath(sys.argv[0]))
    return os.path.join(base, name)


# ── Secrets from the environment ─────────────────────────────────────────────────

def load_secret(name: str) -> str | None:
    """
    A secret from the environment (where the role's systemd unit puts it), or else from the
    file named by BOT_SECRETS_FILE (lines `export NAME=value` or `NAME=value`), for running a
    bot by hand. Returns None when not found.
    """
    value = os.getenv(name)
    if value:
        return value
    path = os.getenv('BOT_SECRETS_FILE', '')
    if path and os.path.isfile(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line.startswith('export '):
                    line = line[len('export '):].lstrip()
                key, sep, val = line.partition('=')
                if sep and key.strip() == name:
                    return val.strip().strip('"\'') or None
    return None


def require_secret(name: str) -> str:
    """load_secret, or a BotStartupError naming the missing secret."""
    value = load_secret(name)
    if not value:
        raise BotStartupError(f"{name} not found (environment or BOT_SECRETS_FILE)")
    return value



# ── Vault AppRole auth ───────────────────────────────────────────────────────────

def vault_approle_auth(
    vault_addr: str | None = None,
    role_id_file: str | None = None,
    secret_id_file: str | None = None,
) -> str:
    """
    Exchange AppRole credentials for a short-lived Vault token.

    Reads from env vars when args are omitted:
        VAULT_ADDR           — Vault HTTP/HTTPS address
        VAULT_ROLE_ID_FILE   — path to file containing the role-id
        VAULT_SECRET_ID_FILE — path to file containing the secret-id

    Returns the client_token string. Raises RuntimeError on failure.
    """
    addr = vault_addr or os.getenv('VAULT_ADDR', '')
    if not addr:
        raise RuntimeError("VAULT_ADDR not set and vault_addr not provided")

    rid_file = role_id_file or os.getenv('VAULT_ROLE_ID_FILE', '')
    sid_file = secret_id_file or os.getenv('VAULT_SECRET_ID_FILE', '')
    if not rid_file or not sid_file:
        raise RuntimeError("VAULT_ROLE_ID_FILE and VAULT_SECRET_ID_FILE must be set")

    with open(rid_file) as f:
        role_id = f.read().strip()
    with open(sid_file) as f:
        secret_id = f.read().strip()

    payload = json.dumps({"role_id": role_id, "secret_id": secret_id}).encode()
    req = urllib.request.Request(
        f"{addr.rstrip('/')}/v1/auth/approle/login",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
        token = body["auth"]["client_token"]
        logger.info("Vault AppRole auth successful")
        return token
    except urllib.error.HTTPError as e:
        detail = e.read().decode()
        e.close()
        cls = CredentialRefused if e.code in (400, 401, 403) else RuntimeError
        raise cls(f"Vault AppRole login failed ({e.code}): {detail}") from e


def vault_kv_read(vault_token: str, kv_path: str, vault_addr: str | None = None) -> dict:
    """
    Read a KV v2 secret. kv_path is relative to the mount, e.g. 'runtime/<bot_host>/<bot>/mongodb'.
    Returns the data dict (the inner `data.data` layer). Raises RuntimeError if not found.
    """
    addr = vault_addr or os.getenv('VAULT_ADDR', '')
    url = f"{addr.rstrip('/')}/v1/kv/data/{kv_path}"
    req = urllib.request.Request(url, headers={"X-Vault-Token": vault_token})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
        return body["data"]["data"]
    except urllib.error.HTTPError as e:
        detail = e.read().decode()
        e.close()
        raise RuntimeError(f"Vault read failed for {kv_path} ({e.code}): {detail}") from e


# ── Vault paths and secrets into the environment ─────────────────────────────────

VAULT_PATH_VARS = {
    'bot_host':       'VAULT_BOT_HOST',
    'matrix_host':    'VAULT_MATRIX_HOST',
    'anthropic_host': 'VAULT_ANTHROPIC_HOST',
    'bot_name':       'VAULT_BOT_NAME',
}

MATRIX_PASSWORD_PATH = "infrastructure/{matrix_host}/synapse/bots/{localpart}"
MATRIX_SESSION_FILE = ".matrix-session.json"


def vault_mode() -> bool:
    """True when the role deployed AppRole credentials (VAULT_ROLE_ID_FILE is set)."""
    return bool(os.getenv('VAULT_ROLE_ID_FILE'))


def vault_path(template: str) -> str:
    """
    Fill a Vault path template from the environment, e.g.
    "runtime/{bot_host}/{bot_name}/mongodb". Every placeholder must be set; there are no
    built-in host defaults.
    """
    fields = {f for _, f, _, _ in string.Formatter().parse(template) if f}
    unknown = fields - VAULT_PATH_VARS.keys()
    if unknown:
        raise BotStartupError(f"Vault path '{template}' has unknown placeholders: {', '.join(sorted(unknown))}")
    values, missing = {}, []
    for field in sorted(fields):
        env = VAULT_PATH_VARS[field]
        value = os.getenv(env, '')
        if value:
            values[field] = value
        else:
            missing.append(env)
    if missing:
        raise BotStartupError(
            f"Vault path '{template}' needs {', '.join(missing)} "
            f"(set from the bot role's vault_* variables in the inventory)")
    return template.format(**values)


def load_vault_secrets(spec, vault_token: str | None = None) -> str:
    """
    Read each Vault path in spec and put the named fields into os.environ, so the rest of the
    bot reads secrets the same way in Vault mode and in env mode.

        spec = [
            ("runtime/{bot_host}/{bot_name}/mongodb", {"uri": "BRAIN2_MONGODB_URI"}),
            ("infrastructure/{anthropic_host}/anthropic", {"api_key": "ANTHROPIC_API_KEY"}),
        ]

    Logs in with AppRole unless vault_token is given. Returns the Vault token.
    """
    if vault_token is None:
        try:
            vault_token = vault_approle_auth()
        except CredentialRefused as e:
            raise BotAuthError(f"Vault AppRole login refused: {e}") from e
        except Exception as e:
            raise BotStartupError(f"Vault AppRole login failed: {e}") from e
    for template, fields in spec:
        path = vault_path(template)
        try:
            data = vault_kv_read(vault_token, path)
        except Exception as e:
            raise BotStartupError(f"Vault read failed for {path}: {e}") from e
        for field, env in fields.items():
            if field not in data:
                raise BotStartupError(f"Vault secret {path} has no field '{field}'")
            os.environ[env] = str(data[field])
        logger.info(f"Vault: {path} → {', '.join(fields.values())}")
    return vault_token


def load_vault_credentials(cfg: BotConfig, spec, token_env: str) -> dict:
    """
    Vault mode in one call: the secrets in spec into os.environ, then a Matrix session from
    the bot's password at MATRIX_PASSWORD_PATH, on the bot's saved device. The access token
    is also put in os.environ[token_env]. Returns the session dict (user_id, device_id,
    access_token, homeserver).
    """
    vault_token = load_vault_secrets(spec)
    path = vault_path(MATRIX_PASSWORD_PATH.replace('{localpart}', cfg.localpart))
    try:
        password = vault_kv_read(vault_token, path)['password']
    except Exception as e:
        raise BotStartupError(f"Vault read failed for {path}: {e}") from e
    try:
        session = matrix_session(cfg.homeserver_url, cfg.bot_user_id, password,
                                 state_file(MATRIX_SESSION_FILE),
                                 device_name=os.getenv('VAULT_BOT_NAME') or cfg.localpart)
    except CredentialRefused as e:
        raise BotAuthError(f"Matrix login refused for {cfg.bot_user_id}: {e}") from e
    except Exception as e:
        raise BotStartupError(f"Matrix login failed for {cfg.bot_user_id}: {e}") from e
    os.environ[token_env] = session['access_token']
    return session


# ── Matrix login with a saved device ─────────────────────────────────────────────

def _http_json(url: str, payload: dict | None = None, token: str | None = None,
               timeout: int = 15) -> dict:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def matrix_password_login(homeserver_url: str, user_id: str, password: str,
                          device_id: str | None = None, device_name: str | None = None) -> dict:
    """
    Password login. Passing a known device_id logs in on that device instead of creating a
    new one. Returns the login response (access_token, device_id, user_id).
    """
    payload = {
        "type": "m.login.password",
        "identifier": {"type": "m.id.user", "user": user_id},
        "password": password,
    }
    if device_id:
        payload["device_id"] = device_id
    if device_name:
        payload["initial_device_display_name"] = device_name
    try:
        body = _http_json(f"{homeserver_url.rstrip('/')}/_matrix/client/v3/login", payload)
    except urllib.error.HTTPError as e:
        detail = e.read().decode()
        e.close()
        cls = CredentialRefused if e.code in (400, 401, 403) else RuntimeError
        raise cls(f"Matrix login failed ({e.code}): {detail}") from e
    logger.info(f"Matrix login successful for {user_id} (device {body.get('device_id')})")
    return body


def matrix_login(homeserver_url: str, user_id: str, password: str) -> str:
    """Password login returning only the access token. Each call creates a new device;
    bots should use matrix_session() instead."""
    return matrix_password_login(homeserver_url, user_id, password)["access_token"]


def matrix_whoami(homeserver_url: str, access_token: str) -> dict | None:
    """The token's owner ({user_id, device_id}), or None if the homeserver rejects the token."""
    try:
        return _http_json(f"{homeserver_url.rstrip('/')}/_matrix/client/v3/account/whoami",
                          token=access_token)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            e.close()
            return None
        raise


def _read_json(path: str) -> dict:
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_private_json(path: str, data: dict) -> None:
    """Write JSON readable only by the owner (0600), replacing the file atomically."""
    directory = os.path.dirname(path) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.tmp-')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def matrix_session(homeserver_url: str, user_id: str, password: str,
                   session_file: str, device_name: str | None = None) -> dict:
    """
    A Matrix session that reuses one device across restarts.

    1. If session_file holds a token for this homeserver and user that the homeserver still
       accepts (whoami), reuse it: no login, no new device.
    2. Otherwise log in with the password, on the saved device ID when there is one.
    3. Save {homeserver, user_id, device_id, access_token} to session_file (0600).
    """
    saved = _read_json(session_file)
    same_account = saved.get('homeserver') == homeserver_url and saved.get('user_id') == user_id
    if same_account and saved.get('access_token'):
        who = matrix_whoami(homeserver_url, saved['access_token'])
        if who and who.get('user_id') == user_id:
            logger.info(f"Matrix: reusing saved device {saved.get('device_id')} for {user_id}")
            return saved
        logger.info(f"Matrix: saved token for {user_id} no longer valid; logging in again")
    body = matrix_password_login(homeserver_url, user_id, password,
                                 device_id=saved.get('device_id') if same_account else None,
                                 device_name=device_name)
    session = {
        "homeserver": homeserver_url,
        "user_id": user_id,
        "device_id": body.get("device_id"),
        "access_token": body["access_token"],
    }
    _write_private_json(session_file, session)
    return session


# ── Allowed users ───────────────────────────────────────────────────────────────

def allowed_users() -> list[str]:
    """Parse MATRIX_ALLOWED_USERS into a list of Matrix user IDs ('*' allows everyone)."""
    return [
        u.strip()
        for u in os.getenv('MATRIX_ALLOWED_USERS', '').split(',')
        if u.strip()
    ]


def is_allowed(sender: str, allowed: list[str] | None = None) -> bool:
    """
    May this sender give the bot commands? Deny by default: an empty list allows no one;
    '*' in the list allows everyone (say so on purpose, in the inventory).
    """
    allowed = allowed_users() if allowed is None else allowed
    return '*' in allowed or sender in allowed


def describe_allowed(allowed: list[str] | None = None) -> str:
    """For startup banners."""
    allowed = allowed_users() if allowed is None else allowed
    if '*' in allowed:
        return 'everyone (*)'
    return ', '.join(allowed) if allowed else 'no one (MATRIX_ALLOWED_USERS is empty)'


# ── Matrix client, sending, and the run loop ────────────────────────────────────

def _is_error(resp) -> bool:
    """True for a nio error response (RoomSendError, SyncError, JoinError, ...)."""
    try:
        from nio import ErrorResponse
        return isinstance(resp, ErrorResponse)
    except ImportError:
        return type(resp).__name__.endswith('Error')


def new_client(cfg: BotConfig, access_token: str, device_id: str | None = None):
    """An nio AsyncClient logged in with an existing token (and its device, when known)."""
    from nio import AsyncClient
    client = AsyncClient(cfg.homeserver_url, cfg.bot_user_id)
    client.access_token = access_token
    client.user_id = cfg.bot_user_id
    if device_id:
        client.device_id = device_id
    return client


async def send_text(client, room_id: str, body: str, max_len: int | None = None) -> bool:
    """Send a plain m.text message. Long bodies are cut at max_len with a note. Never raises."""
    if max_len and len(body) > max_len:
        body = body[:max_len] + "\n\n⚠️ Response truncated."
    try:
        resp = await client.room_send(
            room_id=room_id,
            message_type="m.room.message",
            content={"msgtype": "m.text", "body": body},
        )
    except Exception as e:
        logger.error(f"Send to {room_id} failed: {e}")
        return False
    if _is_error(resp):
        logger.error(f"Send to {room_id} failed: {getattr(resp, 'message', resp)}")
        return False
    return True


async def join_room(client, room: str) -> str:
    """Resolve an alias (#name:domain) or take a room ID (!id:domain), join, return the ID."""
    room_id = room
    if room.startswith('#'):
        resp = await client.room_resolve_alias(room)
        if _is_error(resp) or not getattr(resp, 'room_id', None):
            raise BotStartupError(f"could not resolve room alias {room}: {getattr(resp, 'message', resp)}")
        room_id = resp.room_id
    resp = await client.join(room_id)
    if _is_error(resp) or not getattr(resp, 'room_id', None):
        raise BotStartupError(f"could not join {room_id}: {getattr(resp, 'message', resp)}")
    logger.info(f"Joined {resp.room_id}")
    return resp.room_id


async def run_bot(client, room: str, on_ready=None, sync_timeout: int = 30000) -> None:
    """
    The loop every bot runs: initial sync (so old messages aren't replayed as new), join the
    room, call `await on_ready(room_id)` if given, then listen until stopped. Always closes
    the client. A failed initial sync or join raises BotStartupError.
    """
    try:
        resp = await client.sync(timeout=sync_timeout)
        if _is_error(resp):
            raise BotStartupError(f"initial sync failed: {getattr(resp, 'message', resp)}")
        logger.info("Initial sync complete")
        room_id = await join_room(client, room)
        if on_ready is not None:
            await on_ready(room_id)
        logger.info("Listening")
        await client.sync_forever(timeout=sync_timeout, full_state=False)
    finally:
        await client.close()


# ── MongoDB ─────────────────────────────────────────────────────────────────────

_mongo_client = None
_db = None


def get_db():
    """
    Cached MongoDB handle. Reads SOLTI_MONGODB_URI/SOLTI_MONGODB_DB, falling back to the
    older BRAIN2_MONGODB_URI/BRAIN2_MONGODB_DB names still set by existing bot deployments.
    Returns None (logged) if the connection fails — callers must handle that, matching the
    existing behavior in every bot this was extracted from.
    """
    global _mongo_client, _db
    if _db is not None:
        return _db

    from pymongo import MongoClient
    from pymongo.errors import ConnectionFailure, ServerSelectionTimeoutError

    uri = os.getenv('SOLTI_MONGODB_URI', os.getenv('BRAIN2_MONGODB_URI', 'mongodb://localhost:27017'))
    db_name = os.getenv('SOLTI_MONGODB_DB', os.getenv('BRAIN2_MONGODB_DB', 'second_brain'))
    try:
        _mongo_client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        _mongo_client.admin.command('ping')
        _db = _mongo_client[db_name]
        logger.info(f"MongoDB connected: {db_name}")
        return _db
    except (ConnectionFailure, ServerSelectionTimeoutError) as e:
        logger.error(f"MongoDB connection failed: {e}")
        return None


# ── S3 / MinIO ──────────────────────────────────────────────────────────────────

_s3_client = None


def get_s3():
    """Cached S3/MinIO client. Reads S3_ENDPOINT_URL, S3_ACCESS_KEY, S3_SECRET_KEY."""
    global _s3_client
    if _s3_client is not None:
        return _s3_client

    import boto3

    _s3_client = boto3.client(
        's3',
        endpoint_url=os.getenv('S3_ENDPOINT_URL', 'http://localhost:9000'),
        aws_access_key_id=os.getenv('S3_ACCESS_KEY'),
        aws_secret_access_key=os.getenv('S3_SECRET_KEY'),
    )
    return _s3_client


def ensure_bucket(bucket: str):
    """
    Verify the bucket is accessible. Creates it only if it truly doesn't exist (404).

    IAM-scoped policies (e.g. rustfs per-bot users) grant PutObject but not
    s3:ListBucket. head_bucket requires ListBucket and returns 403 when the bucket
    exists but the caller lacks that permission. Treating 403 as "missing" and
    calling create_bucket is wrong — it will also 403 and surface a misleading error.

    403 → bucket exists, IAM policy is working as intended — log and continue.
    404 → bucket genuinely missing — create it (first-time setup or wipe recovery).
    anything else → re-raise so the caller sees the real problem.
    """
    from botocore.exceptions import ClientError as S3ClientError

    s3 = get_s3()
    try:
        s3.head_bucket(Bucket=bucket)
        logger.info(f"S3 bucket exists: {bucket}")
    except S3ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code in ("403", "AccessDenied"):
            logger.info(f"S3 bucket exists (IAM policy restricts ListBucket — expected): {bucket}")
        elif code in ("404", "NoSuchBucket"):
            s3.create_bucket(Bucket=bucket)
            logger.info(f"S3 bucket created: {bucket}")
        else:
            raise


# ── Media: Matrix → S3 → Claude ─────────────────────────────────────────────────

MEDIA_EXT = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif",
    "video/mp4": "mp4", "video/webm": "webm", "video/quicktime": "mov",
    "audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a",
    "audio/wav": "wav", "audio/webm": "webm", "audio/aac": "aac",
}
VISION_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")


async def fetch_media(client, room_id: str, mxc_url: str, what: str = "file",
                      default_type: str = "application/octet-stream") -> tuple[bytes, str] | None:
    """
    Download an mxc:// upload. Returns (bytes, media_type), or None after telling the room
    why ("⚠️ Could not download <what>." / "⚠️ Download failed: <error>").
    """
    try:
        resp = await client.download(mxc=mxc_url)
    except Exception as e:
        logger.error(f"{what.capitalize()} download failed: {e}")
        await send_text(client, room_id, f"⚠️ Download failed: {e}")
        return None
    body = getattr(resp, 'body', None)
    if not body:
        await send_text(client, room_id, f"⚠️ Could not download {what}.")
        return None
    return body, (getattr(resp, 'content_type', None) or default_type)


def media_key(name: str, media_type: str, prefix: str = "", default_ext: str = "bin",
              now=None) -> str:
    """S3 key [<prefix>/]YYYY/MM/<name>.<ext>, the layout both capture bots already use."""
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    ext = MEDIA_EXT.get(media_type, default_ext)
    head = f"{prefix}/" if prefix else ""
    return f"{head}{now.year}/{now.month:02d}/{name}.{ext}"


def s3_put(bucket: str, key: str, data: bytes, media_type: str) -> None:
    """Upload bytes to S3/MinIO. Raises on failure."""
    get_s3().put_object(Bucket=bucket, Key=key, Body=data, ContentType=media_type)
    logger.info(f"S3 upload: {bucket}/{key} ({len(data):,} bytes)")


async def save_media(client, room_id: str, bucket: str, data: bytes, media_type: str,
                     name: str, prefix: str = "", default_ext: str = "bin",
                     fail_msg: str = "⚠️ S3 upload failed") -> str | None:
    """media_key + s3_put. Returns the key, or None after telling the room "<fail_msg>: <error>"."""
    key = media_key(name, media_type, prefix, default_ext)
    try:
        s3_put(bucket, key, data, media_type)
    except Exception as e:
        logger.error(f"S3 upload failed: {e}")
        await send_text(client, room_id, f"{fail_msg}: {e}")
        return None
    return key


def strip_json_fence(raw: str) -> str:
    """Remove a ```json ... ``` fence a model sometimes wraps around JSON output."""
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r'^```[a-z]*\n?', '', raw).rstrip('`').strip()
    return raw


async def claude_vision(api_key: str, model: str, image_bytes: bytes, media_type: str,
                        prompt: str, max_tokens: int = 1024, stats: dict | None = None) -> str:
    """
    One image plus a text prompt to Claude; returns the reply text. Counts api_calls and
    tokens into stats when given. Raises on API errors (each bot decides what to say).
    """
    from anthropic import AsyncAnthropic

    if media_type not in VISION_TYPES:
        media_type = "image/jpeg"
    b64 = base64.standard_b64encode(image_bytes).decode()
    resp = await AsyncAnthropic(api_key=api_key).messages.create(
        model=model,
        max_tokens=max_tokens,
        messages=[{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}},
                {"type": "text", "text": prompt},
            ],
        }],
    )
    if stats is not None:
        stats["api_calls"] = stats.get("api_calls", 0) + 1
        stats["input_tokens"] = stats.get("input_tokens", 0) + resp.usage.input_tokens
        stats["output_tokens"] = stats.get("output_tokens", 0) + resp.usage.output_tokens
    return resp.content[0].text.strip()


# ── Model pricing / cost estimation ─────────────────────────────────────────────
# ($ per million tokens). Values as already hardcoded across the bots this was
# extracted from — not independently verified against a pricing page.

MODEL_PRICING: dict[str, tuple[float, float]] = {
    "claude-sonnet-4-6":            (3.00, 15.00),
    "claude-sonnet-4-5-20250929":   (3.00, 15.00),
    "claude-haiku-4-5-20251001":    (1.00, 5.00),
}


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Estimate $ cost for a model call. Unknown models log a warning and return 0.0."""
    pricing = MODEL_PRICING.get(model)
    if pricing is None:
        logger.warning(f"estimate_cost: no pricing for model '{model}', returning 0.0")
        return 0.0
    cost_in, cost_out = pricing
    return (input_tokens * cost_in + output_tokens * cost_out) / 1_000_000


# ── Usage stats ─────────────────────────────────────────────────────────────────
# The three counters that repeat verbatim across every bot's own stats dict.
# Bot-specific counters (sessions_started, cards, classified, ...) stay in the bot's
# own dict — this only covers the universal core.

def new_stats(**extra) -> dict:
    """A stats dict with the three universal API-usage counters, plus any bot-specific ones."""
    base = {"api_calls": 0, "input_tokens": 0, "output_tokens": 0}
    base.update(extra)
    return base


def record_usage(stats: dict, input_tokens: int, output_tokens: int):
    """Update the universal counters on a stats dict after an API call."""
    stats["api_calls"] += 1
    stats["input_tokens"] += input_tokens
    stats["output_tokens"] += output_tokens
