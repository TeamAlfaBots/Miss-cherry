# ╔══════════════════════════════════════════╗
# ║       Miss Cherry - Menus / Keyboards    ║
# ║   Rich Message buttons (Bot API 10.3)    ║
# ╚══════════════════════════════════════════╝
# *_rows()  -> button specs, rendered by utils.rich (Rich Message buttons)
# *_kb()    -> same menu as a classic InlineKeyboardMarkup (photo captions / fallback)

from core.config import cfg
from utils import icons  # noqa: F401  (merges ICONS into cfg.BUTTON_ICONS)
from utils.rich import b, to_inline


def start_rows():
    return [
        [b("📨 𝐒𝗎𝗉𝗉𝗈𝗋𝗍", url=cfg.SUPPORT_LINK, style="primary", icon="support"),
         b("📢 𝐔𝗉𝖽𝖺𝗍𝖾", url=cfg.UPDATE_LINK, style="primary", icon="updates")],
        [b("❓ 𝐇𝖾𝗅𝗉 & 𝐂𝗈𝗆𝗆𝖺𝗇𝖽𝗌", cb="help_menu", style="success", icon="help")],
        [b("🌐 𝐋𝖺𝗇𝗀𝗎𝖺𝗀𝖾", cb="lang_menu", style="danger", icon="language"),
         b("🪧 𝐈𝗇𝖿𝗈", cb="info_menu", style="danger", icon="info")],
    ]


def info_rows():
    owner = cfg.OWNER_USERNAME.lstrip("@")
    dev = cfg.DEVELOPER_USERNAME.lstrip("@")
    return [
        [b("👑 𝐎𝗐𝗇𝖾𝗋", url=f"https://t.me/{owner}" if owner else "", style="primary", icon="owner"),
         b("👨‍💻 𝐃𝖾𝗏𝖾𝗅𝗈𝗉𝖾𝗋", url=f"https://t.me/{dev}" if dev else "", style="primary", icon="developer")],
        [b("📂 𝐒𝗈𝗎𝗋𝖼𝖾", url=cfg.SOURCE_LINK, style="primary", icon="source")],
        [b("◀️ 𝐁𝖺𝖼𝗄", cb="start_menu", icon="back"),
         b("✖️ 𝐂𝗅𝗈𝗌𝖾", cb="close", style="danger", icon="close")],
    ]


def help_rows():
    return [
        [b("👮 𝐀𝖽𝗆𝗂𝗇", cb="help_admin", style="danger", icon="m_admin"),
         b("🌊 𝐀𝗇𝗍𝗂𝖿𝗅𝗈𝗈𝖽", cb="help_antiflood", style="danger", icon="m_antiflood"),
         b("🛡 𝐀𝗇𝗍𝗂𝗋𝖺𝗂𝖽", cb="help_antiraid", style="danger", icon="m_antiraid")],
        [b("✅ 𝐀𝗉𝗉𝗋𝗈𝗏𝖺𝗅", cb="help_approval", style="primary", icon="m_approval"),
         b("🔨 𝐁𝖺𝗇𝗌", cb="help_bans", style="primary", icon="m_bans"),
         b("🚫 𝐁𝗅𝗈𝖼𝗄𝗅𝗂𝗌𝗍", cb="help_blocklist", style="primary", icon="m_blocklist")],
        [b("🔍 𝐅𝗂𝗅𝗍𝖾𝗋𝗌", cb="help_filters", style="success", icon="m_filters"),
         b("👋 𝐆𝗋𝖾𝖾𝗍𝗂𝗇𝗀𝗌", cb="help_greetings", style="success", icon="m_greetings"),
         b("🌐 𝐋𝖺𝗇𝗀𝗎𝖺𝗀𝖾", cb="help_language", style="success", icon="m_language")],
        [b("📌 𝐏𝗂𝗇", cb="help_pin", style="danger", icon="m_pin"),
         b("🗑 𝐏𝗎𝗋𝗀𝖾", cb="help_purge", style="danger", icon="m_purge"),
         b("🚨 𝐑𝖾𝗉𝗈𝗋𝗍", cb="help_report", style="danger", icon="m_report")],
        [b("📜 𝐑𝗎𝗅𝖾𝗌", cb="help_rules", style="primary", icon="m_rules"),
         b("⚠️ 𝐖𝖺𝗋𝗇𝗂𝗇𝗀𝗌", cb="help_warning", style="primary", icon="m_warning"),
         b("🔑 𝐒𝗎𝖽𝗈", cb="help_sudo", style="primary", icon="m_sudo")],
        [b("🤖 𝐂𝗁𝖺𝗍𝖻𝗈𝗍", cb="help_chatbot", style="success", icon="m_chatbot"),
         b("🔐 𝐂𝖺𝗉𝗍𝖼𝗁𝖺", cb="help_captcha", style="success", icon="m_captcha"),
         b("🛡 𝐒𝖾𝖼𝗎𝗋𝗂𝗍𝗒", cb="help_security", style="success", icon="m_security")],
        [b("📖 𝐌𝗂𝗌𝗌 𝐂𝗁𝖾𝗋𝗋𝗒 𝐃𝗈𝖼𝗌", url=cfg.DOCS_URL, style="success", icon="docs")],
        [b("◀️ 𝐁𝖺𝖼𝗄", cb="start_menu", style="primary", icon="back"),
         b("✖️ 𝐂𝗅𝗈𝗌𝖾", cb="close", style="danger", icon="close")],
    ]


def lang_rows():
    langs = [("🇬🇧 𝐄𝗇𝗀𝗅𝗂𝗌𝗁", "en"), ("🇮🇳 हिन्दी", "hi"), ("🇮🇳 𝐁𝗁𝗈𝗃𝗉𝗎𝗋𝗂", "bh"),
             ("🇮🇳 தமிழ்", "ta"), ("🇸🇦 العربية", "ar"), ("🇷🇺 Русский", "ru")]
    rows = [[b(n, cb=f"setlang_{c}", style="success", icon=f"l_{c}") for n, c in langs[i:i + 2]]
            for i in range(0, len(langs), 2)]
    rows.append([b("◀️ 𝐁𝖺𝖼𝗄", cb="start_menu", style="primary", icon="back"),
                 b("✖️ 𝐂𝗅𝗈𝗌𝖾", cb="close", style="danger", icon="close")])
    return rows


def back_close_rows(back_data: str = "help_menu"):
    return [[b("◀️ 𝐁𝖺𝖼𝗄", cb=back_data, style="primary", icon="back"),
             b("✖️ 𝐂𝗅𝗈𝗌𝖾", cb="close", style="danger", icon="close")]]


def back_rows(back_data: str = "help_menu"):
    return [[b("◀️ 𝐁𝖺𝖼𝗄", cb=back_data, style="primary", icon="back")]]


# classic keyboards (photo captions / fallback)
def start_kb():            return to_inline(start_rows())
def info_kb():             return to_inline(info_rows())
def help_kb():             return to_inline(help_rows())
def lang_kb():             return to_inline(lang_rows())
def back_close_kb(back_data: str = "help_menu"): return to_inline(back_close_rows(back_data))
def back_kb(back_data: str = "help_menu"):       return to_inline(back_rows(back_data))
    
