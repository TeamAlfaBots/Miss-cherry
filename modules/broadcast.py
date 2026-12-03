# ╔══════════════════════════════════════════╗
# ║      Miss Cherry - Broadcast Module      ║
# ╚══════════════════════════════════════════╝
#
#   /broadcast [all|groups|users]   (reply to the message to send)
#   /stopbroadcast                  stop a running broadcast
#
#   • FloodWait is waited out and retried (no more silent failures)
#   • users who blocked the bot / deleted their account are removed from the DB
#   • chats the bot was kicked from are marked inactive (settings are kept)
#   • live progress message
#   • "PeerIdInvalid" (bot's session forgot the peer after a restart) is NOT
#     treated as dead — those are counted separately and kept in the DB

import asyncio
import time

from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from core.filters import sudo_filter
from core.translator import _
from core.database import get_all_chats, get_all_users, remove_user, set_chat_active
from core.logger import logger

_DEAD_USER = {"UserIsBlocked", "InputUserDeactivated", "UserDeactivated", "UserDeactivatedBan"}
_DEAD_CHAT = {"ChannelPrivate", "ChannelInvalid", "ChatInvalid"}
_UNRESOLVED = {"PeerIdInvalid", "UserIdInvalid"}

_running = False
_stop = False


async def _send_one(original: Message, kind: str, target_id: int, st: dict):
    for _attempt in range(2):
        try:
            await original.copy(target_id)
            st["ok"] += 1
            return
        except FloodWait as e:
            await asyncio.sleep(min(int(e.value), 60) + 1)
            continue
        except Exception as e:
            name = type(e).__name__
            try:
                if kind == "user" and name in _DEAD_USER:
                    await remove_user(target_id)
                    st["removed"] += 1
                elif kind == "chat" and name in _DEAD_CHAT:
                    await set_chat_active(target_id, False)
                    st["removed"] += 1
                elif name in _UNRESOLVED:
                    st["unresolved"] += 1
                else:
                    st["failed"] += 1
            except Exception as db_err:
                logger.warning(f"broadcast: cleanup failed: {db_err!r}")
                st["failed"] += 1
            return
    st["failed"] += 1                       # FloodWait twice in a row


@Client.on_message(filters.command("stopbroadcast") & sudo_filter)
async def cmd_stopbroadcast(client: Client, message: Message):
    global _stop
    if not _running:
        return await message.reply("ℹ️ Abhi koi broadcast nahi chal raha.")
    _stop = True
    await message.reply("⏹ Broadcast rok raha hoon...")


@Client.on_message(filters.command("broadcast") & sudo_filter)
async def cmd_broadcast(client: Client, message: Message):
    global _running, _stop
    if _running:
        return await message.reply("⚠️ Ek broadcast abhi chal raha hai. Rokne ke liye /stopbroadcast")
    if not message.reply_to_message:
        return await message.reply(await _(message.chat.id, "broadcast.no_reply"))

    args = message.text.split(None, 1)
    target = args[1].strip().lower() if len(args) > 1 else "all"      # all | groups | users
    original = message.reply_to_message

    targets, seen = [], set()
    if target in ("all", "groups"):
        for c in await get_all_chats():
            if c["_id"] not in seen:
                seen.add(c["_id"]); targets.append(("chat", c["_id"]))
    if target in ("all", "users"):
        for u in await get_all_users():
            if u["_id"] not in seen:
                seen.add(u["_id"]); targets.append(("user", u["_id"]))

    total = len(targets)
    status_msg = await message.reply(await _(message.chat.id, "broadcast.started"))
    st = {"ok": 0, "failed": 0, "removed": 0, "unresolved": 0}
    _running, _stop = True, False
    last_edit, done = time.monotonic(), 0
    try:
        for kind, tid in targets:
            if _stop:
                break
            await _send_one(original, kind, tid, st)
            done += 1
            await asyncio.sleep(0.05)
            if done % 25 == 0 or time.monotonic() - last_edit > 8:
                last_edit = time.monotonic()
                try:
                    await status_msg.edit(
                        f"📡 <b>Broadcasting...</b> {done}/{total}\n"
                        f"✅ {st['ok']}  •  ❌ {st['failed'] + st['unresolved']}  •  🗑 {st['removed']}"
                    )
                except Exception:
                    pass
    finally:
        stopped = _stop
        _running, _stop = False, False

    failed = st["failed"] + st["removed"] + st["unresolved"]
    text = await _(message.chat.id, "broadcast.done", total=total, success=st["ok"], failed=failed)
    extra = []
    if st["removed"]:
        extra.append(f"🗑 {st['removed']} band/blocked users-chats DB se hata diye gaye.")
    if st["unresolved"]:
        extra.append(f"⚠️ {st['unresolved']} tak bot pahunch nahi paaya (restart ke baad bot ne unhe dekha nahi) — ye DB se NAHI hataye gaye.")
    if stopped:
        extra.append(f"⏹ Beech me roka gaya ({done}/{total}).")
    try:
        await status_msg.edit(text + ("\n\n" + "\n".join(extra) if extra else ""))
    except Exception:
        await message.reply(text + ("\n\n" + "\n".join(extra) if extra else ""))
