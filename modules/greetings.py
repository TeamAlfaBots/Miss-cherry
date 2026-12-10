# ╔══════════════════════════════════════════╗
# ║   Miss Cherry - Greetings (Welcome)      ║
# ║   Rich message · photo first · buttons   ║
# ╚══════════════════════════════════════════╝
#
# WELCOME MESSAGE LAYOUT (rich message)
#     [ photo / video / gif ]   ← group profile photo, taken automatically
#     your text with fillings
#     [Button] [Button]         ← green / blue / red buttons
#
# Commands (group admins)
#   /welcome on|off          welcome chalu / band
#   /swelcome <text>         welcome set karo  (/setwelcome bhi chalta hai)
#       … or reply to a photo / video / gif with /swelcome → that media + its
#         caption becomes the welcome   (text after the command replaces the caption)
#   /resetwelcome            default par wapas
#   /testwelcome             preview
#   /goodbye on|off · /setgoodbye <text> · /resetgoodbye · /cleanwelcome on|off
#
# Fillings (any place, any order, any number of times):
#   {mention} {fullname} {first} {username} {chatname} {id}
#
# Buttons (one line = one row; "|" puts several buttons in one row):
#   Button: Support - @username - green
#   Button: Channel - t.me/xyz - blue | Rules - https://example.com - red
#   colors: green · blue · red   (blue if left out)   target: @username or a link
#
# Owner only
#   /sdefaultmsg             the DEFAULT welcome that every group WITHOUT its own
#                            welcome gets (same text / media / buttons rules)
#   /resetdefaultmsg         remove that default
#
# Media priority:  group's own media  >  owner default media  >  group profile photo

import asyncio
import html
import io
import re
import secrets
import sys
import time
from collections import OrderedDict

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, ChatMemberUpdated, Message

from core.compat import enum_name, member_status
from core.config import cfg
from core.database import db, get_greeting, set_greeting
from core.filters import owner_filter, can_change_info_filter
from core.logger import logger
from core.translator import _
from utils import rich as R
from utils.helpers import mention
from utils.keyboard import back_close_rows
from utils.rich import b, edit_menu, to_inline

# ── settings ───────────────────────────────────────────────────
PUBLIC_BASE_URL = ""          # e.g. "https://miss-cherry.onrender.com"  (empty = Render's RENDER_EXTERNAL_URL)
MAX_MEDIA_BYTES = 20 * 1024 * 1024
URL_LIFETIME = 300            # temporary media link lives this many seconds
MAX_BUTTONS = 8
CLEAN_AFTER = 300             # /cleanwelcome deletes the welcome after this

COLORS = {"green": "success", "blue": "primary", "red": "danger"}
MEDIA_TYPES = ("photo", "video", "animation")


# ══════════════════════════════════════════════
#  temporary public link for media  (rich messages only accept http(s) URLs)
# ══════════════════════════════════════════════
_served: dict = {}            # token -> (bytes, content-type, expires)
_hook_installed = False


def _public_base() -> str:
    import os
    return (PUBLIC_BASE_URL or os.environ.get("RENDER_EXTERNAL_URL", "")).strip().rstrip("/")


def _install_http_hook() -> bool:
    """Teach the existing Render health-check server (main.py) to serve /wp/<token>.<ext>."""
    global _hook_installed
    if _hook_installed:
        return True
    handler = getattr(sys.modules.get("__main__"), "HealthCheckHandler", None)
    if handler is None:
        return False
    original = handler.do_GET

    def do_GET(self):
        if self.path.startswith("/wp/"):
            token = self.path[4:].split("?")[0].rsplit(".", 1)[0]
            item = _served.get(token)
            if item and item[2] > time.time():
                self.send_response(200)
                self.send_header("Content-Type", item[1])
                self.send_header("Content-Length", str(len(item[0])))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(item[0])
            else:
                self.send_response(404)
                self.end_headers()
            return
        return original(self)

    handler.do_GET = do_GET
    _hook_installed = True
    return True


_install_http_hook()


def _serve(data: bytes, kind: str):
    """Returns a temporary public URL for `data`, or None if that is impossible here."""
    base = _public_base()
    if not base or not data or not _install_http_hook():
        return None
    now = time.time()
    for k in [k for k, v in _served.items() if v[2] < now]:
        _served.pop(k, None)
    if len(_served) > 200:
        _served.clear()
    token = secrets.token_urlsafe(16)
    ctype, ext = ("image/jpeg", "jpg") if kind == "photo" else ("video/mp4", "mp4")
    _served[token] = (data, ctype, now + URL_LIFETIME)
    return f"{base}/wp/{token}.{ext}"


# ══════════════════════════════════════════════
#  media helpers
# ══════════════════════════════════════════════
_gp_cache: OrderedDict = OrderedDict()


async def _download(client: Client, file_id: str, size: int = 0):
    if size and size > MAX_MEDIA_BYTES:
        return None
    try:
        bio = await client.download_media(file_id, in_memory=True)
        data = bio.getvalue() if bio else None
    except Exception as e:
        logger.warning(f"[Welcome] media download failed: {e!r}")
        return None
    return data if data and len(data) <= MAX_MEDIA_BYTES else None


async def _group_photo(client: Client, chat_id: int):
    """Bytes of the group's profile photo (None if it has none)."""
    try:
        chat = await client.get_chat(chat_id)
    except Exception:
        return None
    ph = getattr(chat, "photo", None)
    if not ph:
        return None
    uid = getattr(ph, "big_photo_unique_id", None) or ph.big_file_id
    if uid in _gp_cache:
        _gp_cache.move_to_end(uid)
        return _gp_cache[uid]
    data = await _download(client, ph.big_file_id)
    if data:
        _gp_cache[uid] = data
        while len(_gp_cache) > 30:
            _gp_cache.popitem(last=False)
    return data


def _extract_media(msg: Message):
    """{'type','file_id','size'} of a photo / video / gif message, else None."""
    if not msg:
        return None
    for t in MEDIA_TYPES:
        m = getattr(msg, t, None)
        if m is not None:
            return {"type": t, "file_id": m.file_id, "size": int(getattr(m, "file_size", 0) or 0)}
    return None


def _bio(data: bytes, kind: str) -> io.BytesIO:
    bio = io.BytesIO(data)
    bio.name = "welcome.jpg" if kind == "photo" else "welcome.mp4"
    return bio


# ══════════════════════════════════════════════
#  text: fillings + buttons
# ══════════════════════════════════════════════
def _fill(text: str, user, chat) -> str:
    first = html.escape(getattr(user, "first_name", "") or "")
    last = html.escape(getattr(user, "last_name", "") or "")
    full = (f"{first} {last}").strip() or "User"
    uname = f"@{user.username}" if getattr(user, "username", None) else full
    return (
        text.replace("{mention}", mention(user))
            .replace("{fullname}", full)
            .replace("{first}", first or full)
            .replace("{username}", uname)
            .replace("{chatname}", html.escape(getattr(chat, "title", None) or "this chat"))
            .replace("{id}", str(user.id))
    )


_BTN_LINE = re.compile(r"^\s*(?:buttons?|btn)\s*:-?\s*(.+?)\s*$", re.I)
_BTN_SPEC = re.compile(r"^(?P<text>(?:(?!\s-\s).)+?)\s+-\s+(?P<target>\S+)(?:\s+-\s+(?P<color>\S+))?$")
_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")


def _norm_target(t: str):
    t = t.strip()
    if t.startswith("@") and _USERNAME.fullmatch(t[1:]):
        return "https://t.me/" + t[1:]
    if _USERNAME.fullmatch(t):
        return "https://t.me/" + t
    low = t.lower()
    if low.startswith(("t.me/", "telegram.me/")):
        return "https://" + t
    if low.startswith(("http://", "https://", "tg://")):
        return t
    return None


def split_buttons(text: str):
    """text with `Button:` lines → (clean text, rows, errors). rows = [[{t,u,s}, ...], ...]"""
    keep, rows, errs, total = [], [], [], 0
    for line in (text or "").split("\n"):
        m = _BTN_LINE.match(line)
        if not m:
            keep.append(line)
            continue
        row = []
        for part in m.group(1).split("|"):
            part = part.strip()
            sm = _BTN_SPEC.match(part)
            if not sm:
                errs.append(f"“{part}” → Text - @username/link - green|blue|red")
                continue
            url = _norm_target(sm.group("target"))
            color = (sm.group("color") or "blue").lower()
            if sm.group("target").lower() in COLORS:          # "Join - green": the link is missing
                url = None
            if not url:
                errs.append(f"“{part}” → link ya @username galat hai")
                continue
            if color not in COLORS:
                errs.append(f"“{part}” → color sirf green / blue / red")
                continue
            if total >= MAX_BUTTONS:
                errs.append(f"max {MAX_BUTTONS} buttons")
                break
            row.append({"t": sm.group("text").strip(), "u": url, "s": COLORS[color]})
            total += 1
        if row:
            rows.append(row[:3])
    return "\n".join(keep).strip(), rows, errs


def _rows(buttons: list) -> list:
    return [[b(x["t"], url=x["u"], style=x["s"]) for x in row] for row in (buttons or [])]


def _command_html(message: Message) -> str:
    """Text after the command. Telegram formatting (bold / italic ...) is kept as HTML;
    plain text stays plain, so typed <b>tags</b> keep working too."""
    parts = (message.text or "").split(None, 1)
    if len(parts) < 2:
        return ""
    plain_kinds = {"bot_command", "mention", "url", "hashtag", "cashtag", "email", "phone_number"}
    ents = message.entities or []
    if any(enum_name(e.type) not in plain_kinds for e in ents):
        h = message.text.html.split(None, 1)
        return h[1] if len(h) > 1 else ""
    return parts[1]


def _parse_set(message: Message):
    """Reads /swelcome (or /sdefaultmsg).  → (spec dict | None, errors list)"""
    rep = message.reply_to_message
    base_text, media = "", None
    if rep:
        media = _extract_media(rep)
        if media:
            base_text = rep.caption.html if getattr(rep, "caption", None) else ""
        elif getattr(rep, "text", None):
            base_text = rep.text.html
        else:
            return None, ["Ye message type supported nahi hai (photo / video / gif / text par reply karo)."]
    t1, b1, e1 = split_buttons(base_text)
    t2, b2, e2 = split_buttons(_command_html(message))
    text, buttons = (t2 or t1), (b2 or b1)
    if not text and not media:
        return None, []
    return {"text": text, "media": media, "buttons": buttons}, e1 + e2


# ══════════════════════════════════════════════
#  owner default message
# ══════════════════════════════════════════════
_default_cache = {"v": None, "t": 0.0}


async def get_default() -> dict:
    if _default_cache["v"] is not None and time.monotonic() - _default_cache["t"] < 30:
        return _default_cache["v"]
    doc = await db.bot_settings.find_one({"_id": "default_welcome"}) or {}
    _default_cache.update(v=doc, t=time.monotonic())
    return doc


async def _save_default(spec: dict):
    await db.bot_settings.update_one(
        {"_id": "default_welcome"},
        {"$set": {"text": spec["text"], "media": spec["media"], "buttons": spec["buttons"]}},
        upsert=True,
    )
    _default_cache["v"] = None


async def _clear_default():
    await db.bot_settings.delete_one({"_id": "default_welcome"})
    _default_cache["v"] = None


# ══════════════════════════════════════════════
#  sending the welcome
# ══════════════════════════════════════════════
async def _send_welcome(client: Client, chat, user, spec: dict) -> list:
    """Rich message (photo first, text, buttons inside). Falls back to a classic photo
    message, then plain text. Returns the sent messages."""
    chat_id = chat.id
    text = _fill(spec.get("text") or "", user, chat)
    rows = _rows(spec.get("buttons") or [])
    media = spec.get("media")

    # which media?  group's own / owner default → else the group's profile photo
    kind, data, file_id = None, None, None
    if media and media.get("file_id"):
        kind, file_id = media["type"], media["file_id"]
    else:
        data = await _group_photo(client, chat_id)
        kind = "photo" if data else None

    # ── 1. rich message ────────────────────────────────────────
    if R.rich_enabled():
        try:
            head = ""
            if kind:
                if data is None:
                    data = await _download(client, file_id, (media or {}).get("size", 0))
                url = _serve(data, kind) if data else None
                if url:
                    u = html.escape(url, quote=True)
                    head = f'<img src="{u}"/>' if kind == "photo" else f'<video src="{u}"></video>'
            if head or not kind:               # media is either in, or there is none → rich
                rm = R.InputRichMessage(html=head + R.text_to_rich(text) + R.rows_to_rich(rows))
                sent = await client.send_rich_message(chat_id, rich_message=rm)
                logger.info(f"[Welcome] sent as rich message ({'with ' + kind if head else 'text only'})")
                return [sent]
        except Exception as e:
            logger.warning(f"[Welcome] rich welcome failed, using classic: {e!r}")

    # ── 2. classic media message (photo first) ─────────────────
    markup = to_inline(rows) if rows else None
    sent = []
    try:
        if kind:
            caption = text if len(text) <= 1000 else None
            if file_id:
                sender = getattr(client, {"photo": "send_photo", "video": "send_video", "animation": "send_animation"}[kind])
                m = await sender(chat_id, file_id, caption=caption, reply_markup=markup if caption is not None else None)
            else:
                if data is None:
                    data = await _group_photo(client, chat_id)
                m = await client.send_photo(chat_id, _bio(data, "photo"), caption=caption,
                                            reply_markup=markup if caption is not None else None)
            sent.append(m)
            if caption is not None:
                return sent
        # ── 3. text ────────────────────────────────────────────
        sent.append(await client.send_message(chat_id, text or "👋", reply_markup=markup))
    except Exception as e:
        logger.warning(f"[Welcome] could not send welcome in {chat_id}: {e!r}")
    return sent


async def _welcome_spec(chat_id: int, data: dict) -> dict:
    """The group's own welcome, else the owner's default, else the built-in text."""
    own_text, own_media, own_buttons = data.get("welcome_text") or "", data.get("welcome_media"), data.get("welcome_buttons") or []
    if own_text or own_media:
        return {"text": own_text, "media": own_media, "buttons": own_buttons}
    default = await get_default()
    if default.get("text") or default.get("media"):
        return {"text": default.get("text") or "", "media": default.get("media"), "buttons": default.get("buttons") or []}
    return {"text": await _(chat_id, "greetings.default_welcome"), "media": None, "buttons": []}


async def _delete_later(client: Client, chat_id: int, msgs: list, delay: int):
    await asyncio.sleep(delay)
    for m in msgs:
        try:
            await client.delete_messages(chat_id, m.id)
        except Exception:
            pass


# ══════════════════════════════════════════════
#  admin commands
# ══════════════════════════════════════════════
def _onoff(message: Message) -> bool:
    args = message.text.split(None, 1)
    return args[1].strip().lower() in ("yes", "on") if len(args) > 1 else True


@Client.on_message(filters.command("welcome") & ~filters.private & can_change_info_filter)
async def cmd_welcome(client: Client, message: Message):
    val = _onoff(message)
    await set_greeting(message.chat.id, "welcome_enabled", val)
    await message.reply(await _(message.chat.id, "greetings.welcome_on" if val else "greetings.welcome_off"))


@Client.on_message(filters.command("goodbye") & ~filters.private & can_change_info_filter)
async def cmd_goodbye(client: Client, message: Message):
    val = _onoff(message)
    await set_greeting(message.chat.id, "goodbye_enabled", val)
    await message.reply(await _(message.chat.id, "greetings.goodbye_on" if val else "greetings.goodbye_off"))


USAGE = (
    "<b>Welcome set karne ke 2 tareeke:</b>\n"
    "1) <code>/swelcome Swagat hai {mention}, {chatname} me!</code>\n"
    "2) Kisi <b>photo / video / gif</b> par reply karke <code>/swelcome</code> (caption text ban jata hai)\n\n"
    "<b>Fillings:</b> <code>{mention}</code> <code>{fullname}</code> <code>{first}</code> "
    "<code>{username}</code> <code>{chatname}</code> <code>{id}</code>\n\n"
    "<b>Buttons</b> (alag line me):\n"
    "<code>Button: Support - @username - green</code>\n"
    "<code>Button: Channel - t.me/xyz - blue | Rules - https://site.com - red</code>"
)


async def _report(message: Message, errs: list, what: str):
    text = f"✅ {what}"
    if errs:
        text += "\n\n⚠️ <b>Ye buttons nahi lage:</b>\n" + "\n".join(f"• {html.escape(e)}" for e in errs)
    await message.reply(text)


@Client.on_message(filters.command(["swelcome", "setwelcome"]) & ~filters.private & can_change_info_filter)
async def cmd_swelcome(client: Client, message: Message):
    spec, errs = _parse_set(message)
    if not spec:
        return await message.reply((("⚠️ " + "\n".join(errs) + "\n\n") if errs else "") + USAGE)
    chat_id = message.chat.id
    await set_greeting(chat_id, "welcome_text", spec["text"])
    await set_greeting(chat_id, "welcome_media", spec["media"])
    await set_greeting(chat_id, "welcome_buttons", spec["buttons"])
    await _report(message, errs, "Welcome message set ho gaya. Preview neeche 👇")
    if message.from_user:
        await _send_welcome(client, message.chat, message.from_user, spec)


@Client.on_message(filters.command(["resetwelcome", "resetwelcom"]) & ~filters.private & can_change_info_filter)
async def cmd_resetwelcome(client: Client, message: Message):
    chat_id = message.chat.id
    await set_greeting(chat_id, "welcome_text", "")
    await set_greeting(chat_id, "welcome_media", None)
    await set_greeting(chat_id, "welcome_buttons", [])
    await message.reply(await _(chat_id, "greetings.welcome_reset"))


@Client.on_message(filters.command("testwelcome") & ~filters.private & can_change_info_filter)
async def cmd_testwelcome(client: Client, message: Message):
    if not message.from_user:
        return
    spec = await _welcome_spec(message.chat.id, await get_greeting(message.chat.id))
    await _send_welcome(client, message.chat, message.from_user, spec)


@Client.on_message(filters.command("setgoodbye") & ~filters.private & can_change_info_filter)
async def cmd_setgoodbye(client: Client, message: Message):
    text = _command_html(message)
    if not text:
        return await message.reply("Usage: <code>/setgoodbye &lt;text&gt;</code>  (fillings: {mention} {fullname} {first} {username} {chatname} {id})")
    await set_greeting(message.chat.id, "goodbye_text", text)
    await message.reply(await _(message.chat.id, "greetings.goodbye_set"))


@Client.on_message(filters.command("resetgoodbye") & ~filters.private & can_change_info_filter)
async def cmd_resetgoodbye(client: Client, message: Message):
    await set_greeting(message.chat.id, "goodbye_text", "")
    await message.reply(await _(message.chat.id, "greetings.goodbye_reset"))


@Client.on_message(filters.command("cleanwelcome") & ~filters.private & can_change_info_filter)
async def cmd_cleanwelcome(client: Client, message: Message):
    val = _onoff(message)
    await set_greeting(message.chat.id, "clean_welcome", val)
    await message.reply(await _(message.chat.id, "greetings.clean_on" if val else "greetings.clean_off"))


# ── owner only ─────────────────────────────────────────────────
@Client.on_message(filters.command("sdefaultmsg") & owner_filter)
async def cmd_sdefaultmsg(client: Client, message: Message):
    spec, errs = _parse_set(message)
    if not spec:
        return await message.reply((("⚠️ " + "\n".join(errs) + "\n\n") if errs else "") +
                                   "👑 <b>Default welcome</b> (jin groups ka apna welcome nahi hai unko ye jayega)\n\n" + USAGE.replace("/swelcome", "/sdefaultmsg"))
    await _save_default(spec)
    await _report(message, errs, "Default welcome set ho gaya. Ab jin groups ka apna welcome nahi hai unme ye jayega. Preview neeche 👇")
    if message.from_user:
        await _send_welcome(client, message.chat, message.from_user, spec)


@Client.on_message(filters.command("resetdefaultmsg") & owner_filter)
async def cmd_resetdefaultmsg(client: Client, message: Message):
    await _clear_default()
    await message.reply("✅ Default welcome hata diya. Ab bot ka built-in welcome use hoga.")


# ══════════════════════════════════════════════
#  join / leave
# ══════════════════════════════════════════════
@Client.on_chat_member_updated(~filters.private, group=1)
async def greet_handler(client: Client, update: ChatMemberUpdated):
    old = member_status(update.old_chat_member)
    new = member_status(update.new_chat_member)
    chat = update.chat
    member = update.new_chat_member or update.old_chat_member
    if not member:
        return
    user = member.user
    if not user or user.is_bot:
        return
    data = await get_greeting(chat.id)

    # Welcome
    if old in ("left", "banned") and new in ("member", "restricted"):
        if not data.get("welcome_enabled", True):
            return
        spec = await _welcome_spec(chat.id, data)
        sent = await _send_welcome(client, chat, user, spec)
        if sent and data.get("clean_welcome"):
            asyncio.create_task(_delete_later(client, chat.id, sent, CLEAN_AFTER))

    # Goodbye
    elif old in ("member", "restricted") and new in ("left", "banned"):
        if not data.get("goodbye_enabled", False):
            return
        default = await _(chat.id, "greetings.default_goodbye")
        text = _fill(data.get("goodbye_text") or default, user, chat)
        try:
            await client.send_message(chat.id, text)
        except Exception:
            pass


# ══════════════════════════════════════════════
#  help page (replaces the old text in the help menu)
# ══════════════════════════════════════════════
HELP_TEXT = """👋 <b>Greetings</b>

Naye members ka swagat: <b>photo + text + buttons</b> ke saath rich message!

<b>Commands (admin):</b>
- <code>/welcome on</code> | <code>off</code> — Welcome chalu / band
- <code>/swelcome</code> &lt;text&gt; — Welcome set karo
- Photo / video / gif par reply karke <code>/swelcome</code> — wo media welcome ban jata hai
- <code>/resetwelcome</code> — Default par wapas
- <code>/testwelcome</code> — Preview dekho
- <code>/goodbye on</code> | <code>off</code>, <code>/setgoodbye</code> &lt;text&gt;, <code>/resetgoodbye</code>
- <code>/cleanwelcome on</code> | <code>off</code> — 5 min baad welcome auto-delete

<b>Fillings</b> (kisi bhi jagah, kisi bhi order me):
<code>{mention}</code> <code>{fullname}</code> <code>{first}</code> <code>{username}</code> <code>{chatname}</code> <code>{id}</code>

<b>Buttons</b> (alag line, ek line = ek row, <code>|</code> se ek row me kai):
<code>Button: Support - @username - green</code>
<code>Button: Channel - t.me/xyz - blue | Rules - https://site.com - red</code>
Colors: green, blue, red

<b>Photo:</b> media set na ho to group ki profile photo apne-aap upar aati hai.

<b>Owner:</b> <code>/sdefaultmsg</code> — sab default groups ka welcome, <code>/resetdefaultmsg</code>"""


@Client.on_callback_query(filters.regex(r"^help_greetings$"), group=-1)
async def cb_help_greetings(client: Client, query: CallbackQuery):
    photo = cfg.START_IMG if enum_name(query.message.chat.type) == "private" else None
    await edit_menu(query, HELP_TEXT, back_close_rows("help_menu"), photo=photo)
    query.stop_propagation()                       # start.py's old help text must not run
