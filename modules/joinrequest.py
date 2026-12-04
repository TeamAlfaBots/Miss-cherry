# ╔══════════════════════════════════════════╗
# ║    Miss Cherry - Join Request Manager    ║
# ╚══════════════════════════════════════════╝
#
# Works in every group / channel where the bot is admin (with the
# "Add members / Invite users" right) and "Approve new members" is ON.
#
#   1. New join request  → the requester gets a welcome DM (photo + buttons)
#                          every owner gets a DM with  ✅ Accept / ❌ Reject
#   2. Owner (or sudo) taps a button → the request is approved / declined and
#      ALL owner messages are updated ("accepted by X").
#
# Improvements over a simple in-memory version
#   • pending requests are stored in MongoDB → buttons keep working after a restart
#   • owners are notified first, the welcome DM is sent in parallel (no delay)
#   • if the approve call fails (e.g. missing right) the buttons STAY, so you can
#     fix the permission and tap again
#   • if no owner could be DM'd, a warning goes to LOG_GROUP_ID
#   • double taps / two owners tapping together are handled safely

import asyncio
import html
import io
import time
from datetime import datetime

import aiohttp
from pyrogram import Client, filters
from pyrogram.types import ChatJoinRequest, CallbackQuery

from core.config import cfg
from core.database import db, get_sudos
from core.logger import logger
from utils.helpers import mention
from utils.log_reporter import send_log
from utils.rich import b, to_inline

# ── settings ───────────────────────────────────────────────────
JR_IMG_URL = "https://files.catbox.moe/a055r1.jpg"            # photo for the welcome DM. Empty = cfg.START_IMG
NOTIFY_IDS_EXTRA = []      # extra user ids that should also get the Accept/Reject DM
KEEP_DAYS = 3              # finished requests are deleted after this many days

# Errors that mean "this request no longer exists"
_STALE = {"UserAlreadyParticipant", "HideRequesterMissing", "UserNotParticipant"}

_locks: dict = {}
_img_cache: dict = {}


def _key(chat_id: int, user_id: int) -> str:
    return f"{chat_id}:{user_id}"


def _lock(key: str) -> asyncio.Lock:
    if len(_locks) > 5000:
        _locks.clear()
    return _locks.setdefault(key, asyncio.Lock())


def _notify_ids() -> list:
    return list(dict.fromkeys(list(cfg.OWNER_ID) + list(NOTIFY_IDS_EXTRA)))


# ══════════════════════════════════════════════
#  Welcome DM to the requester
# ══════════════════════════════════════════════
def _welcome_text(first_name: str, chat_title: str) -> str:
    name = html.escape(first_name or "there")
    title = html.escape(chat_title)
    return (
        f"<b>💐 Hey {name} 👋</b>\n\n"
        f"<blockquote expandable>"
        f"<b>🏵 Thank you for requesting to join {title}!</b>\n"
        f"<b>Your request has been sent — the admins will review it soon ✅</b>\n"
        f"<b>I'm Miss Cherry 🍒 — an advanced group management bot.</b>\n"
        f"<b>Add me to your own group and send /help to see my features ✨</b>"
        f"</blockquote>"
    )


def _welcome_markup(bot_username: str):
    rows = []
    if bot_username:
        rows.append([b("➕ Add Me", url=f"https://t.me/{bot_username}?startgroup=true", style="success")])
    rows.append([
        b("📨 Support", url=cfg.SUPPORT_LINK, style="primary", icon="support"),
        b("📢 Updates", url=cfg.UPDATE_LINK, style="primary", icon="updates"),
    ])
    return to_inline(rows)


async def _fetch_img(url: str):
    """Download the photo ourselves when Telegram can't fetch the URL."""
    data = _img_cache.get(url)
    if data is None:
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    if r.status != 200:
                        return None
                    data = await r.read()
        except Exception as e:
            logger.warning(f"[JoinReq] image download failed: {e!r}")
            return None
        if not data or len(data) > 10 * 1024 * 1024:
            return None
        _img_cache[url] = data
    bio = io.BytesIO(data)
    ext = url.split("?")[0].rsplit(".", 1)[-1].lower()
    bio.name = f"welcome.{ext if ext in ('jpg', 'jpeg', 'png', 'webp') else 'jpg'}"
    return bio


async def _send_welcome(client: Client, target_id: int, first_name: str, chat_title: str):
    text = _welcome_text(first_name, chat_title)
    me = client.me or await client.get_me()
    markup = _welcome_markup(me.username)
    img = (JR_IMG_URL or cfg.START_IMG or "").strip()
    try:
        if img:
            try:
                await client.send_photo(target_id, img, caption=text, reply_markup=markup)
                return "photo(url)"
            except Exception as e:
                logger.warning(f"[JoinReq] photo(url) failed: {e!r}")
            data = await _fetch_img(img)
            if data:
                try:
                    await client.send_photo(target_id, data, caption=text, reply_markup=markup)
                    return "photo(file)"
                except Exception as e:
                    logger.warning(f"[JoinReq] photo(file) failed: {e!r}")
        await client.send_message(target_id, text, reply_markup=markup)
        return "text"
    except Exception as e:
        logger.warning(f"[JoinReq] welcome DM to {target_id} failed: {e!r}")
        return None


# ══════════════════════════════════════════════
#  New join request
# ══════════════════════════════════════════════
def _owner_text(user, chat, username: str) -> str:
    full = html.escape(f"{user.first_name or ''} {user.last_name or ''}".strip() or "Unknown")
    return (
        "📥 <b>New Join Request</b>\n\n"
        f"👤 <b>Name:</b> <a href=\"tg://user?id={user.id}\">{full}</a>\n"
        f"🆔 <b>User ID:</b> <code>{user.id}</code>\n"
        f"🔗 <b>Username:</b> {username}\n"
        f"💬 <b>Chat:</b> {html.escape(chat.title or 'Group')} (<code>{chat.id}</code>)\n"
        f"🕒 <b>Time:</b> {datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n"
        "Accept or Reject this request?"
    )


def _decision_markup(chat_id: int, user_id: int):
    return to_inline([[
        b("✅ Accept", cb=f"jreq_accept_{chat_id}_{user_id}", style="success"),
        b("❌ Reject", cb=f"jreq_reject_{chat_id}_{user_id}", style="danger"),
    ]])


@Client.on_chat_join_request()
async def jreq_new(client: Client, request: ChatJoinRequest):
    try:
        user, chat = request.from_user, request.chat
        if not user or user.is_bot:
            return
        key = _key(chat.id, user.id)
        logger.info(f"[JoinReq] request: user={user.id} chat={chat.id}")
        username = f"@{user.username}" if user.username else "None"
        text = _owner_text(user, chat, username)

        # store first (so a very fast tap still finds it), prune old rows
        await db.join_requests.update_one(
            {"_id": key},
            {"$set": {"status": "pending", "messages": {}, "text": text, "ts": time.time()}},
            upsert=True,
        )
        await db.join_requests.delete_many({"ts": {"$lt": time.time() - KEEP_DAYS * 86400}})

        # welcome DM runs in parallel, owners are notified straight away
        welcome = asyncio.create_task(_send_welcome(
            client, getattr(request, "user_chat_id", None) or user.id,
            user.first_name, chat.title or "the group",
        ))

        messages = {}
        markup = _decision_markup(chat.id, user.id)
        for owner_id in _notify_ids():
            try:
                sent = await client.send_message(owner_id, text, reply_markup=markup)
                messages[str(owner_id)] = sent.id
            except Exception as e:
                logger.info(f"[JoinReq] owner {owner_id} not reachable: {e!r}")

        await db.join_requests.update_one({"_id": key}, {"$set": {"messages": messages}}, upsert=True)
        if not messages:
            await send_log(
                client,
                "⚠️ <b>Join request – no owner could be notified</b>\n\n"
                f"👤 {html.escape(user.first_name or 'User')} (<code>{user.id}</code>)\n"
                f"💬 {html.escape(chat.title or 'Group')} (<code>{chat.id}</code>)\n\n"
                "Owners must open the bot and press /start to receive these DMs.",
            )

        how = await welcome
        logger.info(f"[JoinReq] welcome DM -> {user.id}: {how or 'NOT sent'}")
    except Exception as e:
        logger.warning(f"[JoinReq] handler error: {e!r}")


# ══════════════════════════════════════════════
#  Accept / Reject buttons
# ══════════════════════════════════════════════
@Client.on_callback_query(filters.regex(r"^jreq_(accept|reject)_(-?\d+)_(\d+)$"))
async def jreq_decision(client: Client, query: CallbackQuery):
    try:
        _, action, chat_id, user_id = query.data.split("_")
        chat_id, user_id = int(chat_id), int(user_id)
    except Exception:
        return await query.answer()

    uid = query.from_user.id
    if uid not in cfg.OWNER_ID and uid not in NOTIFY_IDS_EXTRA and uid not in await get_sudos():
        return await query.answer("Ye button sirf owner ke liye hai.", show_alert=True)

    key = _key(chat_id, user_id)
    async with _lock(key):
        doc = await db.join_requests.find_one({"_id": key})

        # already decided (by another owner / earlier tap)
        if doc and doc.get("status") != "pending":
            await query.answer("Ye request pehle hi handle ho chuki hai.", show_alert=True)
            base = doc.get("text", "")
            done = doc.get("result", "⚠️ Already handled.")
            try:
                await query.message.edit_text(f"{base}\n\n{done}")
            except Exception:
                pass
            return

        accept = action == "accept"
        try:
            if accept:
                await client.approve_chat_join_request(chat_id, user_id)
            else:
                await client.decline_chat_join_request(chat_id, user_id)
            status = "accepted" if accept else "rejected"
            line = (f"✅ <b>Request accepted</b> by {mention(query.from_user)}" if accept
                    else f"❌ <b>Request rejected</b> by {mention(query.from_user)}")
        except Exception as e:
            name = type(e).__name__
            if name in _STALE:
                status = "stale"
                line = "⚠️ <b>This request is no longer pending</b> (user already joined or cancelled it)."
            else:
                logger.warning(f"[JoinReq] {action} failed ({name}): {e!r}")
                hint = " Bot ko 'Add members / Invite users' admin right chahiye." if name in (
                    "ChatAdminRequired", "ChatAdminInviteRequired", "Forbidden") else ""
                # buttons stay → fix the permission and tap again
                return await query.answer(f"❌ Failed: {name}.{hint}"[:190], show_alert=True)

        base = (doc or {}).get("text") or (query.message.text.html if query.message and query.message.text else "")
        await db.join_requests.update_one(
            {"_id": key},
            {"$set": {"status": status, "result": line, "decided_by": uid, "ts": time.time()}},
            upsert=True,
        )

        targets = dict((doc or {}).get("messages") or {})
        if query.message:
            targets.setdefault(str(query.message.chat.id), query.message.id)
        for owner_id, msg_id in targets.items():
            try:
                await client.edit_message_text(int(owner_id), msg_id, f"{base}\n\n{line}")
            except Exception:
                pass
    await query.answer()
