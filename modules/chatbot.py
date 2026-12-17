# ╔══════════════════════════════════════════╗
# ║      Miss Cherry - Chatbot Module        ║
# ║  DeepSeek AI + Hinglish dataset + owners ║
# ╚══════════════════════════════════════════╝
#
# Files used (all inside the /chatbot folder at the repo root):
#   chatbot/train.jsonl       Hinglish example chats  (retrieval + local replies)
#   chatbot/personality.json  Cherry's persona rules   (becomes the system prompt)
#   chatbot/owners.json       owners: how the bot talks to them (Sir/Boss/Mam)
#
# How a reply is made
#   1. Owner  -> special respectful prompt (no dataset examples, always "aap").
#   2. Others -> short greeting/bye: answered straight from the dataset (free, instant)
#                otherwise 3 similar dataset chats are put in the prompt as *style*
#                examples and DeepSeek writes the reply.
#   3. Every API key / base URL failed -> best dataset reply (owners get a polite message).
#
# Mood / memory / roast / flirt logic lives in  core/chatmind.py  (see its header):
#   • mood-aware tone (sad -> soft, angry -> calm, rude -> cool + sassy, playful -> playful)
#   • group context (who is talking) + long-term facts about each user
#   • optional per-chat  /chatbot roast on|off   /chatbot flirt on|off   /chatbot memory on|off
#   • /mymemory  /forgetme  for every user
#
# API keys / base URLs / models live in  core/apiprovider.py  (keys come from env:
#   DEEPSEEK_API_KEY=key1,key2,key3).  This file only calls  call_llm()  from there.
#   Owner command:  /llmstatus   (shows every key's state)   /llmstatus reset

import asyncio
import html
import json
import random
import re
import time
from pathlib import Path

from pyrogram import Client, filters, enums
from pyrogram.types import Message

from core import chatmind
from core.apiprovider import call_llm, has_providers, reset_cooldowns, status_text
from core.compat import enum_name
from core.database import (
    set_chatbot, get_chatbot,
    get_chat_history, save_chat_history,
)
from core.filters import can_change_info_filter, owner_filter
from core.logger import logger
from core.translator import _

DATA_DIR = Path(__file__).resolve().parent.parent / "chatbot"

USER_COOLDOWN = 3          # seconds between replies to the same normal user
HISTORY_SENT = 12          # last N messages sent to the model
EXAMPLES_K = 3             # dataset examples per request
MIN_SCORE = 0.3            # minimum word-overlap score for an example


# ══════════════════════════════════════════════
#  OWNERS  (chatbot/owners.json)
# ══════════════════════════════════════════════
def _load_owners():
    try:
        data = json.loads((DATA_DIR / "owners.json").read_text(encoding="utf-8"))
        owners = {int(o["id"]): o for o in data.get("owners", [])}
        return owners, bool(data.get("reply_to_all", False))
    except Exception as e:
        logger.warning(f"chatbot: owners.json not loaded ({e!r})")
        return {}, False


OWNERS, REPLY_TO_ALL = _load_owners()


def _owner_prompt(owner: dict, first_name: str) -> str:
    calls = owner.get("call") or ["Sir"]
    main = owner.get("role") == "main_owner"
    if owner.get("gender") == "female":
        text = (
            f"SPECIAL: Abhi tum apni OWNER se baat kar rahi ho (naam: {first_name}). "
            f"Unhe hamesha '{calls[0]}' bolo. Bahut izzat aur pyaar bhare, meethe aur caring andaaz me "
            "baat karo, 'aap' use karo ('tum' nahi). Kabhi kabhi 🌸 💖 🙏 jaise emojis chalenge. "
            "Ye izzat aur apnepan hai, romantic baat nahi."
        )
    else:
        alt = f" aur kabhi kabhi '{calls[1]}'" if len(calls) > 1 else ""
        text = (
            f"SPECIAL: Abhi tum apne{' MAIN' if main else ''} OWNER se baat kar rahi ho (naam: {first_name}). "
            f"Unhe hamesha '{calls[0]}'{alt} bolo. Bahut adab aur izzat se baat karo, 'aap' use karo "
            f"('tum' nahi). Jawab chhote aur seedhe rakho, 'Ji {calls[0]}' jaisa andaaz chalega."
        )
    text += (
        " Agar wo koi kaam bole jo tum sirf chat se nahi kar sakti (ban, promote, etc.), "
        "jhooth mat bolo ki kar diya — sahi command batao."
    )
    if owner.get("extra"):
        text += " " + owner["extra"]
    return text


def _owner_fallback(owner: dict, reason: str = "") -> str:
    call = (owner.get("call") or ["Sir"])[0]
    text = f"Ji {call}, abhi thodi technical dikkat aa gayi hai 🙏 thodi der baad phir try kijiye."
    if reason and owner.get("role") == "main_owner":      # debug info only for the main owner
        text += f"\n\n🛠 {reason}"
    return text


# ══════════════════════════════════════════════
#  DATASET  (chatbot/train.jsonl)
# ══════════════════════════════════════════════
_STOP = {"hai", "kya", "ho", "me", "ko", "ka", "ki", "ke", "se", "to", "toh", "aur", "or", "ye",
         "yaar", "mujhe", "mera", "main", "cherry", "miss", "hu", "hoon", "tum", "ek", "bhi", "na"}
_ALIAS = {"nhi": "nahi", "kr": "kar", "kro": "karo", "btao": "batao", "rha": "raha", "rhi": "rahi",
          "bnao": "banao", "hu": "hoon", "bht": "bahut", "pls": "please", "plz": "please"}


def _tok(text: str) -> set:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {_ALIAS.get(w, w) for w in words if w not in _STOP}


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


_ASSIST_RX = re.compile(r"(?i)(^\s*(zaroor|bilkul|certainly|of course|sure[,!])|madad kar|assist|language model|•|^\s*\d+[.)]\s|^\s*[-*]\s)", re.M)


def _human_ok(text: str) -> bool:
    """Only short, chatty replies are shown to the model as style examples."""
    return (len(text) <= 160 and text.count("\n") <= 1
            and not _ASSIST_RX.search(text) and not re.search(r"\bAI\b", text))


class _Data:
    def __init__(self):
        self.ready = False
        self.rows: list = []          # (category, subcategory, messages)
        self.toks: list = []          # frozenset of user-word tokens per row
        self.index: dict = {}         # token -> [row ids]
        self.local: dict = {}         # normalized greeting/closing -> [replies]
        self._lock = asyncio.Lock()

    def _build(self):
        path = DATA_DIR / "train.jsonl"
        rows, toks, index, local = [], [], {}, {}
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                msgs = r.get("m") or []
                if len(msgs) < 2:
                    continue
                i = len(rows)
                user_text = " ".join(msgs[0::2])
                t = frozenset(_tok(user_text))
                rows.append((r.get("c", ""), r.get("s", ""), msgs))
                toks.append(t)
                for w in t:
                    index.setdefault(w, []).append(i)
                if r.get("c") in ("greeting", "closing"):
                    key = _norm(msgs[0])
                    if key and len(key.split()) <= 5:
                        local.setdefault(key, []).append(msgs[1])
        self.rows, self.toks, self.index, self.local = rows, toks, index, local
        logger.info(f"chatbot dataset loaded: {len(rows)} rows, {len(local)} local phrases")

    async def ensure(self):
        if self.ready:
            return
        async with self._lock:
            if self.ready:
                return
            try:
                await asyncio.to_thread(self._build)
            except Exception as e:
                logger.warning(f"chatbot: dataset not loaded ({e!r}) — running without it")
            self.ready = True

    def local_reply(self, text: str):
        key = _norm(text)
        if not key or len(key.split()) > 5:
            return None
        replies = self.local.get(key)
        return random.choice(replies) if replies else None

    def examples(self, text: str, k: int = EXAMPLES_K) -> list:
        """Most similar dataset chats (first exchange only), one per subcategory."""
        q = _tok(text)
        if not q or not self.rows:
            return []
        limit = len(self.rows) * 0.2       # ignore words that are in >20% of rows
        cand = set()
        for w in q:
            ids = self.index.get(w)
            if ids and len(ids) < limit:
                cand.update(ids)
        scored = []
        for i in cand:
            t = self.toks[i]
            inter = len(q & t)
            if inter:
                s = inter / len(q | t)
                if s >= MIN_SCORE:
                    scored.append((s, i))
        scored.sort(reverse=True)
        out, seen = [], set()
        for _s, i in scored:
            cat, sub, msgs = self.rows[i]
            if (cat, sub) in seen or not _human_ok(msgs[1]):
                continue
            seen.add((cat, sub))
            out.append((msgs[0], msgs[1]))
            if len(out) == k:
                break
        return out


DATA = _Data()


# ══════════════════════════════════════════════
#  PERSONA / PROMPT  (chatbot/personality.json)
# ══════════════════════════════════════════════
def _load_persona() -> str:
    try:
        p = json.loads((DATA_DIR / "personality.json").read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"chatbot: personality.json not loaded ({e!r})")
        p = {}
    def block(title, key):
        items = p.get(key) or []
        return f"{title}:\n" + "\n".join(f"- {x}" for x in items) if items else ""
    voice = p.get("voice", {})
    parts = [
        "Tum Cherry (Miss Cherry 🍒) ho — is Telegram group ki friendly, thodi masti-khor ladki jaisi dost. "
        "Tum ek dost ki tarah chat karti ho, assistant ki tarah nahi. "
        "Natural Hinglish (Roman script) me baat karti ho; agar user pure English me likhe to English me jawab do.",
        f"Voice: {voice.get('gender_grammar', '')}. User ko {', '.join(voice.get('address_user_as', []))} bol sakti ho; "
        f"{', '.join(voice.get('avoid_address', []))} mat bolo.",
        block("Tone", "tone"),
        block("Human texting style (MOST IMPORTANT)", "human_texting"),
        block("Kabhi aisa mat bolo", "never_say"),
        block("Style rules", "style_rules"),
        block("Identity rules", "identity_rules"),
        block("Natural chat rules", "natural_chat_rules"),
        block("Avoid", "avoid"),
        "Messages '[Naam]: text' format me aate hain — Naam bolne waale ka hai. Apne jawab me '[Naam]:' "
        "likhna nahi; naam kabhi kabhi hi use karo. Jawab chhote rakho — zyadatar ek hi line.",
    ]
    return "\n\n".join(x for x in parts if x)


PERSONA = _load_persona()


def build_system(examples: list, owner: dict = None, first_name: str = "", extras: list = None) -> str:
    system = PERSONA
    if owner:
        system += "\n\n" + _owner_prompt(owner, first_name or "Owner")
    elif examples:
        shots = "\n\n".join(f"User: {u}\nCherry: {a}" for u, a in examples)
        system += (
            "\n\nStyle ke examples (sirf andaaz/tone samajhne ke liye — inhe apni yaad ya fact "
            "mat samajhna, copy mat karo):\n" + shots
        )
    for block in extras or []:          # mood / memory / group context / roast / flirt (core/chatmind.py)
        system += "\n\n" + block
    return system


def _clean(reply: str) -> str:
    reply = (reply or "").strip().replace("**", "").replace("`", "")
    reply = re.sub(r"(?m)^\s*\[[^\]\n]{1,40}\]\s*:\s*", "", reply)          # "[Cherry]: " tags
    reply = re.sub(r"(?m)^\s*(?:[-•*]|\d+[.)])\s+", "", reply)                 # bullets / numbering
    reply = re.sub(r"\n{2,}", "\n", reply)
    return reply[:700].strip()


def _safe(text: str) -> str:
    """Model text is plain text. Send it as HTML (so strrply.py can turn emoji into premium
    emoji) after escaping < > & so the model can never break the formatting."""
    return html.escape(text, quote=False)


def _split_bubbles(reply: str, max_parts: int = 3) -> list:
    """Each line = one chat bubble (like a person texting twice), max 3."""
    parts = [p.strip() for p in (reply or "").split("\n") if p.strip()]
    if len(parts) > max_parts:
        parts = parts[:max_parts - 1] + [" ".join(parts[max_parts - 1:])]
    return parts or [reply]


_CRISIS_FALLBACK = ("main yahin hoon yaar, par abhi meri taraf se dikkat aa rahi hai 🙏 please abhi kisi apne se "
                    "baat karo. agar khud ko nuksan pahunchane ka mann ho to turant helpline par call karo "
                    "(India: Tele-MANAS 14416).")


async def generate_reply(history: list, text: str, first_name: str, owner: dict = None, turn=None):
    """Returns (reply, updated_history).  `turn` comes from chatmind.prepare()."""
    await DATA.ensure()
    first_name = chatmind.clean_name(first_name)
    msg = f"[{first_name}]: {text}"
    base = history

    # 1. free instant reply for short greetings / goodbyes (never for owners / upset users)
    if not owner and (turn is None or turn.mood in ("neutral", "playful")):
        local = DATA.local_reply(text)
        if local:
            return local, history + [{"role": "user", "content": msg},
                                     {"role": "assistant", "content": local}]

    history = history + [{"role": "user", "content": msg}]

    # 2. LLM (core/apiprovider.py) with persona + mood / memory / group context
    reply, reason = "", ""
    if not has_providers():
        reason = "Koi API key set nahi hai (core/apiprovider.py + env me KEY=key1,key2)"
        logger.warning(f"chatbot: {reason}")
    else:
        try:
            skip = owner or (turn is not None and turn.skip_examples)
            examples = [] if skip else DATA.examples(text)
            system = build_system(examples, owner, first_name, turn.extras if turn else None)
            reply = _clean(await call_llm(system, history[-HISTORY_SENT:]))
        except Exception as e:
            reason = str(e)[:160] or repr(e)
            logger.warning(f"chatbot: all API keys failed: {reason}")

    # 3. fallback. A fallback line is NOT saved to the history (the model must never
    #    "remember" saying it), so the history is returned exactly as it came in.
    if not reply:
        if turn is not None and turn.mood == "crisis":
            return _CRISIS_FALLBACK, base
        if owner:
            return _owner_fallback(owner, reason), base
        best = [] if (turn is not None and turn.skip_examples) else DATA.examples(text, 1)
        return (best[0][1] if best else "Abhi thoda issue aa gaya yaar 😅 thodi der baad try karo."), base

    return reply, history + [{"role": "assistant", "content": reply}]


# ══════════════════════════════════════════════
#  HANDLERS
# ══════════════════════════════════════════════
_FLAG_TEXT = {
    "roast":  ("😏 Roast mode", "halka dosti wala chheda — sirf usse jo bot se baat kare"),
    "flirt":  ("💫 Flirty mode", "halka, saaf-suthra filmy mazaak — sirf jab user khud shuru kare"),
    "memory": ("🧠 Memory", "group ka context + har user ke baare me yaad rakhna"),
}


async def _status_text(chat_id: int) -> str:
    key = "chatbot.status_on" if await get_chatbot(chat_id) else "chatbot.status_off"
    flags = await chatmind.get_flags(chat_id)
    lines = [await _(chat_id, key), ""]
    for name, (title, _desc) in _FLAG_TEXT.items():
        lines.append(f"{title}: <b>{'ON ✅' if flags[name] else 'OFF ❌'}</b>  (<code>/chatbot {name} on|off</code>)")
    return "\n".join(lines)


@Client.on_message(filters.command("chatbot") & ~filters.private & can_change_info_filter)
async def cmd_chatbot(client: Client, message: Message):
    chat_id = message.chat.id
    args = [a.lower() for a in message.text.split()[1:]]
    if not args:
        return await message.reply(await _status_text(chat_id))

    if args[0] in ("on", "off"):
        val = args[0] == "on"
        await set_chatbot(chat_id, val)
        return await message.reply(await _(chat_id, "chatbot.on" if val else "chatbot.off"))

    if args[0] in _FLAG_TEXT and len(args) > 1 and args[1] in ("on", "off"):
        val = args[1] == "on"
        await chatmind.set_flag(chat_id, args[0], val)
        title, desc = _FLAG_TEXT[args[0]]
        return await message.reply(f"{title}: <b>{'ON ✅' if val else 'OFF ❌'}</b>\n<i>{desc}</i>")

    await message.reply(
        "Use: <code>/chatbot on|off</code>\n"
        "<code>/chatbot roast on|off</code>\n<code>/chatbot flirt on|off</code>\n"
        "<code>/chatbot memory on|off</code>")


@Client.on_message(filters.command("mymemory"))
async def cmd_mymemory(client: Client, message: Message):
    """Anybody: show what the bot remembers about *you* in this chat."""
    if not message.from_user:
        return
    profile = await chatmind.get_profile(message.chat.id, message.from_user.id)
    facts = profile.get("facts") or []
    if not facts:
        return await message.reply("Abhi mujhe tumhare baare me kuch khaas yaad nahi hai 🙂")
    lines = "\n".join(f"• {html.escape(f)}" for f in facts)
    await message.reply(f"🧠 <b>Tumhare baare me mujhe ye yaad hai:</b>\n{lines}\n\n"
                        "<i>Bhulwana ho to /forgetme likho.</i>")


@Client.on_message(filters.command("forgetme"))
async def cmd_forgetme(client: Client, message: Message):
    """Anybody: delete what the bot remembers about *you* in this chat (+ chat history)."""
    if not message.from_user:
        return
    await chatmind.forget(message.chat.id, message.from_user.id)
    await message.reply("Done ✅ tumhare baare me jo yaad tha sab bhula diya.")


_last_reply: dict = {}


def _addressed(client_me, message: Message) -> bool:
    """Old rules: direct group message, reply to the bot, or bot mentioned."""
    has_mention = bool(message.entities and any(
        e.type == enums.MessageEntityType.MENTION for e in message.entities))
    is_direct = message.reply_to_message is None and not has_mention
    rep = message.reply_to_message
    is_reply_bot = bool(rep and rep.from_user and rep.from_user.id == client_me.id)
    is_mentioned = bool(client_me.username and
                        f"@{client_me.username}".lower() in (message.text or "").lower())
    return is_direct or is_reply_bot or is_mentioned


def _mentioned_or_replied(client_me, message: Message) -> bool:
    """Strict check used for owners in groups: the bot must be @mentioned,
    or the message must be a reply to one of the bot's own messages."""
    rep = message.reply_to_message
    if rep and rep.from_user and rep.from_user.id == client_me.id:
        return True
    return bool(client_me.username and
                f"@{client_me.username}".lower() in (message.text or "").lower())


async def _typing(client: Client, chat_id: int):
    try:
        await client.send_chat_action(chat_id, enums.ChatAction.TYPING)
    except Exception:
        pass


def _typing_secs(text: str) -> float:
    return min(0.5 + len(text) * 0.04, 3.5)


async def _pause(seconds: float):
    await asyncio.sleep(seconds)


@Client.on_message(filters.text & ~filters.private & ~filters.service & ~filters.regex(r"^/"), group=12)
async def group_recorder(client: Client, message: Message):
    """Keeps the last few group messages in RAM so Cherry knows who is talking (not saved to DB)."""
    user = message.from_user
    if not user or user.is_bot or not message.text:
        return
    if not await get_chatbot(message.chat.id):
        return
    if (await chatmind.get_flags(message.chat.id))["memory"]:
        chatmind.note_message(message.chat.id, user.id, user.first_name or "User", message.text)


@Client.on_message(filters.text & ~filters.service & ~filters.regex(r"^/"), group=13)
async def chatbot_handler(client: Client, message: Message):
    user = message.from_user
    if not user or user.is_bot or not message.text:
        return
    owner = OWNERS.get(user.id)
    is_private = enum_name(message.chat.type) == "private"

    if is_private:
        if not owner:                      # DMs: only owners are answered
            return
    else:
        me = client.me or await client.get_me()
        if owner:
            # owners are answered even when the chatbot is OFF in this group,
            # but (default) only on @mention or reply-to-bot — not every message
            if not REPLY_TO_ALL and not _mentioned_or_replied(me, message):
                return
        else:
            if not await get_chatbot(message.chat.id):
                return
            if not _addressed(me, message):
                return

    if not owner:                          # light anti-spam for normal users
        key = (message.chat.id, user.id)
        now = time.monotonic()
        last = _last_reply.get(key)
        if last is not None and now - last < USER_COOLDOWN:
            return
        _last_reply[key] = now
        if len(_last_reply) > 20000:
            _last_reply.clear()

    chat_id = message.chat.id
    name = user.first_name or "User"
    thread = {"message_thread_id": message.message_thread_id} if getattr(message, "message_thread_id", None) else {}

    # mood / memory / roast / flirt decisions (core/chatmind.py)
    turn = await chatmind.prepare(chat_id, user.id, name, message.text,
                                  owner=bool(owner), private=is_private)
    if turn.ignore:                        # user keeps being abusive -> stay quiet for a while
        return
    if turn.forced_reply:
        return await message.reply(_safe(turn.forced_reply), parse_mode=enums.ParseMode.HTML)

    t0 = time.monotonic()
    await _typing(client, chat_id)
    history = await get_chat_history(chat_id, user.id)
    reply, updated = await generate_reply(history, message.text, name, owner, turn)
    await save_chat_history(chat_id, user.id, updated)
    if turn.memory and len(updated) > len(history):        # a real reply was written
        chatmind.after_reply(chat_id, user.id, name, updated)

    for i, part in enumerate(_split_bubbles(reply)):
        # a person needs time to type: ~0.04 s per character (the model's own time counts)
        wait = _typing_secs(part) - ((time.monotonic() - t0) if i == 0 else 0)
        if wait > 0:
            await _typing(client, chat_id)
            await _pause(wait)
        try:
            if i == 0 and not is_private:
                await message.reply(_safe(part), parse_mode=enums.ParseMode.HTML)     # group: reply to the message
            else:
                await client.send_message(chat_id, _safe(part), parse_mode=enums.ParseMode.HTML, **thread)
        except Exception as e:
            logger.warning(f"chatbot: send failed: {e!r}")
            break


@Client.on_message(filters.command("llmstatus") & owner_filter)
async def cmd_llmstatus(client: Client, message: Message):
    """Owner: show every API key's health.  /llmstatus reset  -> clear all cooldowns."""
    args = message.text.split(None, 1)
    if len(args) > 1 and args[1].strip().lower() == "reset":
        reset_cooldowns()
        return await message.reply("✅ Saare cooldown hata diye.")
    await message.reply(status_text())
