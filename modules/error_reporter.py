# ╔══════════════════════════════════════════╗
# ║    Miss Cherry - Global Error Reporter   ║
# ╚══════════════════════════════════════════╝
#
# Any exception that crashes a handler (the red "Unexpected exception raised
# in MessageHandler" lines in the logs) is also sent to LOG_GROUP_ID — or, if
# that is not set, to the first owner's DM.
#
#   • same error is reported once per 2 minutes (no spam)
#   • max 6 reports per minute
#   • /testerror (owner only) raises a test error so you can check it works

import asyncio
import html
import logging
import time
import traceback

from pyrogram import Client, filters

from core.config import cfg
from core.filters import owner_filter
from core.logger import logger

DEDUP_SECS = 120
MAX_PER_MIN = 6

_client = None
_recent: dict = {}
_window: list = []


def _allow(sig) -> bool:
    now = time.monotonic()
    if now - _recent.get(sig, -1e9) < DEDUP_SECS:
        return False
    _window[:] = [t for t in _window if now - t < 60]
    if len(_window) >= MAX_PER_MIN:
        return False
    if len(_recent) > 500:
        _recent.clear()
    _recent[sig] = now
    _window.append(now)
    return True


def _build(title: str, exc_info):
    etype, value, tb = exc_info
    tb_text = "".join(traceback.format_exception(etype, value, tb))
    frames = traceback.extract_tb(tb)
    where = f"{frames[-1].filename.split('/')[-1]}:{frames[-1].lineno}" if frames else ""
    sig = (etype.__name__, str(value)[:80], where)
    head = f"{etype.__name__}: {value}"[:300]
    text = (
        "🚨 <b>Bot Error</b>\n"
        f"<b>{html.escape(title)}</b>\n"
        f"<code>{html.escape(head)}</code>\n"
        + (f"📍 <code>{html.escape(where)}</code>\n" if where else "")
        + f"\n<pre>{html.escape(tb_text[-2200:])}</pre>"
    )
    return sig, text[:3900]


async def _deliver(text: str):
    if _client is None:
        return
    targets = [cfg.LOG_GROUP_ID] if cfg.LOG_GROUP_ID else list(cfg.OWNER_ID[:1])
    for target in targets:
        try:
            await _client.send_message(target, text)
        except Exception as e:
            logger.warning(f"error_reporter: could not send report: {e!r}")


def _schedule(title: str, exc_info):
    try:
        sig, text = _build(title, exc_info)
        if not _allow(sig):
            return
        asyncio.get_running_loop().create_task(_deliver(text))
    except Exception:
        pass            # the reporter must never raise


class _TelegramHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.ERROR)

    def emit(self, record: logging.LogRecord):
        if record.exc_info and record.exc_info[0]:
            first_line = (record.getMessage().strip().splitlines() or ["error"])[0]
            _schedule(first_line[:150], record.exc_info)


def _install():
    lg = logging.getLogger("pyrogram.dispatcher")
    if not any(isinstance(h, _TelegramHandler) for h in lg.handlers):
        lg.addHandler(_TelegramHandler())
    try:                                    # errors in background tasks too
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()

        def _loop_handler(lp, ctx):
            exc = ctx.get("exception")
            if exc is not None:
                _schedule(ctx.get("message", "asyncio error"), (type(exc), exc, exc.__traceback__))
            if previous:
                previous(lp, ctx)
            else:
                lp.default_exception_handler(ctx)

        loop.set_exception_handler(_loop_handler)
    except RuntimeError:
        pass


_install()


# Grab the client from the first update (runs before every other handler).
@Client.on_message(filters.all, group=-6)
async def _grab_client_msg(client: Client, message):
    global _client
    _client = client


@Client.on_callback_query(group=-6)
async def _grab_client_cb(client: Client, query):
    global _client
    _client = client


@Client.on_message(filters.command("testerror") & filters.private & owner_filter)
async def cmd_testerror(client: Client, message):
    raise RuntimeError("Test error from /testerror — reporter is working ✅")
