# ╔══════════════════════════════════════════╗
# ║  Miss Cherry - Sticker reply + Premium   ║
# ║  emoji (strrply.py)                      ║
# ╚══════════════════════════════════════════╝
#
# 1) STICKER REPLY
#    Someone replies to a bot message with a sticker (or sends a sticker
#    to the bot in private) -> the bot answers with a random sticker from
#    your sticker pack(s).
#
# 2) PREMIUM EMOJI
#    Every normal emoji in the bot's text messages (🍒 ✅ ❌ ...) is turned
#    into the matching premium/custom emoji from your emoji pack(s).
#    Telegram only allows this in private / group / supergroup chats and
#    only if the BOT OWNER has Telegram Premium (or the bot owns Fragment
#    usernames).  In channels the plain emoji is shown (automatic fallback).
#
# HOW TO USE
#    Paste your pack links below.  Leave a list empty to switch that feature
#    off.  Nothing else to configure.
#
#    Owner command:  /strreload   -> re-reads the packs and shows counts.
#
# NOTE: this file must stay inside  modules/  (main.py loads plugins from
# that folder only).

import asyncio
import random
import re
import time

from pyrogram import Client, filters, raw
from pyrogram.errors import BadRequest

from core.filters import owner_filter
from core.logger import logger

# ══════════════════════════════════════════════
#  ✏️  EDIT THIS PART
# ══════════════════════════════════════════════

# Sticker packs the bot replies with.  Link or just the short name.
STICKER_PACKS = [
    "https://t.me/addstickers/CherryCherruuChheruu9",
    "https://t.me/addstickers/CherryCherruuChheruu4",
    "https://t.me/addstickers/CherryCherruuChheruu98",
    "https://t.me/addstickers/CherryCherruuChheruu29",
    "https://t.me/addstickers/CherryCherruuChheruu93",
    "https://t.me/addstickers/CherryCherruuChheruu6",
    "https://t.me/addstickers/CherryCherruuChheruu7",
    "https://t.me/addstickers/Ijjar_by_CalsiBot",
    "https://t.me/addstickers/CherryCherruu34",
    "https://t.me/addstickers/CherryCherruu21",
]

# Premium (custom) emoji packs.  Link or just the short name.
EMOJI_PACKS = [
    "https://t.me/addemoji/CenterOfEmoji9669553",
    "https://t.me/addemoji/Pinkyud_by_TgEmojis_bot",
    "https://t.me/addemoji/RandomsLink_by_fStikBot",
    "https://t.me/addemoji/WhiteRandom",
    "https://t.me/addemoji/NewsEmoji",
    "https://t.me/addemoji/AnimatedAsianEmoji",
    "https://t.me/addemoji/LoveDayEmoji",
    "https://t.me/addemoji/Statausproxtara_by_fStikBot",
    "https://t.me/addemoji/StatusPack",
    "https://t.me/addemoji/ProtectStatus",
    "https://t.me/addemoji/tgmacicons",
]

# Optional: force a specific premium emoji for a normal emoji.
# Get the id by sending the premium emoji to @RawDataBot.
EMOJI_OVERRIDE = {
    # "✅": 5368324170671202286,
}

REPLY_IN_PRIVATE = True     # also answer stickers sent to the bot in private
MATCH_EMOJI = True          # prefer a sticker with the same emoji as the one received
USER_COOLDOWN = 15          # seconds, per user, so nobody can spam the bot
PACK_REFRESH = 6 * 3600     # re-read packs every 6 hours (file references expire)
MAX_CONVERTED = 50          # Telegram allows ~100 entities per message

# ══════════════════════════════════════════════
#  Pack loading
# ══════════════════════════════════════════════

_PACK_RE = re.compile(r"(?:t\.me|telegram\.me)/(?:addstickers|addemoji)/([A-Za-z0-9_]+)")
_FE0F = "\ufe0f"

_stickers: list = []          # [(file_id, emoji), ...]
_emoji_map: dict = {}         # "✅" (no FE0F) -> custom_emoji_id
_emoji_re = None              # compiled regex of all mapped emoji
_loaded_at = 0.0
_failed_at = 0.0
_lock = None


def _short_name(link: str):
    link = (link or "").strip()
    m = _PACK_RE.search(link)
    if m:
        return m.group(1)
    return link if re.fullmatch(r"[A-Za-z0-9_]+", link) else None


def _doc_alt(doc):
    for a in doc.attributes:
        alt = getattr(a, "alt", None)
        if alt is not None and a.__class__.__name__ in (
            "DocumentAttributeCustomEmoji", "DocumentAttributeSticker"
        ):
            return alt
    return ""


def _doc_file_id(doc) -> str:
    """Same file_id Pyrogram itself builds for a sticker."""
    from pyrogram.file_id import FileId, FileType
    return FileId(
        file_type=FileType.STICKER,
        dc_id=doc.dc_id,
        media_id=doc.id,
        access_hash=doc.access_hash,
        file_reference=doc.file_reference,
    ).encode()


async def _fetch_pack(client, link):
    name = _short_name(link)
    if not name:
        logger.warning(f"strrply: bad pack link {link!r}")
        return []
    res = await client.invoke(
        raw.functions.messages.GetStickerSet(
            stickerset=raw.types.InputStickerSetShortName(short_name=name),
            hash=0,
        )
    )
    return list(res.documents)


def _build_regex(keys):
    if not keys:
        return None
    parts = []
    for k in sorted(keys, key=len, reverse=True):          # longest first
        parts.append("".join(re.escape(ch) + "\ufe0f?" for ch in k))
    return re.compile("|".join(parts))


async def _load(client, force: bool = False):
    """Load / refresh packs (lazy: first use, then every PACK_REFRESH)."""
    global _stickers, _emoji_map, _emoji_re, _loaded_at, _failed_at, _lock
    if _lock is None:
        _lock = asyncio.Lock()
    now = time.time()
    if not force:
        if _loaded_at and now - _loaded_at < PACK_REFRESH:
            return
        if _failed_at and now - _failed_at < 600:           # don't hammer on errors
            return
    async with _lock:
        if not force and _loaded_at and time.time() - _loaded_at < PACK_REFRESH:
            return
        try:
            stickers = []
            for link in STICKER_PACKS:
                try:                                         # one bad pack must not
                    docs = await _fetch_pack(client, link)   # break all the others
                except Exception as e:
                    logger.warning(f"strrply: sticker pack {link} skipped: {e}")
                    continue
                for doc in docs:
                    stickers.append((_doc_file_id(doc), _doc_alt(doc)))

            emap = {}
            for link in EMOJI_PACKS:
                try:
                    docs = await _fetch_pack(client, link)
                except Exception as e:
                    logger.warning(f"strrply: emoji pack {link} skipped: {e}")
                    continue
                for doc in docs:
                    alt = _doc_alt(doc).replace(_FE0F, "")
                    if alt and alt not in emap:              # first one wins
                        emap[alt] = doc.id
            for k, v in EMOJI_OVERRIDE.items():
                emap[k.replace(_FE0F, "")] = int(v)

            _stickers, _emoji_map = stickers, emap
            _emoji_re = _build_regex(emap.keys())
            _loaded_at, _failed_at = time.time(), 0.0
            logger.info(f"strrply: {len(stickers)} stickers, {len(emap)} premium emoji loaded")
        except Exception as e:
            _failed_at = time.time()
            logger.warning(f"strrply: pack load failed: {e}")


# ══════════════════════════════════════════════
#  Premium emoji conversion (HTML text)
# ══════════════════════════════════════════════

_TAG = re.compile(r"(<[^>]*>)")
_NO_EMOJI_TAGS = ("code", "pre", "emoji")     # custom emoji can't live inside these


def convert_html(text: str, limit: int = MAX_CONVERTED) -> str:
    """Replace plain emoji with <emoji id=..> in an HTML string."""
    if not _emoji_re or not text:
        return text

    done = 0
    skip = 0

    def repl(m):
        nonlocal done
        if done >= limit:
            return m.group(0)
        eid = _emoji_map.get(m.group(0).replace(_FE0F, ""))
        if not eid:
            return m.group(0)
        done += 1
        return f'<emoji id="{eid}">{m.group(0)}</emoji>'

    out = []
    for part in _TAG.split(text):
        if part.startswith("<") and part.endswith(">"):
            name = part.strip("<>/ ").split(None, 1)[0].lower() if part.strip("<>/ ") else ""
            if name in _NO_EMOJI_TAGS:
                skip += -1 if part.startswith("</") else 1
                skip = max(skip, 0)
            out.append(part)
        elif skip:
            out.append(part)
        else:
            out.append(_emoji_re.sub(repl, part))
    return "".join(out)


def _is_html(client, parse_mode) -> bool:
    if parse_mode is None or parse_mode is object:
        parse_mode = getattr(client, "parse_mode", None)
    return getattr(parse_mode, "name", str(parse_mode)).upper() == "HTML"


# ══════════════════════════════════════════════
#  Hook the bot's outgoing text messages
# ══════════════════════════════════════════════

def install_patches(client_cls):
    """Wrap send_message / edit_message_text so emoji become premium emoji."""
    if getattr(client_cls, "_strrply_patched", False):
        return

    orig_send = client_cls.send_message
    orig_edit = client_cls.edit_message_text

    def _prepare(client, text, args, kwargs):
        """Return converted text, or None when we must not touch the message."""
        if not EMOJI_PACKS or not isinstance(text, str):
            return None
        if kwargs.get("entities") or (len(args) > 1 and args[1]):
            return None
        mode = kwargs["parse_mode"] if "parse_mode" in kwargs else (args[0] if args else None)
        if not _is_html(client, mode):
            return None
        new = convert_html(text)
        return None if new == text else new

    async def send_message(self, chat_id, text, *args, **kwargs):
        if EMOJI_PACKS:
            await _load(self)
        new = _prepare(self, text, args, kwargs)
        if new is not None:
            try:
                return await orig_send(self, chat_id, new, *args, **kwargs)
            except BadRequest as e:                       # e.g. channel: plain emoji
                logger.debug(f"strrply: premium send failed, plain retry: {e}")
        return await orig_send(self, chat_id, text, *args, **kwargs)

    async def edit_message_text(self, chat_id, message_id, text, *args, **kwargs):
        if EMOJI_PACKS:
            await _load(self)
        new = _prepare(self, text, args, kwargs)
        if new is not None:
            try:
                return await orig_edit(self, chat_id, message_id, new, *args, **kwargs)
            except BadRequest as e:
                if "MESSAGE_NOT_MODIFIED" in str(e):
                    raise
                logger.debug(f"strrply: premium edit failed, plain retry: {e}")
        return await orig_edit(self, chat_id, message_id, text, *args, **kwargs)

    client_cls.send_message = send_message
    client_cls.edit_message_text = edit_message_text
    client_cls._strrply_patched = True


install_patches(Client)


# ══════════════════════════════════════════════
#  Sticker reply
# ══════════════════════════════════════════════

_cooldown: dict = {}


def _on_cooldown(key) -> bool:
    now = time.time()
    if len(_cooldown) > 5000:
        for k in [k for k, t in _cooldown.items() if now - t > USER_COOLDOWN]:
            _cooldown.pop(k, None)
    if now - _cooldown.get(key, 0) < USER_COOLDOWN:
        return True
    _cooldown[key] = now
    return False


def _pick(emoji: str):
    if not _stickers:
        return None
    if MATCH_EMOJI and emoji:
        same = [fid for fid, e in _stickers if e == emoji]
        if same:
            return random.choice(same)
    return random.choice(_stickers)[0]


@Client.on_message(filters.sticker & ~filters.service, group=14)
async def sticker_reply(client: Client, message):
    if not STICKER_PACKS or not message.from_user or message.from_user.is_bot:
        return

    is_private = message.chat.type.name in ("PRIVATE", "BOT")
    if is_private:
        if not REPLY_IN_PRIVATE:
            return
    else:
        # group: only when the sticker is a reply to one of the bot's messages
        target = message.reply_to_message
        if not target or not target.from_user:
            return
        me = getattr(client, "me", None) or await client.get_me()
        if target.from_user.id != me.id:
            return

    if _on_cooldown((message.chat.id, message.from_user.id)):
        return

    await _load(client)
    file_id = _pick(getattr(message.sticker, "emoji", None))
    if not file_id:
        return
    try:
        await message.reply_sticker(file_id)
    except Exception as e:
        # file reference may have expired -> reload once and retry
        logger.debug(f"strrply: sticker send failed ({e}), reloading packs")
        await _load(client, force=True)
        file_id = _pick(getattr(message.sticker, "emoji", None))
        if file_id:
            try:
                await message.reply_sticker(file_id)
            except Exception as e2:
                logger.warning(f"strrply: sticker reply failed: {e2}")


# ══════════════════════════════════════════════
#  Owner: /strreload
# ══════════════════════════════════════════════

@Client.on_message(filters.command("strreload") & owner_filter)
async def strreload(client: Client, message):
    await _load(client, force=True)
    status = "✅" if _loaded_at and not _failed_at else "❌ load failed (see logs)"
    await message.reply(
        f"{status}\n"
        f"• Sticker packs: <b>{len(STICKER_PACKS)}</b> → <b>{len(_stickers)}</b> stickers\n"
        f"• Emoji packs: <b>{len(EMOJI_PACKS)}</b> → <b>{len(_emoji_map)}</b> premium emoji"
    )
