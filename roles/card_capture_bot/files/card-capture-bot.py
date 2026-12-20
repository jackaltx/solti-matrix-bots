#!/usr/bin/env python3
"""
Card Capture Bot — Business card OCR via Matrix, with S3 storage + inbox review

Images dropped in #CardCapture are stored to S3, extracted via Claude vision,
and held in an inbox collection for review before committing to people.

Startup, secrets, Vault, Matrix login and the run loop come from bot_common (the
shared bot pattern). When VAULT_ROLE_ID_FILE is set (Vault AppRole mode), secrets are
read from Vault at startup (VAULT_SECRETS below; the path placeholders come from
VAULT_BOT_HOST, VAULT_ANTHROPIC_HOST, VAULT_MATRIX_HOST and VAULT_BOT_NAME, set by the
role from the inventory), and the Matrix token comes from a password login that reuses
one saved device.

Legacy environment variables (used when VAULT_ROLE_ID_FILE is not set):
    MATRIX_CARD_CAPTURE_TOKEN  - Bot access token (static, baked at deploy time)
    ANTHROPIC_API_KEY          - Anthropic API key
    BRAIN2_MONGODB_URI         - MongoDB URI
    S3_ACCESS_KEY / S3_SECRET_KEY

Non-secret config (always from environment, never from Vault):
    MATRIX_HOMESERVER_URL, MATRIX_ROOM_ID, MATRIX_BOT_USER_ID,
    BRAIN2_MONGODB_DB, MATRIX_ALLOWED_USERS, S3_ENDPOINT_URL, S3_BUCKET
"""

import json
import logging
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'common'))
import bot_common  # noqa: E402

bot_common.require("nio", "anthropic", "bson")

from nio import AsyncClient, RoomMessage, RoomMessageImage, RoomMessageText, MatrixRoom  # noqa: E402
from bson import ObjectId  # noqa: E402

get_db = bot_common.get_db
get_s3 = bot_common.get_s3
ensure_bucket = bot_common.ensure_bucket

bot_common.setup_logging()
logger = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────

ALLOWED_USERS = bot_common.allowed_users()

VISION_MODEL        = "claude-sonnet-4-6"
MIN_CONFIDENCE      = 0.4
DEFAULT_EVENT_HOURS = 2
BOT_START_MS        = int(time.time() * 1000)

S3_ENDPOINT_URL = os.getenv('S3_ENDPOINT_URL', 'http://localhost:9000')
S3_BUCKET       = os.getenv('S3_BUCKET', 'card-captures')

_processed_events: set[str] = set()

stats = {
    "cards":        0,
    "stored":       0,
    "committed":    0,
    "api_calls":    0,
    "input_tokens":  0,
    "output_tokens": 0,
}

CARD_EXTRACTION_PROMPT = """Extract all contact information from this business card image.

Return JSON only — no prose:
{
  "name": "",
  "title": "",
  "company": "",
  "email": "",
  "phone": "",
  "address": "",
  "website": "",
  "social": [],
  "confidence": 0.0,
  "missing_fields": [],
  "notes": ""
}

confidence:
  1.0  All key fields clearly readable
  0.8  Most fields readable, minor uncertainty
  0.6  Name/company readable, others uncertain
  0.4  Partial: significant portions unreadable
  0.2  Very little readable
  0.0  Cannot extract anything useful

missing_fields: field names visible on card but unreadable.
social: strings like "linkedin.com/in/handle" or "@twitter_handle".
notes: dual-language, handwritten additions, unusual layout, etc."""

# ── S3 ────────────────────────────────────────────────────────────────────────
# get_s3() / ensure_bucket() come from bot_common (aliased above); uploads use
# bot_common.save_media(): key YYYY/MM/<ObjectId>.<ext>.




def fetch_s3_image(bucket: str, key: str) -> tuple[bytes, str]:
    """Fetch image bytes from S3. Returns (bytes, media_type)."""
    ext = key.rsplit(".", 1)[-1] if "." in key else "jpg"
    mt_map = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}
    media_type = mt_map.get(ext, "image/jpeg")
    response = get_s3().get_object(Bucket=bucket, Key=key)
    return response["Body"].read(), media_type


# ── MongoDB ───────────────────────────────────────────────────────────────────
# get_db() now comes from bot_common (aliased above).


def _now():
    return datetime.now(timezone.utc).isoformat()


# ── Event context (persisted in bot_state collection) ─────────────────────────

def get_event_context() -> dict | None:
    db = get_db()
    if db is None:
        return None
    doc = db.bot_state.find_one({"key": "event_context"})
    if not doc:
        return None
    expires_at = doc.get("expires_at")
    if expires_at and datetime.fromisoformat(expires_at) < datetime.now(timezone.utc):
        db.bot_state.delete_one({"key": "event_context"})
        logger.info(f"Event context expired: {doc.get('event_name')}")
        return None
    return doc


def set_event_context(name: str, hours: float) -> dict:
    now        = datetime.now(timezone.utc)
    expires_at = (now + timedelta(hours=hours)).isoformat()
    doc = {
        "key":        "event_context",
        "event_name": name,
        "set_at":     now.isoformat(),
        "expires_at": expires_at,
        "hours":      hours,
    }
    db = get_db()
    if db is not None:
        db.bot_state.replace_one({"key": "event_context"}, doc, upsert=True)
    logger.info(f"Event context set: {name} ({hours}h)")
    return doc


def clear_event_context():
    db = get_db()
    if db is not None:
        db.bot_state.delete_one({"key": "event_context"})
    logger.info("Event context cleared")


def format_time_remaining(expires_at_iso: str) -> str:
    delta = datetime.fromisoformat(expires_at_iso) - datetime.now(timezone.utc)
    total = int(delta.total_seconds())
    if total <= 0:
        return "expired"
    h, m = divmod(total // 60, 60)
    return f"{h}h {m}m remaining" if h else f"{m}m remaining"


# ── Inbox operations ──────────────────────────────────────────────────────────

def get_last_pending(db, sender: str) -> dict | None:
    return db.inbox.find_one(
        {"sender": sender, "status": "pending"},
        sort=[("captured_at", -1)]
    )


def write_inbox(db, oid: ObjectId, extracted: dict, mxc_url: str,
                bucket: str, key: str, sender: str, event_name: str = "") -> None:
    doc = {
        "_id":                 oid,
        "status":              "pending",
        "extracted":           extracted,
        "confidence":          extracted.get("confidence", 0.0),
        "card_image_mxc":      mxc_url,
        "card_image_bucket":   bucket,
        "card_image_key":      key,
        "captured_at":         _now(),
        "committed_at":        None,
        "meet_note":           "",
        "sender":              sender,
        "event_name":          event_name,
        "extraction_attempts": 1,
    }
    db.inbox.insert_one(doc)


def commit_inbox(db, inbox_doc: dict, meet_note: str = "") -> str:
    """Move inbox record to people. Returns inserted people doc ID."""
    extracted  = inbox_doc.get("extracted", {})
    event_name = inbox_doc.get("event_name", "")
    mxc_url    = inbox_doc.get("card_image_mxc", "")

    contacts = []
    if extracted.get("email"):
        contacts.append({"type": "email",   "value": extracted["email"]})
    if extracted.get("phone"):
        contacts.append({"type": "phone",   "value": extracted["phone"]})
    if extracted.get("website"):
        contacts.append({"type": "website", "value": extracted["website"]})
    for s in extracted.get("social", []):
        contacts.append({"type": "social",  "value": s})

    people_doc = {
        "name":              extracted.get("name", ""),
        "title":             extracted.get("title", ""),
        "company":           extracted.get("company", ""),
        "tags":              ["business-card"],
        "notes":             extracted.get("notes", ""),
        "last_contact":      "",
        "projects":          [],
        "contacts":          contacts,
        "address":           extracted.get("address", ""),
        "source":            "card-capture",
        "card_image_mxc":    mxc_url,
        "card_image_bucket": inbox_doc["card_image_bucket"],
        "card_image_key":    inbox_doc["card_image_key"],
        "created_at":        _now(),
        "updated_at":        _now(),
    }
    if event_name:
        people_doc["event_name"] = event_name
    if meet_note:
        people_doc["meet_note"] = meet_note

    result = db.people.insert_one(people_doc)

    db.inbox.update_one(
        {"_id": inbox_doc["_id"]},
        {"$set": {"status": "committed", "committed_at": _now(), "meet_note": meet_note}}
    )

    db.replay_log.insert_one({
        "replay_id":             str(uuid.uuid4()),
        "timestamp":             _now(),
        "source":                "card-capture",
        "raw_input":             f"[card] {mxc_url}",
        "actual_classification": "people",
        "stored_collection":     "people",
        "confidence":            inbox_doc.get("confidence", 0.0),
        "model":                 VISION_MODEL,
        "human_verified":        True,
        "passed":                True,
    })

    return str(result.inserted_id)


# ── Vision extraction ─────────────────────────────────────────────────────────

async def extract_card(image_bytes: bytes, media_type: str, api_key: str) -> dict:
    try:
        raw = await bot_common.claude_vision(api_key, VISION_MODEL, image_bytes, media_type,
                                             CARD_EXTRACTION_PROMPT, max_tokens=1024, stats=stats)
        return json.loads(bot_common.strip_json_fence(raw))
    except json.JSONDecodeError as e:
        logger.error(f"Vision returned invalid JSON: {e}")
        return {"confidence": 0.0, "missing_fields": [], "notes": f"Parse error: {e}"}
    except Exception as e:
        logger.error(f"Vision API error: {e}")
        raise


# ── Reply formatting ──────────────────────────────────────────────────────────

def _card_headline(extracted: dict) -> str:
    name    = extracted.get("name", "")
    title   = extracted.get("title", "")
    company = extracted.get("company", "")
    parts   = [p for p in [name, title, f"@ {company}" if company else ""] if p]
    return ", ".join(parts) or "Unknown"


def format_inbox_reply(extracted: dict, inbox_id: str, attempt: int = 1) -> str:
    headline = _card_headline(extracted)
    conf     = extracted.get("confidence", 0.0)

    lines = [f"**Inbox** — {headline}"]

    detail = []
    if extracted.get("email"):
        detail.append(f"email: {extracted['email']}")
    if extracted.get("phone"):
        detail.append(f"phone: {extracted['phone']}")
    if detail:
        lines.append("  " + "  |  ".join(detail))
    if extracted.get("website"):
        lines.append(f"  website: {extracted['website']}")
    if extracted.get("address"):
        lines.append(f"  address: {extracted['address']}")
    for s in extracted.get("social", []):
        lines.append(f"  social: {s}")

    attempt_str = f"  (attempt {attempt})" if attempt > 1 else ""
    lines.append(f"  confidence: {conf:.0%}{attempt_str}  |  image saved")

    for f in extracted.get("missing_fields", []):
        lines.append(f"  ⚠️ {f} not readable")
    if extracted.get("notes"):
        lines.append(f"  _{extracted['notes']}_")

    lines.append("")
    lines.append("note <text>  to save  ·  rescan  if fields are wrong  ·  discard")
    return "\n".join(lines)


def format_committed_reply(extracted: dict, people_id: str, meet_note: str = "") -> str:
    headline = _card_headline(extracted)
    lines = [f"**Committed** — {headline} → people"]
    if meet_note:
        lines.append(f"  note: {meet_note}")
    lines.append(f"  ID: `{people_id}`")
    return "\n".join(lines)


def format_discarded_reply(extracted: dict) -> str:
    headline = _card_headline(extracted)
    return f"**Discarded** — {headline}\n  Image retained in S3 for audit."


# ── Matrix helpers ────────────────────────────────────────────────────────────

async def send_reply(room: MatrixRoom, message: str, client: AsyncClient):
    await bot_common.send_text(client, room.room_id, message)


# ── Image callback ────────────────────────────────────────────────────────────

async def image_callback(room: MatrixRoom, event: RoomMessageImage,
                         client: AsyncClient, bot_user_id: str, api_key: str):
    if event.sender == bot_user_id:
        return
    if event.server_timestamp < BOT_START_MS:
        return
    if event.event_id in _processed_events:
        return
    _processed_events.add(event.event_id)

    if not bot_common.is_allowed(event.sender, ALLOWED_USERS):
        logger.warning(f"Unauthorized image from: {event.sender}")
        return

    mxc_url    = event.url
    event_ctx  = get_event_context()
    event_name = event_ctx["event_name"] if event_ctx else ""

    logger.info(f"Card image from {event.sender}: {mxc_url}" +
                (f" [event: {event_name}]" if event_name else ""))
    stats["cards"] += 1

    await send_reply(room, "Processing card...", client)

    # Download from Matrix homeserver
    media = await bot_common.fetch_media(client, room.room_id, mxc_url, "image", "image/jpeg")
    if media is None:
        return
    image_bytes, media_type = media

    # Upload to S3 — fail hard if S3 is unavailable
    oid = ObjectId()
    s3_key = await bot_common.save_media(client, room.room_id, S3_BUCKET, image_bytes, media_type,
                                         str(oid), default_ext="jpg",
                                         fail_msg="⚠️ S3 upload failed — card not saved")
    if s3_key is None:
        return

    if not api_key:
        await send_reply(room, "⚠️ ANTHROPIC_API_KEY not configured.", client)
        return

    # Vision extraction
    try:
        extracted = await extract_card(image_bytes, media_type, api_key)
    except Exception as e:
        await send_reply(room, f"⚠️ Vision API error: {e}", client)
        return

    confidence = extracted.get("confidence", 0.0)
    logger.info(f"Extraction confidence: {confidence:.2f}")

    # Write to inbox regardless of confidence
    db = get_db()
    if db is None:
        await send_reply(room, "⚠️ MongoDB unavailable — card not saved.", client)
        return

    write_inbox(db, oid, extracted, mxc_url, S3_BUCKET, s3_key, event.sender, event_name)
    stats["stored"] += 1

    inbox_id = str(oid)
    reply    = format_inbox_reply(extracted, inbox_id)
    logger.info(f"Inbox write: {inbox_id} (confidence={confidence:.2f}, sender={event.sender})")
    await send_reply(room, reply, client)


# ── Commands ──────────────────────────────────────────────────────────────────
# The first word is the command (voice-friendly: no slash, case and trailing punctuation
# ignored). Plain chat is ignored. Old slash forms get a one-line hint.

COMMANDS = ("note", "rescan", "discard", "pending", "event", "status", "help")
ALIASES  = {"save": "note", "commit": "note"}   # what people naturally say to keep a card
OLD_COMMANDS = {"commit": "note <text>", "reextract": "rescan", "discard": "discard",
                "pending": "pending", "event": "event <name>", "status": "status", "help": "help"}


def parse_command(body: str) -> tuple[str, str, bool]:
    """Returns (command, rest of text, had_slash). command is "" when the first word isn't one."""
    text = body.strip()
    slash = text.startswith('/')
    text = text.lstrip('/').strip()
    first, _, rest = text.partition(' ')
    word = first.lower().strip('.,!?:;')
    word = ALIASES.get(word, word)
    return (word if word in COMMANDS else ""), rest.strip(), slash


# ── Text callback ─────────────────────────────────────────────────────────────

async def text_callback(room: MatrixRoom, event: RoomMessage,
                        client: AsyncClient, bot_user_id: str, api_key: str):
    if event.sender == bot_user_id:
        return
    if event.server_timestamp < BOT_START_MS:
        return
    if not hasattr(event, 'body') or not event.body:
        return
    if not isinstance(event, RoomMessageText):
        return

    cmd, rest, slash = parse_command(event.body)
    if not cmd:
        if not bot_common.is_allowed(event.sender, ALLOWED_USERS):
            return
        if slash:   # an old /command: point at the new word
            old = event.body.strip().lstrip('/').split(' ', 1)[0].lower()
            hint = OLD_COMMANDS.get(old)
            if hint:
                await send_reply(room, f"Commands no longer use a slash — now: `{hint}` (try `help`)", client)
            return
        # Not a command. Stay quiet for chat, but if this sender has a card waiting, a
        # missed command is likely: say so instead of leaving them guessing.
        db = get_db()
        if db is not None and get_last_pending(db, event.sender) is not None:
            await send_reply(room, "Not a command — a card is waiting: `note [text]` (or `save`) · "
                                   "`rescan` · `discard` · `help`", client)
        return

    if not bot_common.is_allowed(event.sender, ALLOWED_USERS):
        logger.warning(f"Unauthorized command from: {event.sender}")
        return

    if cmd == "help":
        await send_reply(room, f"""\
**Card Capture Bot**

Drop any business card photo — no command needed.
Image is saved to S3, extracted, and held for review.
Commands are the first word, no slash:

  note [text]     — save the last card to people; the text is its note (also: save, commit)
  rescan          — re-run vision on the last card's S3 image
  discard         — discard the last card (image kept for audit)
  pending         — show all cards waiting in the inbox
  event <name>    — tag new scans with an event ({DEFAULT_EVENT_HOURS:g}h, or until a new event or clear)
  event           — show the current event and time remaining
  event clear     — cancel the current event
  status          — MongoDB + S3 + session stats
  help            — this message""", client)

    elif cmd == "note":
        db = get_db()
        if db is None:
            await send_reply(room, "⚠️ MongoDB unavailable.", client)
            return
        inbox_doc = get_last_pending(db, event.sender)
        if inbox_doc is None:
            await send_reply(room, "No pending card to commit. Drop a card image first.", client)
            return
        meet_note = rest
        try:
            people_id = commit_inbox(db, inbox_doc, meet_note)
            stats["committed"] += 1
            reply = format_committed_reply(inbox_doc.get("extracted", {}), people_id, meet_note)
            logger.info(f"Committed inbox {inbox_doc['_id']} → people {people_id}")
        except Exception as e:
            logger.error(f"Commit failed: {e}")
            await send_reply(room, f"⚠️ Commit failed: {e}", client)
            return
        await send_reply(room, reply, client)

    elif cmd == "rescan":
        db = get_db()
        if db is None:
            await send_reply(room, "⚠️ MongoDB unavailable.", client)
            return
        inbox_doc = get_last_pending(db, event.sender)
        if inbox_doc is None:
            await send_reply(room, "No pending card to re-extract.", client)
            return
        if not api_key:
            await send_reply(room, "⚠️ ANTHROPIC_API_KEY not configured.", client)
            return

        await send_reply(room, "Re-extracting from S3 image...", client)

        try:
            image_bytes, media_type = fetch_s3_image(
                inbox_doc["card_image_bucket"], inbox_doc["card_image_key"]
            )
            extracted = await extract_card(image_bytes, media_type, api_key)
        except Exception as e:
            logger.error(f"Re-extraction failed: {e}")
            await send_reply(room, f"⚠️ Re-extraction failed: {e}", client)
            return

        attempt = inbox_doc.get("extraction_attempts", 1) + 1
        db.inbox.update_one(
            {"_id": inbox_doc["_id"]},
            {"$set": {
                "extracted":           extracted,
                "confidence":          extracted.get("confidence", 0.0),
                "extraction_attempts": attempt,
            }}
        )
        reply = format_inbox_reply(extracted, str(inbox_doc["_id"]), attempt)
        logger.info(f"Re-extracted inbox {inbox_doc['_id']} (attempt {attempt})")
        await send_reply(room, reply, client)

    elif cmd == "discard":
        db = get_db()
        if db is None:
            await send_reply(room, "⚠️ MongoDB unavailable.", client)
            return
        inbox_doc = get_last_pending(db, event.sender)
        if inbox_doc is None:
            await send_reply(room, "No pending card to discard.", client)
            return
        db.inbox.update_one(
            {"_id": inbox_doc["_id"]},
            {"$set": {"status": "discarded"}}
        )
        reply = format_discarded_reply(inbox_doc.get("extracted", {}))
        logger.info(f"Discarded inbox {inbox_doc['_id']}")
        await send_reply(room, reply, client)

    elif cmd == "pending":
        db = get_db()
        if db is None:
            await send_reply(room, "⚠️ MongoDB unavailable.", client)
            return
        pending = list(db.inbox.find(
            {"status": "pending"},
            sort=[("captured_at", -1)]
        ).limit(20))
        if not pending:
            await send_reply(room, "**Pending** — inbox is empty.", client)
            return
        lines = [f"**Pending** — {len(pending)} card(s) waiting"]
        for i, doc in enumerate(pending, 1):
            ext      = doc.get("extracted", {})
            headline = _card_headline(ext)
            sender   = doc.get("sender", "?")
            conf     = doc.get("confidence", 0.0)
            lines.append(f"  {i}. {headline}  ({sender}, {conf:.0%})")
        await send_reply(room, "\n".join(lines), client)

    elif cmd == "event":
        if not rest:
            ctx = get_event_context()
            if ctx:
                remaining = format_time_remaining(ctx["expires_at"])
                await send_reply(room,
                    f"**Event:** {ctx['event_name']}  ({remaining})\n"
                    f"Set at: {ctx['set_at'][:16].replace('T', ' ')} UTC\n"
                    f"`event clear` to cancel", client)
            else:
                await send_reply(room,
                    "No event set.\n`event <name>` to tag scans.", client)
        elif rest.lower().strip('.,!?:;') == "clear":
            clear_event_context()
            await send_reply(room, "Event cleared — scans will not be tagged.", client)
        else:
            hours = DEFAULT_EVENT_HOURS
            name  = rest.rstrip(".!?")
            set_event_context(name, hours)
            await send_reply(room,
                f"**Event set:** {name}\n"
                f"All card scans tagged for the next {hours:.0f}h.\n"
                f"`event clear` to cancel early.", client)

    elif cmd == "status":
        db   = get_db()
        inp  = stats["input_tokens"]
        out  = stats["output_tokens"]
        cost = bot_common.estimate_cost(VISION_MODEL, inp, out)
        ctx  = get_event_context()

        mongo_ok = db is not None
        s3_ok    = False
        try:
            get_s3().head_bucket(Bucket=S3_BUCKET)
            s3_ok = True
        except Exception:
            pass

        pending_count = 0
        if mongo_ok:
            try:
                pending_count = db.inbox.count_documents({"status": "pending"})
            except Exception:
                pass

        event_line = (f"\n**Event:** {ctx['event_name']}  ({format_time_remaining(ctx['expires_at'])})"
                      if ctx else "")

        await send_reply(room, f"""\
**Card Capture Bot — Status**

**MongoDB:** {'connected' if mongo_ok else 'unavailable'}
**S3:** {'connected' if s3_ok else 'unavailable'}  ({S3_ENDPOINT_URL}/{S3_BUCKET})
**Inbox:** {pending_count} pending
**Session:** {stats['cards']} cards · {stats['stored']} in inbox · {stats['committed']} committed
**API:** {stats['api_calls']} calls · {inp:,} in / {out:,} out · ${cost:.4f}
**Model:** {VISION_MODEL}{event_line}""", client)



# ── Secrets ───────────────────────────────────────────────────────────────────

# Vault AppRole mode: which secrets this bot reads, and the env var each one fills.
VAULT_SECRETS = [
    ("runtime/{bot_host}/{bot_name}/mongodb",     {"uri": "BRAIN2_MONGODB_URI"}),
    ("runtime/{bot_host}/{bot_name}/rustfs",      {"access_key": "S3_ACCESS_KEY",
                                                   "secret_key": "S3_SECRET_KEY"}),
    ("infrastructure/{anthropic_host}/anthropic", {"api_key": "ANTHROPIC_API_KEY"}),
]
TOKEN_ENV = "MATRIX_CARD_CAPTURE_TOKEN"


# ── Main ──────────────────────────────────────────────────────────────────────

async def main():
    cfg = bot_common.BotConfig.from_env()

    device_id = None
    if bot_common.vault_mode():
        device_id = bot_common.load_vault_credentials(cfg, VAULT_SECRETS, TOKEN_ENV)["device_id"]

    token   = bot_common.require_secret(TOKEN_ENV)
    api_key = bot_common.load_secret('ANTHROPIC_API_KEY')

    db  = get_db()
    ctx = get_event_context()

    # Ensure S3 bucket exists before accepting cards
    try:
        ensure_bucket(S3_BUCKET)
        s3_status = f"✓ ({S3_ENDPOINT_URL}/{S3_BUCKET})"
    except Exception as e:
        s3_status = f"✗ {e}"
        logger.error(f"S3 bucket check failed: {e}")

    print("=" * 72)
    print("Card Capture Bot")
    print(f"  Homeserver     : {cfg.homeserver_url}")
    print(f"  Bot user       : {cfg.bot_user_id}")
    print(f"  Room           : {cfg.room}")
    print(f"  MongoDB        : {'connected' if db is not None else 'UNAVAILABLE'}")
    print(f"  S3             : {s3_status}")
    print(f"  API key        : {'✓' if api_key else '✗ missing'}")
    print(f"  Min confidence : {MIN_CONFIDENCE:.0%}")
    print(f"  Allowed users  : {bot_common.describe_allowed(ALLOWED_USERS)}")
    if ctx:
        print(f"  Event          : {ctx['event_name']} ({format_time_remaining(ctx['expires_at'])})")
    print("=" * 72)

    client = bot_common.new_client(cfg, token, device_id)
    bot_user_id = cfg.bot_user_id

    async def _image_cb(room, event):
        await image_callback(room, event, client, bot_user_id, api_key)

    async def _text_cb(room, event):
        await text_callback(room, event, client, bot_user_id, api_key)

    client.add_event_callback(_image_cb, RoomMessageImage)
    client.add_event_callback(_text_cb, RoomMessage)

    await bot_common.run_bot(client, cfg.room)


if __name__ == "__main__":
    bot_common.run(main)
