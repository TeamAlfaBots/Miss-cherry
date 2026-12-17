# ╔══════════════════════════════════════════╗
# ║   Miss Cherry - API Provider (LLM)       ║
# ║   multi base URL + model + multi keys    ║
# ╚══════════════════════════════════════════╝
#
# chatbot.py sirf is file se API leta hai:
#       from core.apiprovider import call_llm, has_providers, ...
#
# KAISE SET KARNA HAI
# ───────────────────
# 1) Neeche PROVIDERS me har API ka  base_url  aur  model  likho
#    aur  "env"  me us env variable ka naam jisme keys rakhi hain.
#
# 2) Render > Environment (ya .env) me keys comma se alag karke daalo:
#
#       DEEPSEEK_API_KEY=key1,key2,key3
#       GROQ_API_KEYS=gsk_aaa,gsk_bbb
#
#    Ek hi key ho to bas  DEEPSEEK_API_KEY=key1  likho.
#
# KAISE CHALTA HAI
# ────────────────
# Upar se neeche, har provider ki keys ek-ek karke try hoti hain.
# Key limit hit (429) / quota khatam / galat (401, 403) / timeout / 5xx de to wo
# kuch der "cooldown" me jati hai aur bot turant agli key / agle provider par chala
# jata hai. Cooldown khatam hone par wo key wapas try hoti hai.
# Saari keys fail hon to chatbot dataset ke jawab par chala jata hai.
#
# Ek hi key par 2 model fallback chahiye? Same "env" ke saath 2 entries likho,
# alag "model" ke saath.
#
# Owner command (chatbot.py me):  /llmstatus   aur   /llmstatus reset

import asyncio
import html
import json
import os
import re
import time

import aiohttp

from core.logger import logger

# ══════════════════════════════════════════════
#  ✏️  EDIT THIS PART
# ══════════════════════════════════════════════
#   name      : sirf dikhane ke liye (/llmstatus me)
#   base_url  : API ka base url  (aakhir me /chat/completions mat likho)
#   model     : us base_url par jo model chalta hai uska exact naam
#   env       : env variable ka naam jisme  key1,key2,key3  rakhi hain
PROVIDERS = [
    {
        "name": "sandbase",
        "base_url": "https://api.sandbase.ai/v1",
        "model": "deepseek/deepseek-v4.1-flash:free",
        "env": "DEEPSEEK_API_KEY",
    },
    {
        "name": "bansos",
        "base_url": "https://bansos.gratis/v1",
        "model": "deepseek-v4.1-flash-1017",
        "env": "BANSOS_API_KEYS",
    },
    # Isi bansos key par doosra model (sirf tab kaam aayega jab upar wala model band ho / khaali jawab de;
    # key ki 20 RPM limit dono me common hai). Pehle test karke hi khol-na:
    # {
    #     "name": "bansos-alt",
    #     "base_url": "https://bansos.gratis/v1",
    #     "model": "gemini-4-carbon",
    #     "env": "BANSOS_API_KEYS",
    # },
    # {
    #     "name": "groq",
    #     "base_url": "https://api.groq.com/openai/v1",
    #     "model": "apna-model-yahan",
    #     "env": "GROQ_API_KEYS",
    # },
    # {
    #     "name": "openrouter",
    #     "base_url": "https://openrouter.ai/api/v1",
    #     "model": "apna-model-yahan",
    #     "env": "OPENROUTER_API_KEYS",
    # },
]

# "fallback"    -> hamesha upar se shuru; fail hone par agla (default)
# "round_robin" -> keys baari-baari use hoti hain (load barabar baantne ke liye)
# Env se bhi badal sakte ho:  API_MODE=round_robin
MODE = os.getenv("API_MODE", "fallback").strip().lower()

TIMEOUT = 20          # seconds per key before moving to the next
MAX_TOKENS = 150      # reply length limit

# ══════════════════════════════════════════════
#  Providers (built once at start)
# ══════════════════════════════════════════════
_PLACEHOLDER = re.compile(r"(?i)paste|your[_-]?key|^key\d*$|^xxx+$|changeme")


def _split_keys(raw: str) -> list:
    keys = []
    for k in re.split(r"[,;\s]+", raw or ""):
        k = k.strip().strip("\"'")
        if k and not _PLACEHOLDER.search(k):
            keys.append(k)
    return keys


class _Provider:
    """One (base_url, model, key) combination + its health."""
    __slots__ = ("name", "env", "base_url", "key", "model",
                 "until", "ok", "fail", "last_err")

    def __init__(self, name, env, base_url, key, model):
        self.name, self.env, self.model = name, env, model
        self.base_url, self.key = base_url.rstrip("/"), key
        self.until = 0.0            # time.monotonic() until which it is on cooldown
        self.ok = self.fail = 0
        self.last_err = ""

    @property
    def label(self) -> str:
        return f"{self.name} …{self.key[-4:]}"


def _build() -> list:
    out, seen = [], set()
    for n, e in enumerate(PROVIDERS, 1):
        if not isinstance(e, dict):
            continue
        name = str(e.get("name") or f"provider{n}")
        base = str(e.get("base_url") or "").strip()
        model = str(e.get("model") or "").strip()
        env = str(e.get("env") or "").strip()
        if not (base and model and env):
            logger.warning(f"apiprovider: '{name}' skipped (base_url, model, env teeno chahiye)")
            continue
        keys = _split_keys(os.getenv(env, ""))
        if not keys:
            logger.info(f"apiprovider: '{name}' skipped — env {env} khaali hai")
            continue
        for i, k in enumerate(keys, 1):
            sig = (base.rstrip("/"), model, k)
            if sig in seen:
                continue
            seen.add(sig)
            out.append(_Provider(f"{name}#{i}" if len(keys) > 1 else name, env, base, k, model))
    return out


_providers: list = _build()
_rr = 0
_session: aiohttp.ClientSession = None
logger.info(f"apiprovider: {len(_providers)} key(s) ready, mode={MODE}")


def has_providers() -> bool:
    return bool(_providers)


# ══════════════════════════════════════════════
#  Errors + cooldown rules
# ══════════════════════════════════════════════
class _ProviderError(Exception):
    """One key failed. `cooldown` = seconds before we try it again."""
    def __init__(self, short: str, cooldown: int, detail: str = ""):
        super().__init__(short)
        self.short, self.cooldown, self.detail = short, cooldown, detail


class AllProvidersFailed(RuntimeError):
    """Every key failed (or all are cooling down)."""


def _classify(status: int, body: str, retry_after) -> _ProviderError:
    low = (body or "").lower()
    detail = (body or "")[:150]
    if status == 429:
        quota = any(w in low for w in ("quota", "daily", "insufficient", "credit", "balance", "billing"))
        try:
            wait = int(float(retry_after))
        except (TypeError, ValueError):
            wait = 0
        cd = max(wait, 1800 if quota else 60)
        return _ProviderError("limit hit (429)" + (" quota" if quota else ""), min(cd, 6 * 3600), detail)
    if status == 402:
        return _ProviderError("quota/payment (402)", 3600, detail)
    if status in (401, 403):
        return _ProviderError(f"key rejected ({status})", 3600, detail)
    if status in (404, 410):
        return _ProviderError(f"model/url not found ({status})", 3600, detail)
    if status >= 500 or status in (408, 409, 425):
        return _ProviderError(f"server error ({status})", 30, detail)
    return _ProviderError(f"HTTP {status}", 20, detail)          # other 4xx (e.g. 400)


# ══════════════════════════════════════════════
#  The call
# ══════════════════════════════════════════════
async def _call_one(p: _Provider, system: str, history: list,
                    max_tokens=None, temperature=None) -> str:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession()
    payload = {
        "model": p.model,
        "messages": [{"role": "system", "content": system}] + history,
        "max_tokens": max_tokens or MAX_TOKENS,
        "temperature": 0.9 if temperature is None else temperature,
    }
    if "gpt-oss" in p.model.lower():
        # gpt-oss "thinks" first and the thinking counts against the token limit: with a
        # tiny limit the visible answer comes back EMPTY. Low effort + a bigger budget.
        payload.pop("max_tokens")
        payload["max_completion_tokens"] = 800
        payload["reasoning_effort"] = "low"
    headers = {"Authorization": f"Bearer {p.key}", "Content-Type": "application/json"}
    try:
        async with _session.post(
            f"{p.base_url}/chat/completions", json=payload, headers=headers,
            timeout=aiohttp.ClientTimeout(total=TIMEOUT),
        ) as resp:
            status = resp.status
            body = await resp.text()
            retry_after = resp.headers.get("Retry-After")
    except asyncio.TimeoutError:
        raise _ProviderError("timeout", 30)
    except aiohttp.ClientError as e:
        raise _ProviderError(f"network ({type(e).__name__})", 30)
    if status != 200:
        raise _classify(status, body, retry_after)
    try:
        text = json.loads(body)["choices"][0]["message"]["content"]
    except Exception:
        raise _ProviderError("bad response", 30, body[:150])
    if not (text or "").strip():
        raise _ProviderError("empty reply", 30)
    return text


async def call_llm(system: str, history: list, max_tokens: int = None, temperature: float = None) -> str:
    """
    Send `system` + `history` ([{role, content}, ...]) to the first working key.
    Raises AllProvidersFailed when nothing worked.
    """
    global _rr
    now = time.monotonic()
    live = [p for p in _providers if p.until <= now]
    if not live:
        if not _providers:
            raise AllProvidersFailed("koi API key set nahi hai")
        soon = min(p.until for p in _providers) - now
        raise AllProvidersFailed(f"saari keys cooldown me hain (sabse jaldi {int(max(soon, 0))}s me)")
    if MODE == "round_robin" and len(live) > 1:
        k = _rr % len(live)
        _rr += 1
        live = live[k:] + live[:k]

    errors = []
    for i, p in enumerate(live):
        try:
            text = await _call_one(p, system, history, max_tokens, temperature)
        except _ProviderError as e:
            p.fail += 1
            p.until = time.monotonic() + e.cooldown
            p.last_err = e.short + (f" — {e.detail}" if e.detail else "")
            errors.append(f"{p.name}: {e.short}")
            more = "agli key try kar raha hoon" if i < len(live) - 1 else "koi aur key nahi bachi"
            logger.warning(f"apiprovider: {p.label} failed ({p.last_err}) "
                           f"-> cooldown {e.cooldown}s, {more}")
            continue
        p.ok += 1
        return text
    raise AllProvidersFailed("; ".join(errors))


# ══════════════════════════════════════════════
#  Status helpers (used by /llmstatus)
# ══════════════════════════════════════════════
def reset_cooldowns():
    for p in _providers:
        p.until = 0.0


def status_text() -> str:
    """HTML text with every key's state (keys are masked)."""
    if not _providers:
        return ("❌ Koi API key set nahi hai.\n"
                "<code>core/apiprovider.py</code> me provider likho aur env me "
                "<code>KEY=key1,key2</code> daalo.")
    now = time.monotonic()
    lines = [f"🤖 <b>API providers</b> (mode: <code>{html.escape(MODE)}</code>)"]
    for i, p in enumerate(_providers, 1):
        state = f"⏳ cooldown {int(p.until - now)}s" if p.until > now else "✅ ready"
        host = p.base_url.split("//")[-1].split("/")[0]
        line = (f"{i}. <b>{html.escape(p.label)}</b> — {state}\n"
                f"    <code>{html.escape(host)}</code> · <code>{html.escape(p.model)}</code>\n"
                f"    env <code>{html.escape(p.env)}</code> · ✔{p.ok} ✖{p.fail}")
        if p.last_err and p.until > now:
            line += f"\n    ⚠️ {html.escape(p.last_err[:110])}"
        lines.append(line)
    return "\n".join(lines)
    
