# ╔══════════════════════════════════════════╗
# ║   Miss Cherry - Security (Bio / Abuse)   ║
# ╚══════════════════════════════════════════╝
#
#   /bioscan on|off       bio me link / @username / website wale users ke messages
#   /biofree <@user|id>   is user par bio scan nahi chalega  (/biounfree = wapas)
#   /abusescan on|off     gali / abuse words wale messages
#
# What happens
#   • the message is DELETED and the user gets a warning  (1/3, 2/3, ...)
#   • 3rd warning → muted for 30 minutes, counter resets
#   • bio warnings and abuse warnings are counted separately; a counter also
#     resets itself after 24 h without a new warning
#   • exempt: group admins, approved users, bot owners / sudo, bots, /biofree users
#
# Needs bot admin rights: "Delete messages" (+ "Restrict members" for the mute).
# Edit the word lists below to add / remove words.

import asyncio
import html
import re
import time
import unicodedata

from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import CallbackQuery, Message

from core.compat import enum_name, is_admin_status, is_chat_admin
from core.config import cfg
from core.database import db, get_chat_settings, set_chat_setting, is_approved
from core.filters import can_change_info_filter
from core.logger import logger
from utils.chat_helpers import do_mute, tban_until
from utils.helpers import get_target_user, mention
from utils import rich as R
from utils.keyboard import back_close_rows
from utils.rich import b, edit_menu, to_inline

# ── settings ───────────────────────────────────────────────────
WARN_LIMIT = 3             # warnings before the mute
MUTE_TIME = "30m"          # mute length after the last warning
NOTICE_TTL = 10            # warning messages delete themselves after N seconds
MASK_ABUSE_WORD = True     # show "m***d" instead of the full word in the warning
WARN_RESET_SECS = 24 * 3600
BIO_TTL_CLEAN = 30 * 60    # a clean bio is not re-checked for 30 min
BIO_TTL_LINK = 5 * 60      # a bio with a link is re-checked after 5 min (user may fix it)

# ══════════════════════════════════════════════
#  WORD LISTS  (checked after lower-casing, leetspeak and repeated-letter clean-up)
# ══════════════════════════════════════════════
# whole words only
ABUSE_WORDS = {
    # Hinglish
    "mc", "bc", "mkc", "bkl", "bsdk", "bhosdk", "bhosda", "lode", "lund", "lauda", "lawda", "laude",
    "gand", "gandu", "gaandu", "chut", "chutiya", "chutiye", "randi", "raand", "randwa",
    "harami", "haramkhor", "haramzada", "haramzade", "bhadwa", "bhadwe", "bhadve", "jhatu", "hijda",
    # English
    "fuck", "fucks", "fucked", "fucker", "fuckers", "fucking", "fck", "fuk", "fuking", "motherfucker",
    "bitch", "bitches", "bastard", "asshole", "assholes", "dickhead", "cunt", "slut", "sluts", "whore",
    "nigga", "nigger", "faggot", "retard", "retarded", "shit", "bullshit",
}
# long, very distinctive stems → also found inside longer words / with spaces between letters
ABUSE_STEMS = (
    "madarchod", "maderchod", "madrchod", "bhenchod", "behenchod", "bhosdike", "bhosadike", "bhosdika",
    "chutiya", "chutiye", "haramzade", "haramzada", "haramkhor", "motherfucker",
)
# Devanagari (matched as plain substrings)
ABUSE_DEVANAGARI = (
    "मादरचोद", "बहनचोद", "भेनचोद", "चूतिया", "चुतिया", "गांडू", "भोसड़ी", "भोसडी", "हरामी", "हरामखोर", "लौड़ा", "लौडा",
)

_LEET = str.maketrans({"@": "a", "4": "a", "3": "e", "1": "i", "!": "i", "0": "o", "$": "s", "5": "s", "7": "t", "8": "b"})


def _prep(text: str) -> str:
    t = unicodedata.normalize("NFKD", text).lower()          # 𝗳𝘂𝗰𝗸 / ｆｕｃｋ → fuck
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.replace("*", "").translate(_LEET)
    return re.sub(r"(.)\1{2,}", r"\1", t)                    # chutiyaaaa → chutiya


def find_abuse(text: str):
    """Returns the matched bad word or None."""
    if not text:
        return None
    low = text.lower()
    for w in ABUSE_DEVANAGARI:
        if w in low:
            return w
    toks = re.findall(r"[a-z]+", _prep(text))
    cand = set(toks)
    run = []
    for tk in toks + [""]:                                   # "m c", "b.c", "f u c k" → mc, bc, fuck
        if len(tk) == 1:
            run.append(tk)
            continue
        if len(run) >= 2:
            cand.add("".join(run))
        run = []
    hit = cand & ABUSE_WORDS
    if hit:
        return sorted(hit)[0]
    squashed = "".join(toks)
    for stem in ABUSE_STEMS:
        if stem in squashed:
            return stem
    return None


# ══════════════════════════════════════════════
#  BIO LINK DETECTION
# ══════════════════════════════════════════════
_BIO_RX = re.compile(
    r"""(?ix)
      (?:https?://|www\.|t\.me/|telegram\.(?:me|dog)/|tg://|joinchat)
    | (?<![\w@])@[a-z][a-z0-9_]{4,31}
    | \b[a-z0-9][a-z0-9-]{1,62}\.(?:com|net|org|in|me|io|co|xyz|info|link|gg|ly|app|site|online|shop|store
        |top|club|live|cc|tv|bio|fun|page|click|vip|biz|us|uk|ru|ir)\b
    """
)

_bio_cache: dict = {}           # user_id -> (has_link, expires monotonic)
_bio_sem = asyncio.Semaphore(4)
_flood_until = 0.0
_free_cache: dict = {}          # (chat_id, user_id) -> (bool, monotonic)
_locks: dict = {}
_tasks: set = set()


def _spawn(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


def _lock(key) -> asyncio.Lock:
    if len(_locks) > 5000:
        _locks.clear()
    return _locks.setdefault(key, asyncio.Lock())


async def _bio_has_link(client: Client, user_id: int) -> bool:
    global _flood_until
    now = time.monotonic()
    hit = _bio_cache.get(user_id)
    if hit and hit[1] > now:
        return hit[0]
    if now < _flood_until:                                   # Telegram told us to slow down → skip
        return False
    async with _bio_sem:
        try:
            chat = await client.get_chat(user_id)
            has = bool(_BIO_RX.search(getattr(chat, "bio", None) or ""))
            ttl = BIO_TTL_LINK if has else BIO_TTL_CLEAN
        except FloodWait as e:
            _flood_until = time.monotonic() + min(int(e.value), 600)
            logger.warning(f"[Security] FloodWait {e.value}s on get_chat — bio scan paused")
            return False
        except Exception as e:
            logger.debug(f"[Security] bio of {user_id} not readable: {e!r}")
            has, ttl = False, 300                            # fail open: never punish when unsure
    if len(_bio_cache) > 20000:
        _bio_cache.clear()
    _bio_cache[user_id] = (has, time.monotonic() + ttl)
    return has


async def _is_biofree(chat_id: int, user_id: int) -> bool:
    key = (chat_id, user_id)
    hit = _free_cache.get(key)
    if hit and time.monotonic() - hit[1] < 60:
        return hit[0]
    val = bool(await db.bio_free.find_one({"_id": f"{chat_id}:{user_id}"}))
    if len(_free_cache) > 20000:
        _free_cache.clear()
    _free_cache[key] = (val, time.monotonic())
    return val


# ══════════════════════════════════════════════
#  warnings
# ══════════════════════════════════════════════
async def _bump(chat_id: int, user_id: int, kind: str) -> int:
    key, now = f"{chat_id}:{user_id}:{kind}", time.time()
    doc = await db.scan_warns.find_one({"_id": key})
    count = (doc or {}).get("count", 0)
    if doc and now - doc.get("ts", 0) > WARN_RESET_SECS:
        count = 0
    count += 1
    await db.scan_warns.update_one(
        {"_id": key},
        {"$set": {"count": count, "ts": now, "chat_id": chat_id, "user_id": user_id, "kind": kind}},
        upsert=True,
    )
    if count == 1:
        await db.scan_warns.delete_many({"ts": {"$lt": now - 7 * 86400}})
    return count


async def _reset(chat_id: int, user_id: int, kind: str = None):
    for k in ([kind] if kind else ["bio", "abuse"]):
        await db.scan_warns.delete_one({"_id": f"{chat_id}:{user_id}:{k}"})


async def _delete_later(client: Client, chat_id: int, msg_id: int, secs: int):
    await asyncio.sleep(secs)
    try:
        await client.delete_messages(chat_id, msg_id)
    except Exception:
        pass


def _mask(word: str) -> str:
    if not MASK_ABUSE_WORD or len(word) < 4:
        return word
    return word[0] + "*" * (len(word) - 2) + word[-1]


def _alert_text(kind: str, who: str, count: int, detail: str, action: str = "") -> str:
    """The warning card:  heading / User / Warn / Reason (or the bio request)."""
    lines = ["<b>🚨 Abuse Alert</b>" if kind == "abuse" else "<b>🔗 Bio Link Detected</b>",
             f"<b>User :</b> {who}",
             f"<b>Warn :</b> {count}/{WARN_LIMIT}"]
    if kind == "abuse":
        lines.append(f"<b>Reason :</b> <code>{html.escape(_mask(detail))}</code>")
    else:
        lines.append("<b>Pls remove your bio link</b>")
    if action:
        lines.append(action)
    return "\n".join(lines)


def _alert_rows() -> list:
    return [[
        b("📨 Support", url=cfg.SUPPORT_LINK, style="primary", icon="support"),
        b("📢 Updates", url=cfg.UPDATE_LINK, style="primary", icon="updates"),
    ]]


async def _notice(client: Client, message: Message, text: str):
    """Warning card as a RICH MESSAGE (buttons inside, like the other menus);
    classic message with an inline keyboard if rich is off / rejected."""
    chat_id = message.chat.id
    rows = _alert_rows()
    extra = {"message_thread_id": message.message_thread_id} if getattr(message, "message_thread_id", None) else {}
    sent = None
    if R.rich_enabled():
        try:
            rm = R.InputRichMessage(html=R.build_html(text, rows))
            try:
                sent = await client.send_rich_message(chat_id, rich_message=rm, **extra)
            except TypeError:
                sent = await client.send_rich_message(chat_id, rich_message=rm)
        except Exception as e:
            logger.warning(f"[Security] rich warning failed, using classic: {e!r}")
    if sent is None:
        try:
            sent = await client.send_message(chat_id, text, reply_markup=to_inline(rows), **extra)
        except Exception as e:
            logger.warning(f"[Security] notice failed: {e!r}")
            return
    _spawn(_delete_later(client, chat_id, sent.id, NOTICE_TTL))


async def _punish(client: Client, message: Message, user, kind: str, detail: str) -> bool:
    """Delete + warn (+ mute on the last warning). False = nothing could be done."""
    chat_id = message.chat.id
    async with _lock((chat_id, user.id, kind)):
        try:
            await message.delete()
        except Exception as e:
            logger.warning(f"[Security] cannot delete in {chat_id} (bot needs 'Delete messages'): {e!r}")
            return False
        count = await _bump(chat_id, user.id, kind)
        action = ""
        if count >= WARN_LIMIT:
            await _reset(chat_id, user.id, kind)
            try:
                until = await tban_until(MUTE_TIME)
                await do_mute(client, chat_id, user.id, until)
                action = f"<b>🔇 Action :</b> Muted for {MUTE_TIME.replace('m', ' minutes')}"
            except Exception as e:
                logger.warning(f"[Security] mute failed in {chat_id}: {e!r}")
                action = "<b>⚠️ Action :</b> mute failed — bot ko Restrict members right do"
        text = _alert_text(kind, mention(user), count, detail, action)
    await _notice(client, message, text)
    return True


# ══════════════════════════════════════════════
#  the scanner
# ══════════════════════════════════════════════
async def _scan(client: Client, message: Message) -> bool:
    user = message.from_user
    if not user or user.is_bot:
        return False
    chat_id = message.chat.id
    st = await get_chat_settings(chat_id)
    abuse_on, bio_on = st.get("abusescan", False), st.get("bioscan", False)
    if not (abuse_on or bio_on):
        return False
    if await is_chat_admin(client, chat_id, user.id) or await is_approved(chat_id, user.id):
        return False

    if abuse_on:
        word = find_abuse(message.text or message.caption or "")
        if word:
            return await _punish(client, message, user, "abuse", word)
    if bio_on and not await _is_biofree(chat_id, user.id):
        if await _bio_has_link(client, user.id):
            return await _punish(client, message, user, "bio", "bio link")
    return False


@Client.on_message(~filters.private & ~filters.service, group=-1)
async def security_gate(client: Client, message: Message):
    if await _scan(client, message):
        message.stop_propagation()                           # skip filters / chatbot / flood


@Client.on_edited_message(~filters.private & ~filters.service, group=-1)
async def security_gate_edited(client: Client, message: Message):
    if await _scan(client, message):
        message.stop_propagation()


# ══════════════════════════════════════════════
#  commands
# ══════════════════════════════════════════════
async def _bot_rights(client: Client, chat_id: int):
    """(can delete messages, can restrict members)"""
    try:
        me = client.me or await client.get_me()
        m = await client.get_chat_member(chat_id, me.id)
        priv = getattr(m, "privileges", None)
        if not is_admin_status(m.status) or not priv:
            return False, False
        return bool(getattr(priv, "can_delete_messages", False)), bool(getattr(priv, "can_restrict_members", False))
    except Exception:
        return False, False


async def _toggle(client: Client, message: Message, key: str, title: str, what: str):
    chat_id = message.chat.id
    cmd = message.command[0].lower()
    args = message.text.split(None, 1)
    current = (await get_chat_settings(chat_id)).get(key, False)
    if len(args) < 2:
        return await message.reply(
            f"{title}: <b>{'ON ✅' if current else 'OFF ❌'}</b>\n"
            f"Use <code>/{cmd} on</code> or <code>/{cmd} off</code>"
        )
    val = args[1].strip().lower()
    if val in ("on", "yes", "enable"):
        can_delete, can_restrict = await _bot_rights(client, chat_id)
        if not can_delete:
            return await message.reply(
                f"❌ {title} chalu nahi ho sakta: bot ko is group me <b>admin</b> banao aur "
                f"<b>Delete messages</b> ka right do, phir dobara <code>/{cmd} on</code> likho."
            )
        await set_chat_setting(chat_id, key, True)
        text = (f"✅ {title} <b>ON</b>.\n{what}\n"
                f"Message delete + warning, <b>{WARN_LIMIT} warnings</b> ke baad <b>{MUTE_TIME.replace('m', ' minute')}</b> mute. "
                "Admins aur approved users par asar nahi.")
        if not can_restrict:
            text += "\n\n⚠️ Mute ke liye bot ko <b>Restrict members</b> ka right bhi do."
        return await message.reply(text)
    if val in ("off", "no", "disable"):
        await set_chat_setting(chat_id, key, False)
        await db.scan_warns.delete_many({"chat_id": chat_id, "kind": "bio" if key == "bioscan" else "abuse"})
        return await message.reply(f"✅ {title} <b>OFF</b>.")
    await message.reply(f"Usage: <code>/{cmd} on</code> | <code>/{cmd} off</code>")


@Client.on_message(filters.command("bioscan") & ~filters.private & can_change_info_filter)
async def cmd_bioscan(client: Client, message: Message):
    await _toggle(client, message, "bioscan", "🔗 Bio Scan", "Jis user ke bio me link ya @username hoga, uska message delete hoga.")


@Client.on_message(filters.command(["abusescan", "abusesacn"]) & ~filters.private & can_change_info_filter)
async def cmd_abusescan(client: Client, message: Message):
    await _toggle(client, message, "abusescan", "🤬 Abuse Scan", "Gaali / abusive word wala message delete hoga.")


@Client.on_message(filters.command("biofree") & ~filters.private & can_change_info_filter)
async def cmd_biofree(client: Client, message: Message):
    user, _reason = await get_target_user(client, message)
    if not user:
        return await message.reply("Usage: <code>/biofree @username</code> ya <code>/biofree user_id</code> (ya kisi ke message par reply)")
    chat_id = message.chat.id
    await db.bio_free.update_one(
        {"_id": f"{chat_id}:{user.id}"},
        {"$set": {"chat_id": chat_id, "user_id": user.id, "ts": time.time()}},
        upsert=True,
    )
    _free_cache[(chat_id, user.id)] = (True, time.monotonic())
    await _reset(chat_id, user.id, "bio")
    await message.reply(f"✅ {mention(user)} ab <b>bio scan se free</b> hai.")


@Client.on_message(filters.command("biounfree") & ~filters.private & can_change_info_filter)
async def cmd_biounfree(client: Client, message: Message):
    user, _reason = await get_target_user(client, message)
    if not user:
        return await message.reply("Usage: <code>/biounfree @username</code> ya <code>/biounfree user_id</code>")
    chat_id = message.chat.id
    await db.bio_free.delete_one({"_id": f"{chat_id}:{user.id}"})
    _free_cache[(chat_id, user.id)] = (False, time.monotonic())
    await message.reply(f"✅ {mention(user)} par bio scan dobara chalu.")


# ══════════════════════════════════════════════
#  help menu pages: Captcha + Security
# ══════════════════════════════════════════════
HELP_TEXTS = {
    "captcha": """🔐 <b>Captcha</b>

Naye members ko verify karwao, bots ko roko!

<b>Commands:</b>
- <code>/vcaptcha on</code> | <code>/vcaptcha off</code> — Captcha chalu / band
- <code>/vcaptcha</code> — Abhi ka status
- <code>/verify</code> — (reply / @user / id) kisi ko haath se verify karo

<b>Kaise kaam karta hai:</b>
• Naya member mute nahi hota
• Uska pehla message delete hota hai aur captcha aata hai (15 sec me auto-delete)
• ✅ Yes dabane tak uske saare messages delete hote hain
• Admins, approved users aur purane members par asar nahi

<b>Zaroori:</b> bot ko admin banao + <b>Delete messages</b> right do.""",

    "security": """🛡 <b>Security</b>

<b>🔗 Bio Scan</b> — bio me link / @username wale users:
- <code>/bioscan on</code> | <code>/bioscan off</code>
- <code>/biofree</code> &lt;@username / user id&gt; — is user par bio scan nahi chalega
- <code>/biounfree</code> &lt;@username / user id&gt; — dobara scan chalu

<b>🤬 Abuse Scan</b> — gali / abusive words:
- <code>/abusescan on</code> | <code>/abusescan off</code>

<b>Action:</b>
• Message delete + warning (1/3, 2/3)
• <b>3 warnings</b> ke baad <b>30 minute mute</b>
• Admins, approved users aur bot owners par asar nahi

<b>Zaroori:</b> bot ko <b>Delete messages</b> aur <b>Restrict members</b> rights do.""",
}


@Client.on_callback_query(filters.regex(r"^help_(captcha|security)$"), group=-1)
async def cb_help_security(client: Client, query: CallbackQuery):
    module = query.data.split("_", 1)[1]
    photo = cfg.START_IMG if enum_name(query.message.chat.type) == "private" else None
    await edit_menu(query, HELP_TEXTS[module], back_close_rows("help_menu"), photo=photo)
    query.stop_propagation()                                 # start.py's generic help handler must not run
