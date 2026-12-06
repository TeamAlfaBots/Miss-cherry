# ╔══════════════════════════════════════════╗
# ║      Miss Cherry - Captcha Module        ║
# ╚══════════════════════════════════════════╝
#
# How it works (when /vcaptcha is ON in a group)
#   1. A new member joins → NOT muted. The bot just remembers "this user has
#      not verified yet" (stored in MongoDB, survives restarts).
#   2. The moment that user sends ANYTHING (text, sticker, photo, ...) the bot
#      deletes it and shows the captcha:
#          [video]   Captcha Verification / You are a human?   [✅ Yes] [❌ No]
#      The captcha message deletes itself after 15 seconds.
#   3. Until the user presses ✅ Yes, every message he sends is deleted
#      (a new captcha appears if the old one has expired).
#   4. ✅ Yes → verified, can chat normally.  ❌ No → captcha closed, still
#      unverified (next message brings a new captcha).
#
# The captcha is a RICH MESSAGE (video + text + buttons inside one bubble, same
# look as the other menus). Order: rich with video → rich without video (if
# Telegram rejects the video link) → classic video + inline keyboard → text.
#
# Only users who JOINED after /vcaptcha was switched on are checked — old
# members are never touched. Admins, approved users, bot owners and sudo
# users are always exempt.
#
# Commands (group admins):
#   /vcaptcha on|off     switch on/off (default off). Bot needs "Delete messages".
#   /vcaptcha            show status
#   /verify             (reply / @user / id) verify someone by hand

import asyncio
import html
import io
import time

import aiohttp
from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, ChatMemberUpdated, Message

from core.compat import is_admin_status, is_chat_admin, member_status
from core.database import db, get_chat_settings, set_chat_setting, is_approved
from core.filters import admin_filter
from core.logger import logger
from core.translator import _
from utils import rich as R
from utils.helpers import get_target_user, mention
from utils.rich import b, to_inline

# ── settings ───────────────────────────────────────────────────
# Direct link to the captcha video (.mp4). Empty = captcha is sent as text only.
CAPTCHA_VID_URL = "https://files.catbox.moe/2hyp4s.mp4"
AUTO_DELETE_SECS = 15          # captcha message deletes itself after this
PENDING_DAYS = 30              # an unverified user is forgotten after this many days

_pend_cache: dict = {}         # (chat_id, user_id) -> (bool, monotonic time)
_active: dict = {}             # (chat_id, user_id) -> (captcha msg id, expires at)
_tasks: set = set()
_video_cache: dict = {}


def _pid(chat_id: int, user_id: int) -> str:
    return f"{chat_id}:{user_id}"


def _spawn(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


# ══════════════════════════════════════════════
#  pending (= not verified yet) storage
# ══════════════════════════════════════════════
def _cache_put(chat_id: int, user_id: int, value: bool):
    if len(_pend_cache) > 50000:
        _pend_cache.clear()
    _pend_cache[(chat_id, user_id)] = (value, time.monotonic())


async def _is_pending(chat_id: int, user_id: int) -> bool:
    hit = _pend_cache.get((chat_id, user_id))
    if hit and time.monotonic() - hit[1] < 60:
        return hit[0]
    doc = await db.captcha_pending.find_one({"_id": _pid(chat_id, user_id)})
    _cache_put(chat_id, user_id, bool(doc))
    return bool(doc)


async def _set_pending(chat_id: int, user_id: int):
    await db.captcha_pending.update_one(
        {"_id": _pid(chat_id, user_id)},
        {"$set": {"chat_id": chat_id, "user_id": user_id, "ts": time.time()}},
        upsert=True,
    )
    _cache_put(chat_id, user_id, True)


async def _clear_pending(chat_id: int, user_id: int):
    await db.captcha_pending.delete_one({"_id": _pid(chat_id, user_id)})
    _cache_put(chat_id, user_id, False)
    _active.pop((chat_id, user_id), None)


# ══════════════════════════════════════════════
#  captcha message
# ══════════════════════════════════════════════
def _captcha_text(user) -> str:
    return (
        "<b>🔐 𝘾𝙖𝙥𝙩𝙘𝙝𝙖 𝙑𝙚𝙧𝙞𝙛𝙞𝙘𝙖𝙩𝙞𝙤𝙣</b>\n\n"
        f"{mention(user)}\n"
        "<b>𝘠𝘰𝘶 𝘢𝘳𝘦 𝘢 𝘩𝘶𝘮𝘢𝘯 ?</b>"
    )


def _captcha_rows(chat_id: int, user_id: int) -> list:
    return [[
        b("✅ 𝐘𝖾𝗌", cb=f"cap_yes_{chat_id}_{user_id}", style="success", icon="captcha_yes"),
        b("❌ 𝐍𝗈", cb=f"cap_no_{chat_id}_{user_id}", style="danger", icon="captcha_no"),
    ]]


def _captcha_markup(chat_id: int, user_id: int):
    """Classic inline keyboard (fallback only)."""
    return to_inline(_captcha_rows(chat_id, user_id))


async def _fetch_video(url: str):
    """Download the video ourselves when Telegram can't fetch the URL."""
    data = _video_cache.get(url)
    if data is None:
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=30)) as r:
                    if r.status != 200:
                        return None
                    data = await r.read()
        except Exception as e:
            logger.warning(f"[Captcha] video download failed: {e!r}")
            return None
        if not data or len(data) > 20 * 1024 * 1024:
            return None
        _video_cache[url] = data
    bio = io.BytesIO(data)
    bio.name = "captcha.mp4"
    return bio


async def _send_captcha(client: Client, message: Message, user):
    """Rich Message first (video + text + buttons inside ONE message, same look as
    the other menus). If rich messages are off / rejected → classic video message
    → plain text."""
    chat_id = message.chat.id
    text = _captcha_text(user)
    rows = _captcha_rows(chat_id, user.id)
    url = (CAPTCHA_VID_URL or "").strip()
    extra = {}
    if getattr(message, "message_thread_id", None):          # forum topics
        extra["message_thread_id"] = message.message_thread_id

    # 1) Rich Message: first with the video, and if Telegram rejects the video link,
    #    still as a rich message (text + buttons inside) just without the video.
    if R.rich_enabled():
        for with_video in ((True, False) if R.is_url(url) else (False,)):
            try:
                video = f'<video src="{html.escape(url, quote=True)}"></video>' if with_video else ""
                rm = R.InputRichMessage(html=video + R.text_to_rich(text) + R.rows_to_rich(rows))
                try:
                    sent = await client.send_rich_message(chat_id, rich_message=rm, **extra)
                except TypeError:
                    sent = await client.send_rich_message(chat_id, rich_message=rm)
                logger.info(f"[Captcha] sent as rich message ({'with' if with_video else 'without'} video)")
                return sent
            except Exception as e:
                logger.warning(f"[Captcha] rich captcha (video={with_video}) failed: {e!r}")

    # 2) classic: video (URL, then downloaded) with inline keyboard
    markup = _captcha_markup(chat_id, user.id)
    if url:
        try:
            return await client.send_video(chat_id, url, caption=text, reply_markup=markup, **extra)
        except Exception as e:
            logger.warning(f"[Captcha] send_video(url) failed: {e!r}")
        data = await _fetch_video(url)
        if data:
            try:
                return await client.send_video(chat_id, data, caption=text, reply_markup=markup, **extra)
            except Exception as e:
                logger.warning(f"[Captcha] send_video(file) failed: {e!r}")

    # 3) text only
    return await client.send_message(chat_id, text, reply_markup=markup, **extra)


async def _expire(client: Client, chat_id: int, user_id: int, msg_id: int):
    await asyncio.sleep(AUTO_DELETE_SECS)
    cur = _active.get((chat_id, user_id))
    if cur and cur[0] == msg_id:
        _active.pop((chat_id, user_id), None)
    try:
        await client.delete_messages(chat_id, msg_id)
    except Exception:
        pass


# ══════════════════════════════════════════════
#  1. remember new members
# ══════════════════════════════════════════════
@Client.on_chat_member_updated(group=-2)
async def captcha_join(client: Client, update: ChatMemberUpdated):
    try:
        new = update.new_chat_member
        if not new or not new.user or new.user.is_bot or new.user.is_self:
            return
        if member_status(update.old_chat_member) not in ("left", "banned"):
            return
        status = member_status(new)
        if status not in ("member", "restricted"):          # admins / owners are exempt
            return
        chat_id = update.chat.id
        if not (await get_chat_settings(chat_id)).get("captcha", False):
            return
        await _set_pending(chat_id, new.user.id)
        await db.captcha_pending.delete_many({"ts": {"$lt": time.time() - PENDING_DAYS * 86400}})
    except Exception as e:
        logger.warning(f"[Captcha] join tracking failed: {e!r}")


# ══════════════════════════════════════════════
#  2. the gate: unverified users' messages are deleted
# ══════════════════════════════════════════════
@Client.on_message(~filters.private & ~filters.service, group=-4)
async def captcha_gate(client: Client, message: Message):
    user = message.from_user
    if not user or user.is_bot:
        return
    chat_id = message.chat.id
    if not (await get_chat_settings(chat_id)).get("captcha", False):
        return
    if not await _is_pending(chat_id, user.id):
        return
    if await is_chat_admin(client, chat_id, user.id) or await is_approved(chat_id, user.id):
        await _clear_pending(chat_id, user.id)              # promoted / approved meanwhile
        return

    try:
        await message.delete()
    except Exception as e:
        logger.warning(f"[Captcha] cannot delete message in {chat_id} (bot needs 'Delete messages'): {e!r}")
        return

    key = (chat_id, user.id)
    cur = _active.get(key)
    if not cur or cur[1] <= time.monotonic():               # no live captcha → show one
        try:
            sent = await _send_captcha(client, message, user)
            _active[key] = (sent.id, time.monotonic() + AUTO_DELETE_SECS)
            _spawn(_expire(client, chat_id, user.id, sent.id))
        except Exception as e:
            logger.warning(f"[Captcha] could not send captcha in {chat_id}: {e!r}")
    message.stop_propagation()                              # skip filters / chatbot / flood


# ══════════════════════════════════════════════
#  3. ✅ Yes / ❌ No
# ══════════════════════════════════════════════
@Client.on_callback_query(filters.regex(r"^cap_(yes|no)_(-?\d+)_(\d+)$"))
async def captcha_press(client: Client, query: CallbackQuery):
    try:
        _, action, chat_id, user_id = query.data.split("_")
        chat_id, user_id = int(chat_id), int(user_id)
    except Exception:
        return await query.answer()

    if query.from_user.id != user_id:
        return await query.answer("⚠️ 𝘛𝘩𝘪𝘴 𝘾𝘼𝙋𝙏𝘾𝙃𝘼 𝘝𝘦𝘳𝘪𝘤𝘢𝘵𝘪𝘰𝘯 𝘐𝘴 𝘕𝘰𝘵 𝘪𝘯𝘵𝘦𝘯𝘥𝘦𝘥 𝘧𝘰𝘳 𝘠𝘰𝘶.", show_alert=True)

    async def _close():
        _active.pop((chat_id, user_id), None)
        try:
            await query.message.delete()
        except Exception:
            pass

    if action == "yes":
        was_pending = await _is_pending(chat_id, user_id)
        await _clear_pending(chat_id, user_id)
        await _close()
        return await query.answer(
            "✅ 𝙑𝙚𝙧𝙞𝙛𝙞𝙘𝙖𝙩𝙞𝙤𝙣 𝙎𝙪𝙘𝙘𝙚𝙨𝙨𝙛𝙪𝙡.𝘠𝘰𝘶 𝘊𝘢𝘯 𝘕𝘰𝘸 𝘚𝘵𝘢𝘳𝘵 𝘊𝘩𝘢𝘵𝘵𝘪𝘯𝘨." if was_pending else "✅ 𝘠𝘰𝘶 𝘢𝘳𝘦 𝘈𝘭𝘳𝘦𝘢𝘥𝘺 𝘝𝘦𝘳𝘪𝘧𝘪𝘦𝘥 !.",
            show_alert=False,
        )
    await _close()
    await query.answer("❌ 𝙑𝙚𝙧𝙞𝙛𝙞𝙘𝙖𝙩𝙞𝙤𝙣 𝙁𝙖𝙞𝙡𝙚𝙙!  𝘚𝘦𝘯𝘥 𝘢 𝘮𝘦𝘴𝘴𝘢𝘨𝘦 𝘵𝘰 𝘳𝘦𝘤𝘦𝘪𝘷𝘦 𝘢 𝘯𝘦𝘸 𝘾𝘼𝙋𝙏𝘾𝙃𝘼 𝘢𝘯𝘥 𝘛𝘳𝘺 𝘈𝘨𝘢𝘪𝘯.", show_alert=True)


# ══════════════════════════════════════════════
#  admin commands
# ══════════════════════════════════════════════
@Client.on_message(filters.command("vcaptcha") & ~filters.private & admin_filter)
async def cmd_captcha(client: Client, message: Message):
    chat_id = message.chat.id
    args = message.text.split(None, 1)
    current = (await get_chat_settings(chat_id)).get("captcha", False)
    if len(args) < 2:
        return await message.reply(
            f"🔐 Captcha: <b>{'ON ✅' if current else 'OFF ❌'}</b>\n"
            "Use <code>/vcaptcha on</code> or <code>/vcaptcha off</code>"
        )
    val = args[1].strip().lower()
    if val in ("on", "yes", "enable"):
        try:
            me = client.me or await client.get_me()
            m = await client.get_chat_member(chat_id, me.id)
            priv = getattr(m, "privileges", None)
            ok = is_admin_status(m.status) and bool(priv and getattr(priv, "can_delete_messages", False))
        except Exception:
            ok = False
        if not ok:
            return await message.reply(
                "❌ 𝘾𝘼𝙋𝙏𝘾𝙃𝘼 𝘤𝘢𝘯𝘯𝘰𝘵 𝘣𝘦 𝘦𝘯𝘢𝘣𝘭𝘦𝘥 𝘣𝘦𝘤𝘢𝘶𝘴𝘦 𝘵𝘩𝘦 𝘣𝘰𝘵 𝘥𝘰𝘦𝘴 𝘯𝘰𝘵 𝘩𝘢𝘷𝘦 𝘵𝘩𝘦 𝘳𝘦𝘲𝘶𝘪𝘳𝘦𝘥 𝘱𝘦𝘳𝘮𝘪𝘴𝘴𝘪𝘰𝘯 𝘪𝘯 𝘵𝘩𝘪𝘴 𝘨𝘳𝘰𝘶𝘱.<b>𝘗𝘳𝘰𝘮𝘰𝘵𝘦</b> 𝘵𝘩𝘦 𝘣𝘰𝘵 𝘵𝘰 𝘢𝘥𝘮𝘪𝘯 "
                "𝘈𝘯𝘥 <b>𝘎𝘳𝘦𝘯𝘵 𝘋𝘦𝘭𝘦𝘵𝘦 𝘔𝘦𝘴𝘴𝘢𝘨𝘦𝘴</b> 𝘗𝘦𝘳𝘮𝘪𝘴𝘴𝘪𝘰𝘯 𝘵𝘩𝘦𝘯  <code>/vcaptcha on</code> 𝘵𝘩𝘦𝘯 𝘵𝘳𝘺 𝘢𝘨𝘢𝘪𝘯."
            )
        await set_chat_setting(chat_id, "captcha", True)
        return await message.reply(
            "✅ Captcha <b>ON</b>.\n𝘕𝘦𝘸 𝘔𝘦𝘮𝘣𝘦𝘳𝘴' 𝘍𝘪𝘳𝘴𝘵 𝘔𝘦𝘴𝘴𝘢𝘨𝘦 𝘸𝘪𝘭𝘭 𝘣𝘦 𝘈𝘶𝘵𝘰𝘮𝘢𝘵𝘪𝘤𝘢𝘭𝘭𝘺 𝘥𝘦𝘭𝘦𝘵𝘦𝘥, 𝘢𝘯𝘥 𝘈 𝘾𝘼𝙋𝙏𝘾𝙃𝘼 𝘝𝘦𝘳𝘪𝘧𝘪𝘤𝘢𝘵𝘪𝘰𝘯 𝘸𝘪𝘭𝘭 𝘢𝘱𝘱𝘦𝘢𝘳. 𝘌𝘹𝘪𝘴𝘵𝘪𝘯𝘨 𝘮𝘦𝘮𝘣𝘦𝘳𝘴 𝘸𝘪𝘭𝘭 𝘳𝘦𝘮𝘢𝘪𝘯 𝘤𝘰𝘮𝘱𝘭𝘦𝘵𝘦𝘭𝘺 𝘶𝘯𝘢𝘧𝘧𝘦𝘤𝘵𝘦𝘥.."
        )
    if val in ("off", "no", "disable"):
        await set_chat_setting(chat_id, "captcha", False)
        await db.captcha_pending.delete_many({"chat_id": chat_id})
        for k in [k for k in _pend_cache if k[0] == chat_id]:
            _pend_cache.pop(k, None)
        return await message.reply("✅ Captcha <b>OFF</b>.")
    await message.reply("Usage: <code>/vcaptcha on</code> | <code>/vcaptcha off</code>")


@Client.on_message(filters.command("verify") & ~filters.private & admin_filter)
async def cmd_verify(client: Client, message: Message):
    user, _reason = await get_target_user(client, message)
    if not user:
        return await message.reply(await _(message.chat.id, "general.no_user"))
    await _clear_pending(message.chat.id, user.id)
    await message.reply(f"✅ {mention(user)} <b>verified</b> kar diya gaya.")
