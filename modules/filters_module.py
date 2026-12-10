# ╔══════════════════════════════════════════╗
# ║   Miss Cherry - Filters Module           ║
# ╚══════════════════════════════════════════╝
#
#   /filter <trigger> <reply text>        text filter
#   /filter "good morning" <reply text>   multi-word trigger (use quotes)
#   reply to a sticker / photo / video / gif / voice / audio / file / text
#       with  /filter <trigger>           media filter (caption is kept;
#                                         text after the trigger replaces it)
#   /filters   list     /stop <trigger>   remove     /stopall   remove all
#
#   • triggers match WHOLE words/phrases only ("hi" no longer fires on "this")
#   • matches in message text AND media captions, longest trigger first
#   • reply text can use {first} {mention} {username} {chatname} {id}
#   • only the Telegram file_id is stored — nothing is downloaded to disk
#   • max MAX_FILTERS per chat

import html
import re
from functools import lru_cache

from pyrogram import Client, filters, enums
from pyrogram.types import Message

from core.filters import can_change_info_filter
from core.translator import _
from core.database import add_filter, remove_filter, get_filters, clear_filters
from core.logger import logger
from utils.helpers import mention

MAX_FILTERS = 100
MEDIA_TYPES = ("photo", "video", "animation", "sticker", "document", "audio", "voice", "video_note")
ICONS = {"text": "", "photo": "🖼", "video": "🎬", "animation": "🎞", "sticker": "🎭",
         "document": "📄", "audio": "🎵", "voice": "🎤", "video_note": "⭕"}

_ARGS = re.compile(r'^\S+\s+(?:"([^"]+)"|(\S+))(?:\s+(.*))?$', re.S)


def _parse(text: str):
    """'/cmd "multi word" rest' or '/cmd word rest' -> (trigger, rest) or None."""
    m = _ARGS.match((text or "").strip())
    if not m:
        return None
    trigger = " ".join((m.group(1) or m.group(2) or "").lower().split())
    if not trigger or len(trigger) > 64:
        return None
    return trigger, (m.group(3) or "").strip()


def _extract_media(msg: Message):
    for t in MEDIA_TYPES:
        media = getattr(msg, t, None)
        if media is not None:
            cap = msg.caption.html if getattr(msg, "caption", None) else ""
            return t, media.file_id, cap
    return None


@lru_cache(maxsize=512)
def _rx(trigger: str):
    return re.compile(r"(?<!\w)" + re.escape(trigger) + r"(?!\w)", re.I)


def _fill(text: str, message: Message) -> str:
    u = message.from_user
    first = html.escape(u.first_name or "") if u else ""
    return (
        text.replace("{first}", first)
            .replace("{mention}", mention(u) if u else "")
            .replace("{username}", f"@{u.username}" if u and u.username else first)
            .replace("{chatname}", html.escape(message.chat.title or ""))
            .replace("{id}", str(u.id) if u else "")
    )


# ══════════════════════════════════════════════
#  Admin commands
# ══════════════════════════════════════════════
@Client.on_message(filters.command(["filter", "addfilter"]) & ~filters.private & can_change_info_filter)
async def cmd_add_filter(client: Client, message: Message):
    usage = ('Usage: <code>/filter &lt;trigger&gt; &lt;reply&gt;</code>\n'
             'Multi-word: <code>/filter "good morning" Hello!</code>\n'
             'Media: reply to a sticker / photo / video / gif / voice / file with '
             '<code>/filter &lt;trigger&gt;</code>')
    parsed = _parse(message.text)
    if not parsed:
        return await message.reply(usage)
    trigger, rest = parsed

    ftype, file_id, reply = "text", None, rest
    rep = message.reply_to_message
    if rep:
        media = _extract_media(rep)
        if media:
            ftype, file_id, cap = media
            reply = rest or cap                 # text after the trigger replaces the caption
        elif rep.text:
            reply = rest or rep.text.html
        else:
            return await message.reply("❌ Ye message type filter ke liye supported nahi hai.")
    if ftype == "text" and not reply:
        return await message.reply(usage)

    items = await get_filters(message.chat.id)
    if len(items) >= MAX_FILTERS and trigger not in {i["trigger"] for i in items}:
        return await message.reply(f"❌ Limit puri: ek chat me max {MAX_FILTERS} filters. Pehle kuch <code>/stop</code> karo.")

    await add_filter(message.chat.id, trigger, reply, ftype, file_id)
    await message.reply(await _(message.chat.id, "filters.added", trigger=html.escape(trigger)))


@Client.on_message(filters.command("filters") & ~filters.private)
async def cmd_list_filters(client: Client, message: Message):
    items = await get_filters(message.chat.id)
    if not items:
        return await message.reply(await _(message.chat.id, "filters.list_empty"))
    lines = "\n".join(
        f"• <code>{html.escape(i['trigger'])}</code> {ICONS.get(i.get('type', 'text'), '')}".rstrip()
        for i in items
    )
    await message.reply(await _(message.chat.id, "filters.list_title", list=lines))


@Client.on_message(filters.command("stop") & ~filters.private & can_change_info_filter)
async def cmd_stop_filter(client: Client, message: Message):
    parsed = _parse(message.text)
    if not parsed:
        return await message.reply('Usage: <code>/stop &lt;trigger&gt;</code>  (multi-word: <code>/stop "good morning"</code>)')
    trigger = parsed[0]
    await remove_filter(message.chat.id, trigger)
    await message.reply(await _(message.chat.id, "filters.removed", trigger=html.escape(trigger)))


@Client.on_message(filters.command("stopall") & ~filters.private & can_change_info_filter)
async def cmd_stopall_filters(client: Client, message: Message):
    await clear_filters(message.chat.id)
    await message.reply(await _(message.chat.id, "filters.cleared"))


# ══════════════════════════════════════════════
#  Trigger check
# ══════════════════════════════════════════════
async def _send_filter(message: Message, item: dict):
    ftype = item.get("type", "text") or "text"
    text = _fill(item.get("reply") or "", message)
    try:
        if ftype == "text":
            try:
                await message.reply(text)
            except Exception:                       # broken HTML in the saved text
                await message.reply(text, parse_mode=enums.ParseMode.DISABLED)
        elif ftype in ("sticker", "video_note"):
            await getattr(message, f"reply_{ftype}")(item["file_id"])
        else:
            await getattr(message, f"reply_{ftype}")(item["file_id"], caption=text or None)
    except Exception as e:
        # e.g. file_id no longer valid (bot token changed) — stay quiet in the chat
        logger.warning(f"filter '{item.get('trigger')}' ({ftype}) could not be sent: {e!r}")


@Client.on_message(~filters.private & (filters.text | filters.caption) & ~filters.service & ~filters.regex(r"^/"), group=12)
async def check_filters(client: Client, message: Message):
    if message.from_user and message.from_user.is_bot:
        return
    text = message.text or message.caption
    if not text:
        return
    items = await get_filters(message.chat.id)
    if not items:
        return
    for item in sorted(items, key=lambda i: -len(i["trigger"])):      # longest trigger first
        if _rx(item["trigger"]).search(text):
            await _send_filter(message, item)
            break
