# ╔══════════════════════════════════════════╗
# ║   Miss Cherry - Antiflood Module         ║
# ╚══════════════════════════════════════════╝

import time
from collections import deque
from pyrogram import Client, filters
from pyrogram.types import Message
from core.filters import can_change_info_filter
from core.compat import is_chat_admin
from core.translator import _
from core.database import (
    set_flood, get_flood, set_flood_mode,
    set_flood_timer, set_clear_flood, is_approved
)
from utils.time_parser import parse_time, seconds_to_str
from utils.chat_helpers import apply_action

# chat_id -> {user_id: deque[timestamps]}   (true sliding window)
flood_data: dict = {}
_last_cleanup = 0.0


def _cleanup(now: float):
    """Drop users that have been silent for a day so memory never grows."""
    global _last_cleanup
    if now - _last_cleanup < 300:
        return
    _last_cleanup = now
    for chat_id in list(flood_data):
        users = flood_data[chat_id]
        for uid in list(users):
            dq = users[uid]
            if not dq or now - dq[-1] > 86400:
                del users[uid]
        if not users:
            del flood_data[chat_id]


@Client.on_message(filters.command("flood") & ~filters.private)
async def cmd_flood_status(client: Client, message: Message):
    data = await get_flood(message.chat.id)
    timer_count = data.get("timer_count", 0)
    timer_duration = data.get("timer_duration", 0)
    limit = data.get("limit", 0)

    if not limit and not (timer_count and timer_duration):
        return await message.reply(await _(message.chat.id, "antiflood.status_off"))

    mode = data.get("mode", "ban")
    clear = "Yes" if data.get("clear", True) else "No"

    if timer_count and timer_duration:
        window = seconds_to_str(timer_duration)
        await message.reply(
            await _(message.chat.id, "antiflood.status_on",
                    limit=f"{timer_count} (in {window})", mode=mode, clear=clear)
        )
    else:
        await message.reply(
            await _(message.chat.id, "antiflood.status_on",
                    limit=f"{limit} (in 5s)", mode=mode, clear=clear)
        )


@Client.on_message(filters.command("setflood") & ~filters.private & can_change_info_filter)
async def cmd_setflood(client: Client, message: Message):
    args = message.text.split(None, 1)
    if len(args) < 2:
        return await message.reply("Usage: <code>/setflood &lt;number/off&gt;</code>")
    val = args[1].lower()
    if val in ("off", "no", "0"):
        await set_flood(message.chat.id, 0)
        return await message.reply(await _(message.chat.id, "antiflood.disabled"))
    if not val.isdigit():
        return await message.reply("❌ Provide a valid number.")
    await set_flood(message.chat.id, int(val))
    await set_flood_timer(message.chat.id, 0, 0)  # clear any timer override
    await message.reply(await _(message.chat.id, "antiflood.enabled", limit=val))


@Client.on_message(filters.command("setfloodtimer") & ~filters.private & can_change_info_filter)
async def cmd_setfloodtimer(client: Client, message: Message):
    args = message.text.split(None, 2)
    if len(args) < 2:
        return await message.reply("Usage: <code>/setfloodtimer &lt;count&gt; &lt;duration&gt;</code> or <code>/setfloodtimer off</code>")
    if args[1].lower() in ("off", "no"):
        await set_flood_timer(message.chat.id, 0, 0)
        return await message.reply(await _(message.chat.id, "antiflood.timer_off"))
    if len(args) < 3:
        return await message.reply("Usage: <code>/setfloodtimer &lt;count&gt; &lt;duration&gt;</code>")
    count = int(args[1]) if args[1].isdigit() else 0
    duration = parse_time(args[2])
    if not count or not duration:
        return await message.reply("❌ Invalid format. Example: <code>/setfloodtimer 10 30s</code>")
    await set_flood_timer(message.chat.id, count, duration)
    await message.reply(await _(message.chat.id, "antiflood.timer_set", count=count, duration=args[2]))


@Client.on_message(filters.command("floodmode") & ~filters.private & can_change_info_filter)
async def cmd_floodmode(client: Client, message: Message):
    valid = ("ban", "mute", "kick", "tban", "tmute")
    args = message.text.split(None, 1)
    if len(args) < 2 or args[1].lower() not in valid:
        return await message.reply(f"Options: <code>{'</code> | <code>'.join(valid)}</code>")
    await set_flood_mode(message.chat.id, args[1].lower())
    await message.reply(await _(message.chat.id, "antiflood.mode_set", mode=args[1].lower()))


@Client.on_message(filters.command("clearflood") & ~filters.private & can_change_info_filter)
async def cmd_clearflood(client: Client, message: Message):
    args = message.text.split(None, 1)
    val = args[1].lower() in ("yes", "on") if len(args) > 1 else True
    await set_clear_flood(message.chat.id, val)
    await message.reply(await _(message.chat.id, "antiflood.clear_set", value="Yes" if val else "No"))


@Client.on_message(~filters.private & ~filters.service & ~filters.regex(r"^/"), group=10)
async def track_flood(client: Client, message: Message):
    if not message.from_user:
        return
    chat_id = message.chat.id
    user_id = message.from_user.id
    if await is_approved(chat_id, user_id) or await is_chat_admin(client, chat_id, user_id):
        return
    data = await get_flood(chat_id)

    # A timer-based limit (set via /setfloodtimer) overrides the plain
    # /setflood limit when configured.
    timer_count = data.get("timer_count", 0)
    timer_duration = data.get("timer_duration", 0)
    if timer_count and timer_duration:
        limit = timer_count
        window = timer_duration
    else:
        limit = data.get("limit", 0)
        window = 5

    if not limit:
        return
    now = time.time()
    _cleanup(now)

    # Sliding window: keep only the timestamps that are still inside the
    # window, trigger when `limit` messages fall inside it.
    dq = flood_data.setdefault(chat_id, {}).setdefault(user_id, deque())
    dq.append(now)
    while dq and now - dq[0] > window:
        dq.popleft()

    if len(dq) >= limit:
        dq.clear()
        mode = data.get("mode", "ban")
        if data.get("clear", True):
            try:
                await message.delete()
            except Exception:
                pass
        try:
            await apply_action(client, chat_id, user_id, mode)
            key = f"antiflood.triggered_{mode}"
            await message.reply(await _(chat_id, key, name=message.from_user.mention))
        except Exception:
            pass
        # Flood was actioned (message likely deleted) — stop later handlers.
        message.stop_propagation()
