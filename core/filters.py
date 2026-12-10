# ╔══════════════════════════════════════════╗
# ║       Miss Cherry - Custom Filters       ║
# ╚══════════════════════════════════════════╝

from pyrogram import filters
from pyrogram.types import Message
from core.config import cfg
from core.compat import is_admin_status, is_owner_status, enum_name
from core.database import get_sudos, get_chat_settings


async def _owner_check(_, __, message: Message) -> bool:
    return bool(message.from_user and message.from_user.id in cfg.OWNER_ID)


async def _sudo_check(_, __, message: Message) -> bool:
    if not message.from_user:
        return False
    if message.from_user.id in cfg.OWNER_ID:
        return True
    sudos = await get_sudos()
    return message.from_user.id in sudos


async def _is_admin(client, message: Message) -> bool:
    if not message.from_user:
        return False
    if message.from_user.id in cfg.OWNER_ID:
        return True
    sudos = await get_sudos()
    if message.from_user.id in sudos:
        return True
    try:
        member = await client.get_chat_member(message.chat.id, message.from_user.id)
        return is_admin_status(member.status)
    except Exception:
        return False


async def _admin_check(_, client, message: Message) -> bool:
    is_admin = await _is_admin(client, message)
    if is_admin:
        return True

    # Not an admin — if this chat has "adminerror" replies enabled,
    # let the user know why the command was rejected.
    if message.chat and message.chat.id:
        try:
            settings = await get_chat_settings(message.chat.id)
            if settings.get("adminerror", False):
                from core.translator import _ as translate
                text = await translate(message.chat.id, "general.not_admin")
                await message.reply(text)
        except Exception:
            pass

    return False


# ══════════════════════════════════════════════
#  Per-right permission checks
# ══════════════════════════════════════════════
# Who passes a check:
#   1. bot owners (OWNER_ID) and sudo users   -> always
#   2. group creator                          -> always
#   3. normal admin                           -> ONLY if Telegram says they
#                                                hold the specific right
#   4. everyone else (members, no-rights
#      admins, anonymous admins)              -> never
#
# This stops an admin with few rights from using the BOT's rights
# (the bot is usually a full admin) to do things they can't do themselves.

RIGHT_LABELS = {
    "can_change_info":      "Change Group Info",
    "can_delete_messages":  "Delete Messages",
    "can_restrict_members": "Ban Users",
    "can_invite_users":     "Invite Users via Link",
    "can_pin_messages":     "Pin Messages",
    "can_promote_members":  "Add New Admins",
    "can_manage_video_chats": "Manage Video Chats",
}

ALL_RIGHTS = tuple(RIGHT_LABELS)


async def get_user_rights(client, chat_id: int, user_id: int):
    """
    Returns (is_admin, rights) for a user in a chat.
      rights = set of right names the user really holds.
    Bot owners / sudo / chat creator get every right.
    """
    if user_id in cfg.OWNER_ID:
        return True, set(ALL_RIGHTS)
    if user_id in await get_sudos():
        return True, set(ALL_RIGHTS)
    try:
        member = await client.get_chat_member(chat_id, user_id)
    except Exception:
        return False, set()
    if is_owner_status(member.status):
        return True, set(ALL_RIGHTS)
    if enum_name(member.status) == "administrator":
        priv = member.privileges
        held = {r for r in ALL_RIGHTS if priv and getattr(priv, r, False)}
        return True, held
    return False, set()


async def _notify_denied(message: Message, is_admin: bool, right: str):
    """Tell the user why they were refused (without spamming strangers)."""
    try:
        if is_admin:
            # a real admin who lacks this one right: always explain
            label = RIGHT_LABELS.get(right, right)
            await message.reply(
                f"❌ <b>Aapke paas ye right nahi hai:</b> <code>{label}</code>\n"
                f"<i>You need the \"{label}\" admin right to use this command.</i>"
            )
            return
        settings = await get_chat_settings(message.chat.id)
        if settings.get("adminerror", False):
            from core.translator import _ as translate
            await message.reply(await translate(message.chat.id, "general.not_admin"))
    except Exception:
        pass


def has_right(right: str, name: str = None):
    """Build a filter that passes only when the sender holds `right`."""
    assert right in RIGHT_LABELS, f"unknown right: {right}"

    async def _check(_, client, message: Message) -> bool:
        if not message.from_user or not message.chat:
            return False
        is_admin, rights = await get_user_rights(
            client, message.chat.id, message.from_user.id
        )
        if right in rights:
            return True
        await _notify_denied(message, is_admin, right)
        return False

    return filters.create(_check, name or f"Has_{right}")


owner_filter = filters.create(_owner_check, "OwnerFilter")
sudo_filter  = filters.create(_sudo_check,  "SudoFilter")

# Plain "is any admin" filter. Only use this for harmless commands
# (e.g. /admincache). Anything that changes something must use a
# right-specific filter below.
admin_filter = filters.create(_admin_check, "AdminFilter")

can_change_info_filter = has_right("can_change_info")
can_delete_filter      = has_right("can_delete_messages")
can_restrict_filter    = has_right("can_restrict_members")
can_pin_filter         = has_right("can_pin_messages")
can_invite_filter      = has_right("can_invite_users")
can_promote_filter     = has_right("can_promote_members")
