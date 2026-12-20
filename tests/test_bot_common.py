"""
Unit tests for roles/_bot_base/files/bot_common.py — the shared bot pattern.

Stdlib only (unittest + a local HTTP server standing in for Vault and the homeserver),
so they run anywhere without matrix-nio, pymongo or network access:

    python3 -m unittest discover -s tests -v
"""

import asyncio
import importlib.util
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "roles" / "_bot_base" / "files"))
import bot_common  # noqa: E402


# ── A fake Vault + homeserver ────────────────────────────────────────────────────

class FakeServer:
    """Vault (AppRole login, KV v2 reads) and a homeserver (login, whoami) on localhost."""

    def __init__(self):
        self.kv = {}                 # path → data dict
        self.valid_tokens = {}       # Matrix access token → (user_id, device_id)
        self.logins = []             # payloads of Matrix password logins
        self.passwords = {}          # user_id → password
        self._device_seq = 0
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self):
                n = int(self.headers.get("Content-Length", 0))
                return json.loads(self.rfile.read(n)) if n else {}

            def do_POST(self):
                body = self._body()
                if self.path == "/v1/auth/approle/login":
                    if body == {"role_id": "rid", "secret_id": "sid"}:
                        return self._send(200, {"auth": {"client_token": "vault-token"}})
                    return self._send(400, {"errors": ["invalid role or secret ID"]})
                if self.path == "/_matrix/client/v3/login":
                    server.logins.append(body)
                    user = body["identifier"]["user"]
                    if server.passwords.get(user) != body["password"]:
                        return self._send(403, {"errcode": "M_FORBIDDEN"})
                    device = body.get("device_id")
                    if not device:
                        server._device_seq += 1
                        device = f"DEVICE{server._device_seq}"
                    token = f"tok-{device}-{len(server.logins)}"
                    server.valid_tokens[token] = (user, device)
                    return self._send(200, {"access_token": token, "device_id": device, "user_id": user})
                self._send(404, {})

            def do_GET(self):
                if self.path.startswith("/v1/kv/data/"):
                    if self.headers.get("X-Vault-Token") != "vault-token":
                        return self._send(403, {"errors": ["permission denied"]})
                    path = self.path[len("/v1/kv/data/"):]
                    if path in server.kv:
                        return self._send(200, {"data": {"data": server.kv[path]}})
                    return self._send(404, {"errors": []})
                if self.path == "/_matrix/client/v3/account/whoami":
                    token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    if token in server.valid_tokens:
                        user, device = server.valid_tokens[token]
                        return self._send(200, {"user_id": user, "device_id": device})
                    return self._send(401, {"errcode": "M_UNKNOWN_TOKEN"})
                self._send(404, {})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class EnvTestCase(unittest.TestCase):
    """Each test starts from a clean environment and a temp dir."""

    def setUp(self):
        self._env = mock.patch.dict(os.environ, {}, clear=True)
        self._env.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()


# ── Config ───────────────────────────────────────────────────────────────────────

class TestBotConfig(EnvTestCase):
    def test_from_env(self):
        os.environ.update(MATRIX_HOMESERVER_URL="https://hs", MATRIX_ROOM_ID="#r:d",
                          MATRIX_BOT_USER_ID="@my-bot:d")
        cfg = bot_common.BotConfig.from_env()
        self.assertEqual((cfg.homeserver_url, cfg.room, cfg.bot_user_id), ("https://hs", "#r:d", "@my-bot:d"))
        self.assertEqual(cfg.localpart, "my-bot")

    def test_missing_names_every_variable(self):
        os.environ["MATRIX_ROOM_ID"] = "#r:d"
        with self.assertRaises(bot_common.BotStartupError) as ctx:
            bot_common.BotConfig.from_env()
        self.assertIn("MATRIX_HOMESERVER_URL", str(ctx.exception))
        self.assertIn("MATRIX_BOT_USER_ID", str(ctx.exception))
        self.assertNotIn("MATRIX_ROOM_ID", str(ctx.exception))

    def test_run_exits_1_on_startup_error(self):
        async def main():
            raise bot_common.BotStartupError("bad config")
        with self.assertLogs("bot_common", "ERROR") as logs, self.assertRaises(SystemExit) as ctx:
            bot_common.run(main)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("bad config", logs.output[0])


    def test_run_exits_78_on_refused_credentials(self):
        async def main():
            raise bot_common.BotAuthError("refused")
        with self.assertLogs("bot_common", "ERROR") as logs, self.assertRaises(SystemExit) as ctx:
            bot_common.run(main)
        self.assertEqual(ctx.exception.code, bot_common.EXIT_AUTH)
        self.assertIn("not restarting", logs.output[0])


# ── Secrets ──────────────────────────────────────────────────────────────────────

class TestSecrets(EnvTestCase):
    def test_env_first(self):
        os.environ["MY_TOKEN"] = "from-env"
        f = self.dir / "secrets"
        f.write_text("export MY_TOKEN=from-file\n")
        os.environ["BOT_SECRETS_FILE"] = str(f)
        self.assertEqual(bot_common.load_secret("MY_TOKEN"), "from-env")

    def test_file_fallback_both_forms(self):
        f = self.dir / "secrets"
        f.write_text('# comment\nexport MY_TOKEN="quoted"\nOTHER=plain\nMY_TOKEN_2=x\n')
        os.environ["BOT_SECRETS_FILE"] = str(f)
        self.assertEqual(bot_common.load_secret("MY_TOKEN"), "quoted")
        self.assertEqual(bot_common.load_secret("OTHER"), "plain")
        self.assertIsNone(bot_common.load_secret("MISSING"))

    def test_no_file_unless_named(self):
        # No built-in file path: without BOT_SECRETS_FILE only the environment counts.
        with mock.patch.object(Path, "home", return_value=self.dir):
            (self.dir / ".secrets").mkdir()
            (self.dir / ".secrets" / "LabMatrix").write_text("export MY_TOKEN=leak\n")
            self.assertIsNone(bot_common.load_secret("MY_TOKEN"))

    def test_require_secret_names_it(self):
        with self.assertRaises(bot_common.BotStartupError) as ctx:
            bot_common.require_secret("MY_TOKEN")
        self.assertIn("MY_TOKEN", str(ctx.exception))


# ── Allowed users ────────────────────────────────────────────────────────────────

class TestAllowed(EnvTestCase):
    def test_empty_allows_no_one(self):
        self.assertFalse(bot_common.is_allowed("@a:d"))
        self.assertIn("no one", bot_common.describe_allowed())

    def test_list(self):
        os.environ["MATRIX_ALLOWED_USERS"] = " @a:d , @b:d "
        self.assertTrue(bot_common.is_allowed("@b:d"))
        self.assertFalse(bot_common.is_allowed("@c:d"))

    def test_star_allows_everyone(self):
        os.environ["MATRIX_ALLOWED_USERS"] = "*"
        self.assertTrue(bot_common.is_allowed("@anyone:else"))


# ── Vault ────────────────────────────────────────────────────────────────────────

class TestVault(EnvTestCase):
    def setUp(self):
        super().setUp()
        self.srv = FakeServer()
        (self.dir / "rid").write_text("rid\n")
        (self.dir / "sid").write_text("sid\n")
        os.environ.update(VAULT_ADDR=self.srv.url, VAULT_ROLE_ID_FILE=str(self.dir / "rid"),
                          VAULT_SECRET_ID_FILE=str(self.dir / "sid"),
                          VAULT_BOT_HOST="host1", VAULT_BOT_NAME="my-bot",
                          VAULT_ANTHROPIC_HOST="ai1", VAULT_MATRIX_HOST="hs1")

    def tearDown(self):
        self.srv.close()
        super().tearDown()

    def test_vault_path_fills_from_env(self):
        self.assertEqual(bot_common.vault_path("runtime/{bot_host}/{bot_name}/mongodb"),
                         "runtime/host1/my-bot/mongodb")

    def test_vault_path_has_no_host_defaults(self):
        del os.environ["VAULT_BOT_HOST"]
        del os.environ["VAULT_ANTHROPIC_HOST"]
        with self.assertRaises(bot_common.BotStartupError) as ctx:
            bot_common.vault_path("x/{bot_host}/{anthropic_host}")
        self.assertIn("VAULT_BOT_HOST", str(ctx.exception))
        self.assertIn("VAULT_ANTHROPIC_HOST", str(ctx.exception))

    def test_vault_path_rejects_unknown_placeholder(self):
        with self.assertRaises(bot_common.BotStartupError):
            bot_common.vault_path("x/{room}")

    def test_load_vault_secrets_into_env(self):
        self.srv.kv["runtime/host1/my-bot/rustfs"] = {"access_key": "ak", "secret_key": "sk"}
        self.srv.kv["infrastructure/ai1/anthropic"] = {"api_key": "key"}
        token = bot_common.load_vault_secrets([
            ("runtime/{bot_host}/{bot_name}/rustfs", {"access_key": "S3_ACCESS_KEY", "secret_key": "S3_SECRET_KEY"}),
            ("infrastructure/{anthropic_host}/anthropic", {"api_key": "ANTHROPIC_API_KEY"}),
        ])
        self.assertEqual(token, "vault-token")
        self.assertEqual((os.environ["S3_ACCESS_KEY"], os.environ["S3_SECRET_KEY"],
                          os.environ["ANTHROPIC_API_KEY"]), ("ak", "sk", "key"))

    def test_missing_secret_is_a_startup_error(self):
        with self.assertRaises(bot_common.BotStartupError) as ctx:
            bot_common.load_vault_secrets([("runtime/{bot_host}/nothing", {"x": "X"})])
        self.assertIn("runtime/host1/nothing", str(ctx.exception))

    def test_missing_field_is_a_startup_error(self):
        self.srv.kv["runtime/host1/my-bot/mongodb"] = {"username": "u"}
        with self.assertRaises(bot_common.BotStartupError) as ctx:
            bot_common.load_vault_secrets([("runtime/{bot_host}/{bot_name}/mongodb", {"uri": "URI"})])
        self.assertIn("'uri'", str(ctx.exception))

    def test_bad_approle_is_a_startup_error(self):
        (self.dir / "sid").write_text("wrong")
        with self.assertRaises(bot_common.BotStartupError) as ctx:
            bot_common.load_vault_secrets([])
        self.assertIn("AppRole", str(ctx.exception))

    def test_refused_approle_is_an_auth_error(self):
        (self.dir / "sid").write_text("wrong")
        with self.assertRaises(bot_common.BotAuthError):
            bot_common.load_vault_secrets([])

    def test_vault_down_is_not_an_auth_error(self):
        os.environ["VAULT_ADDR"] = "http://127.0.0.1:1"      # nothing listens: an outage
        with self.assertRaises(bot_common.BotStartupError) as ctx:
            bot_common.load_vault_secrets([])
        self.assertNotIsInstance(ctx.exception, bot_common.BotAuthError)

    def test_refused_matrix_password_is_an_auth_error(self):
        self.srv.kv["infrastructure/hs1/synapse/bots/bot"] = {"password": "wrong"}
        self.srv.passwords["@bot:d"] = "right"
        cfg = bot_common.BotConfig(self.srv.url, "#r:d", "@bot:d")
        with mock.patch.object(bot_common, "state_file", return_value=str(self.dir / "s.json")), \
                self.assertRaises(bot_common.BotAuthError):
            bot_common.load_vault_credentials(cfg, [], "TOK")

    def test_load_vault_credentials_saves_one_device(self):
        self.srv.kv["infrastructure/ai1/anthropic"] = {"api_key": "key"}
        self.srv.kv["infrastructure/hs1/synapse/bots/my-bot"] = {"password": "pw"}
        self.srv.passwords["@my-bot:d"] = "pw"
        os.environ["BOT_STATE_DIR"] = str(self.dir / "state")
        cfg = bot_common.BotConfig(self.srv.url, "#r:d", "@my-bot:d")
        spec = [("infrastructure/{anthropic_host}/anthropic", {"api_key": "ANTHROPIC_API_KEY"})]

        first = bot_common.load_vault_credentials(cfg, spec, token_env="MY_TOKEN")
        second = bot_common.load_vault_credentials(cfg, spec, token_env="MY_TOKEN")

        self.assertEqual(len(self.srv.logins), 1, "a restart must not log in again")
        self.assertEqual(first, second)
        self.assertEqual(os.environ["MY_TOKEN"], first["access_token"])
        self.assertEqual(self.srv.logins[0]["initial_device_display_name"], "my-bot")


# ── Matrix session ───────────────────────────────────────────────────────────────

class TestMatrixSession(EnvTestCase):
    def setUp(self):
        super().setUp()
        self.srv = FakeServer()
        self.srv.passwords["@bot:d"] = "pw"
        self.file = str(self.dir / "s" / ".matrix-session.json")

    def tearDown(self):
        self.srv.close()
        super().tearDown()

    def session(self):
        return bot_common.matrix_session(self.srv.url, "@bot:d", "pw", self.file, device_name="bot")

    def test_first_start_logs_in_and_saves_0600(self):
        s = self.session()
        self.assertEqual(len(self.srv.logins), 1)
        self.assertEqual(s["device_id"], "DEVICE1")
        mode = stat.S_IMODE(os.stat(self.file).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual(json.loads(Path(self.file).read_text())["access_token"], s["access_token"])

    def test_restart_reuses_saved_token(self):
        self.session()
        self.session()
        self.assertEqual(len(self.srv.logins), 1)

    def test_revoked_token_logs_in_on_the_same_device(self):
        first = self.session()
        self.srv.valid_tokens.clear()            # token revoked / expired
        second = self.session()
        self.assertEqual(len(self.srv.logins), 2)
        self.assertEqual(self.srv.logins[1]["device_id"], first["device_id"])
        self.assertEqual(second["device_id"], first["device_id"])
        self.assertNotEqual(second["access_token"], first["access_token"])

    def test_other_account_file_is_not_reused(self):
        self.session()
        self.srv.passwords["@other:d"] = "pw"
        other = bot_common.matrix_session(self.srv.url, "@other:d", "pw", self.file)
        self.assertNotIn("device_id", self.srv.logins[1])
        self.assertNotEqual(other["device_id"], "DEVICE1")

    def test_corrupt_file_logs_in(self):
        Path(self.file).parent.mkdir(parents=True)
        Path(self.file).write_text("{not json")
        self.assertEqual(self.session()["device_id"], "DEVICE1")

    def test_wrong_password_raises(self):
        with self.assertRaises(bot_common.CredentialRefused):
            bot_common.matrix_session(self.srv.url, "@bot:d", "nope", self.file)


# ── Run loop and sending, with a fake client ─────────────────────────────────────

class Resp:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class SyncError(Resp):
    pass


class JoinError(Resp):
    pass


class RoomSendError(Resp):
    pass


class FakeClient:
    def __init__(self, sync=None, alias=None, join=None, send=None):
        self.calls = []
        self._sync = sync or Resp(next_batch="b1")
        self._alias = alias or Resp(room_id="!room:d")
        self._join = join
        self._send = send or Resp(event_id="$e")
        self.closed = False

    async def sync(self, timeout):
        self.calls.append("sync")
        return self._sync

    async def room_resolve_alias(self, alias):
        self.calls.append(("resolve", alias))
        return self._alias

    async def join(self, room_id):
        self.calls.append(("join", room_id))
        return self._join or Resp(room_id=room_id)

    async def sync_forever(self, timeout, full_state):
        self.calls.append("sync_forever")

    async def room_send(self, room_id, message_type, content):
        self.calls.append(("send", room_id, content["body"]))
        if isinstance(self._send, Exception):
            raise self._send
        return self._send

    async def close(self):
        self.closed = True


HAVE_NIO = importlib.util.find_spec("nio") is not None


@unittest.skipIf(HAVE_NIO, "fake responses are matched by class name only when nio is absent")
class TestRunLoop(unittest.TestCase):
    def test_alias_resolved_joined_ready_then_listen(self):
        client, ready = FakeClient(), []

        async def on_ready(room_id):
            ready.append(room_id)
        asyncio.run(bot_common.run_bot(client, "#r:d", on_ready=on_ready))
        self.assertEqual(client.calls, ["sync", ("resolve", "#r:d"), ("join", "!room:d"), "sync_forever"])
        self.assertEqual(ready, ["!room:d"])
        self.assertTrue(client.closed)

    def test_room_id_is_joined_directly(self):
        client = FakeClient()
        asyncio.run(bot_common.run_bot(client, "!direct:d"))
        self.assertIn(("join", "!direct:d"), client.calls)
        self.assertNotIn("resolve", [c[0] for c in client.calls if isinstance(c, tuple)])

    def test_failed_sync_is_a_startup_error_and_closes(self):
        client = FakeClient(sync=SyncError(message="M_UNKNOWN_TOKEN"))
        with self.assertRaises(bot_common.BotStartupError):
            asyncio.run(bot_common.run_bot(client, "#r:d"))
        self.assertTrue(client.closed)
        self.assertNotIn("sync_forever", client.calls)

    def test_failed_join_is_a_startup_error(self):
        client = FakeClient(join=JoinError(message="M_FORBIDDEN"))
        with self.assertRaises(bot_common.BotStartupError) as ctx:
            asyncio.run(bot_common.run_bot(client, "#r:d"))
        self.assertIn("M_FORBIDDEN", str(ctx.exception))

    def test_send_text_truncates(self):
        client = FakeClient()
        self.assertTrue(asyncio.run(bot_common.send_text(client, "!r", "x" * 50, max_len=10)))
        body = client.calls[0][2]
        self.assertTrue(body.startswith("x" * 10 + "\n\n"))
        self.assertIn("truncated", body)

    def test_send_text_never_raises(self):
        with self.assertLogs("bot_common", "ERROR"):
            self.assertFalse(asyncio.run(bot_common.send_text(FakeClient(send=OSError("down")), "!r", "hi")))
        with self.assertLogs("bot_common", "ERROR"):
            self.assertFalse(asyncio.run(bot_common.send_text(FakeClient(send=RoomSendError(message="x")), "!r", "hi")))


@unittest.skipUnless(HAVE_NIO, "needs matrix-nio")
class TestWithNio(unittest.TestCase):
    def test_new_client_carries_token_and_device(self):
        cfg = bot_common.BotConfig("https://hs.example", "#r:d", "@bot:d")
        client = bot_common.new_client(cfg, "tok", device_id="DEV1")
        self.assertEqual((client.access_token, client.user_id, client.device_id), ("tok", "@bot:d", "DEV1"))
        asyncio.run(client.close())

    def test_nio_errors_are_errors(self):
        from nio import JoinError, RoomSendError, SyncError, JoinResponse
        for cls in (SyncError, JoinError, RoomSendError):
            self.assertTrue(bot_common._is_error(cls("x")))
        self.assertFalse(bot_common._is_error(JoinResponse("!r:d")))



# ── require() and the media helpers ──────────────────────────────────────────────

class TestRequire(unittest.TestCase):
    def test_present_modules_pass(self):
        bot_common.require("json", "os")

    def test_missing_names_the_pip_package_and_exits_1(self):
        with mock.patch("sys.stderr") as err, self.assertRaises(SystemExit) as ctx:
            bot_common.require("json", "no_such_mod_xyz")
        self.assertEqual(ctx.exception.code, 1)
        msg = "".join(c.args[0] for c in err.write.call_args_list)
        self.assertIn("no_such_mod_xyz", msg)
        self.assertNotIn("json", msg)


class MediaClient(FakeClient):
    def __init__(self, download=None, **kw):
        super().__init__(**kw)
        self._download = download

    async def download(self, mxc):
        self.calls.append(("download", mxc))
        if isinstance(self._download, Exception):
            raise self._download
        return self._download

    def sent(self):
        return [c[2] for c in self.calls if c[0] == "send"]


class FakeS3:
    def __init__(self, fail=None):
        self.puts, self.fail = [], fail

    def put_object(self, **kw):
        if self.fail:
            raise self.fail
        self.puts.append(kw)


class TestMedia(unittest.TestCase):
    def test_fetch_media_returns_bytes_and_type(self):
        c = MediaClient(download=Resp(body=b"img", content_type="image/png"))
        self.assertEqual(asyncio.run(bot_common.fetch_media(c, "!r", "mxc://a/b", "image", "image/jpeg")),
                         (b"img", "image/png"))
        self.assertEqual(c.sent(), [])

    def test_fetch_media_defaults_the_type(self):
        c = MediaClient(download=Resp(body=b"v", content_type=None))
        self.assertEqual(asyncio.run(bot_common.fetch_media(c, "!r", "mxc://a/b", "video", "video/mp4"))[1],
                         "video/mp4")

    def test_fetch_media_empty_body_tells_the_room(self):
        c = MediaClient(download=Resp(body=b""))
        self.assertIsNone(asyncio.run(bot_common.fetch_media(c, "!r", "mxc://a/b", "audio")))
        self.assertEqual(c.sent(), ["⚠️ Could not download audio."])

    def test_fetch_media_error_tells_the_room(self):
        c = MediaClient(download=OSError("gone"))
        with self.assertLogs(bot_common.logger, "ERROR"):
            self.assertIsNone(asyncio.run(bot_common.fetch_media(c, "!r", "mxc://a/b", "image")))
        self.assertEqual(c.sent(), ["⚠️ Download failed: gone"])

    def test_media_key_layouts_match_the_bots(self):
        from datetime import datetime, timezone
        now = datetime(2026, 3, 5, tzinfo=timezone.utc)
        self.assertEqual(bot_common.media_key("abc", "image/png", "images", now=now), "images/2026/03/abc.png")
        self.assertEqual(bot_common.media_key("abc", "image/x-odd", default_ext="jpg", now=now), "2026/03/abc.jpg")
        self.assertEqual(bot_common.media_key("abc", "audio/x", "audio", "ogg", now=now), "audio/2026/03/abc.ogg")

    def test_save_media_uploads_and_returns_key(self):
        s3, c = FakeS3(), MediaClient()
        with mock.patch.object(bot_common, "get_s3", return_value=s3), self.assertLogs(bot_common.logger, "INFO"):
            key = asyncio.run(bot_common.save_media(c, "!r", "bkt", b"x", "video/mp4", "id1", prefix="videos"))
        self.assertRegex(key, r"^videos/\d{4}/\d{2}/id1\.mp4$")
        self.assertEqual((s3.puts[0]["Bucket"], s3.puts[0]["Key"], s3.puts[0]["ContentType"]), ("bkt", key, "video/mp4"))

    def test_save_media_failure_tells_the_room(self):
        c = MediaClient()
        with mock.patch.object(bot_common, "get_s3", return_value=FakeS3(fail=OSError("denied"))), \
                self.assertLogs(bot_common.logger, "ERROR"):
            self.assertIsNone(asyncio.run(bot_common.save_media(c, "!r", "b", b"x", "image/jpeg", "i",
                                                                fail_msg="⚠️ card not saved")))
        self.assertEqual(c.sent(), ["⚠️ card not saved: denied"])

    def test_strip_json_fence(self):
        self.assertEqual(bot_common.strip_json_fence('```json\n{"a": 1}\n```'), '{"a": 1}')
        self.assertEqual(bot_common.strip_json_fence('  {"a": 1} '), '{"a": 1}')

    def test_claude_vision_request_and_stats(self):
        seen = {}

        class Messages:
            async def create(self, **kw):
                seen.update(kw)
                return Resp(usage=Resp(input_tokens=10, output_tokens=3), content=[Resp(text="  a card \n")])

        class FakeAnthropic:
            def __init__(self, api_key):
                seen["api_key"] = api_key
                self.messages = Messages()

        stats = {"api_calls": 1}
        with mock.patch.dict(sys.modules, {"anthropic": Resp(AsyncAnthropic=FakeAnthropic)}):
            out = asyncio.run(bot_common.claude_vision("k", "m1", b"\x89PNG", "image/heic", "what?", 99, stats))
        self.assertEqual(out, "a card")
        self.assertEqual((seen["api_key"], seen["model"], seen["max_tokens"]), ("k", "m1", 99))
        img, text = seen["messages"][0]["content"]
        self.assertEqual(img["source"]["media_type"], "image/jpeg")   # unsupported type falls back
        self.assertEqual(text, {"type": "text", "text": "what?"})
        self.assertEqual(stats, {"api_calls": 2, "input_tokens": 10, "output_tokens": 3})


if __name__ == "__main__":
    unittest.main()
