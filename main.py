import asyncio
import time
import re
import logging
import html
from dataclasses import dataclass
from typing import Optional

import aiohttp
from tenacity import retry, stop_after_attempt, wait_fixed

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.constants import ParseMode
from telegram.error import Forbidden
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    ContextTypes,
    PicklePersistence,
)

# ——— Configuration —————————————————————————————————————————————————————————————
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
REFERRAL_TEXT = (
    "\n\n"
    "<b>Creator: @brunowsky</b>\n"
    "🟠 <a href=\"https://trade.padre.gg/rk/brunowsky\">Padre: Instant 7x rewards</a>"
)

MAX_TRACKING_SLOTS = 2
TRACK_INTERVAL    = 10    # seconds between checks
TRACK_TIMEOUT     = 1800  # 30 minutes

SOLANA_REGEX = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
BSC_REGEX    = re.compile(r"^0x[a-fA-F0-9]{40}$")

# Shown when typing “/” in Telegram and used by /help
COMMANDS = [
    BotCommand("start", "How to use the bot"),
    BotCommand("help", "Show all commands"),
    BotCommand("track", "Track Dex payment: /track <address> (Solana or BSC)"),
    BotCommand("watching", "Show active tracking"),
    BotCommand("stop", "Stop tracking in this chat"),
    BotCommand("trackboost", "Track Boost payments: /trackboost <address>"),
    BotCommand("groups", "(Owner) List groups I’m in"),
]

# ——— Data Types —————————————————————————————————————————————————————————————
@dataclass
class TokenInfo:
    chain:      str
    address:    str
    status:     str
    payment_ts: int
    symbol:     str
    header:     Optional[str]

# ——— Chain detection ——————————————————————————————————————————————————————
def detect_chain(address: str) -> Optional[str]:
    if SOLANA_REGEX.match(address):
        return "solana"
    if BSC_REGEX.match(address):
        return "bsc"
    return None

# ——— Dexscreener Client —————————————————————————————————————————————————————
class DexscreenerClient:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
    async def get_status_and_symbol(self, chain: str, address: str):
        status_url = f"https://api.dexscreener.com/orders/v1/{chain}/{address}"
        pairs_url  = f"https://api.dexscreener.com/token-pairs/v1/{chain}/{address}"

        s_req = self.session.get(status_url)
        p_req = self.session.get(pairs_url)
        s_resp, p_resp = await asyncio.gather(s_req, p_req)

        logging.info(f"[Dex] orders {status_url} -> HTTP {s_resp.status}")

        if s_resp.status != 200:
            try:
                txt = await s_resp.text()
                logging.warning(f"[Dex] non-200 orders response body: {txt[:500]}")
            except Exception:
                logging.warning("[Dex] non-200 orders response, unable to read body")
            return None, None, None

        data = await s_resp.json()
        logging.info(f"[Dex] orders JSON for {address}: {data}")

        if isinstance(data, list) and data:
            # if multiple orders, pick the one with the latest paymentTimestamp
            order = max(data, key=lambda o: o.get("paymentTimestamp", 0))
            status = order.get("status", "not paid")
            payment_ts = order.get("paymentTimestamp", 0)
        else:
            status, payment_ts = "not paid", 0

        symbol = "Unknown"
        if p_resp.status == 200:
            pd = await p_resp.json()
            if isinstance(pd, list) and pd:
                symbol = pd[0].get("baseToken", {}).get("symbol", "Unknown")

        return status, payment_ts, symbol

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
    async def get_header(self, chain: str, address: str):
        url  = f"https://api.dexscreener.com/token-pairs/v1/{chain}/{address}"
        resp = await self.session.get(url)
        if resp.status == 200:
            data = await resp.json()
            if isinstance(data, list):
                for pair in data:
                    hdr = pair.get("info", {}).get("header")
                    if hdr:
                        return hdr
        return None

    @retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
    async def get_boosts_active(self, chain: str, address: str) -> Optional[int]:
        url = f"https://api.dexscreener.com/tokens/v1/{chain}/{address}"
        resp = await self.session.get(url)
        if resp.status != 200:
            return None
        items = await resp.json()
        if not isinstance(items, list) or not items:
            return 0
        vals = []
        for it in items:
            boosts = it.get("boosts") or {}
            vals.append(int(boosts.get("active", 0)))
        return max(vals) if vals else 0

    async def fetch_all(self, chain: str, address: str) -> TokenInfo:
        status, ts, symbol = await self.get_status_and_symbol(chain, address)
        header = None
        if status and (status.lower() in ("approved", "processing", "updated")):
            header = await self.get_header(chain, address)
        return TokenInfo(chain, address, status or "unknown", ts or 0, symbol or "Unknown", header)

# ——— Dex client lazy init ————————————————————————————————————————————————
async def ensure_dex_client(context: ContextTypes.DEFAULT_TYPE) -> DexscreenerClient:
    bot_data = context.application.bot_data
    client = bot_data.get("dex_client")
    if client is not None:
        return client

    timeout   = aiohttp.ClientTimeout(total=8, connect=3, sock_read=5)
    connector = aiohttp.TCPConnector(limit=50, ttl_dns_cache=300)
    session   = aiohttp.ClientSession(timeout=timeout, connector=connector)

    bot_data["http_session"] = session
    bot_data["dex_client"]   = DexscreenerClient(session)

    logging.info("[Dex] HTTP session and DexscreenerClient initialized lazily")
    return bot_data["dex_client"]

# ——— Helpers —————————————————————————————————————————————————————————————
def time_since(ts: int) -> str:
    if ts <= 0:
        return "Unknown"
    diff = time.time() - (ts / 1000)
    if diff < 0:
        return "Not yet paid"
    days = int(diff // 86400)
    hours = int((diff % 86400) // 3600)
    mins = int((diff % 3600) // 60)
    if days:
        return f"{days} days"
    if hours:
        return f"{hours} hours"
    if mins:
        return f"{mins} minutes"
    return f"{int(diff)} seconds"

# ——— Monotonic status helpers ————————————————————————————————————————
def status_rank(s: str) -> int:
    s = (s or "").lower()
    if s in ("approved", "updated"):
        return 2
    if s == "processing":
        return 1
    return 0

def status_from_rank(r: int) -> str:
    return "approved" if r >= 2 else ("processing" if r == 1 else "not paid")

# ——— Mentions helpers ————————————————————————————————————————————————
def format_mention(user_id: int, name: Optional[str]) -> str:
    safe = html.escape(name or f"user {user_id}")
    return f'<a href="tg://user?id={user_id}">{safe}</a>'

def mentions_line(subscribers: dict[int, str] | None) -> str:
    if not subscribers:
        return ""
    parts = [format_mention(uid, uname) for uid, uname in subscribers.items()]
    return "\n\n👤 <b>Notify:</b> " + ", ".join(parts)

def add_subscriber(tracked_entry: dict, user) -> None:
    subs: dict[int, str] = tracked_entry.setdefault("subs", {})
    uid = user.id
    uname = user.first_name or user.username or str(uid)
    if uid not in subs:
        subs[uid] = uname

# ——— Buttons ————————————————————————————————————————————————————————————————
def make_action_buttons(chain: str, address: str) -> InlineKeyboardMarkup:
    """
    Solana: keep your PHO / AXM / Padre + DexScreener.
    BSC: ONLY Photon-BNB + GMGN + DexScreener (as requested).
    """
    if chain == "solana":
        return InlineKeyboardMarkup([
            [
                InlineKeyboardButton("⚡ PHO",  url=f"https://photon-sol.tinyastro.io/en/r/@brubowsky/{address}"),
                InlineKeyboardButton("🔺 AXM",  url=f"https://axiom.trade/t/{address}/@brunowsky"),
                InlineKeyboardButton("🟠 PDR", url=f"https://trade.padre.gg/trade/solana/{address}?rk=brunowsky"),
            ],
            [
                InlineKeyboardButton("🔗 DexScreener", url=f"https://dexscreener.com/solana/{address}")
            ]
        ])
    else:  # BSC
        return InlineKeyboardMarkup([
            [
                InlineKeyboardButton("⚡ Photon", url=f"https://photon-bnb.tinyastro.io/en/r/@brunowsky/{address}"),
                InlineKeyboardButton("🧠 GMGN",   url=f"https://gmgn.ai/bsc/token/brunowsky_{address}"),
                InlineKeyboardButton("🔗 DexScreener", url=f"https://dexscreener.com/bsc/{address}"),
            ]
        ])

# ——— Cards ————————————————————————————————————————————————————————————————
def build_status_card(info: TokenInfo, title: str="Status Update") -> str:
    st = (info.status or "").lower()
    emoji, label = {
        "approved":   ("🟢", "Paid"),
        "updated":    ("🟢", "Paid"),
        "processing": ("🟡", "Processing"),
    }.get(st, ("🔴", "Not Paid"))

    sym   = html.escape(info.symbol or "Unknown")
    addr  = html.escape(info.address)
    chain = info.chain.capitalize()

    lines = [
        f"🔔 <b>{title}</b>",
        f"🌐 <b>Chain:</b> {chain}",
        "",
        f"🔹 <b>Token:</b> {sym}",
        f"{emoji} <b>Status:</b> {label}",
    ]
    if st in ("approved", "updated", "processing"):
        lines += ["", f"⏱ <b>Since:</b> {time_since(info.payment_ts)}"]
    lines += ["", "📬 <b>Address:</b>", f"<code>{addr}</code>"]
    return "\n".join(lines)

def build_boost_card(chain: str, symbol: str, address: str, active_now: int, delta: int | None, title: str) -> str:
    sym  = html.escape(symbol or "Unknown")
    addr = html.escape(address)
    lines = [
        f"⚡ <b>{title}</b>",
        f"🌐 <b>Chain:</b> {chain.capitalize()}",
        "",
        f"🔹 <b>Token:</b> {sym}",
    ]
    if delta is not None and delta > 0:
        lines.append(f"🟢 <b>New boost(s):</b> +{delta}")
    lines.append(f"🔥 <b>Active boosts:</b> {active_now}")
    lines += ["", "📬 <b>Address:</b>", f"<code>{addr}</code>"]
    return "\n".join(lines)

# ——— Group registry ————————————————————————————————————————————————————————
def register_group_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat.type in ("group", "supergroup"):
        context.application.bot_data.setdefault("group_chats", {})[chat.id] = chat.title

# ——— Handlers —————————————————————————————————————————————————————————————
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logging.error("Exception while handling update:", exc_info=context.error)

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Use /track <ADDRESS> to track Dex payment (Solana or BSC)\n"
        "Use /trackboost <ADDRESS> to track Boost payments\n"
        "Use /help to see all commands."
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = [
        "🤖 <b>Commands</b>",
        "",
        "• /start — How to use the bot",
        "• /help — Show all commands",
        "• /track &lt;address&gt; — Track Dex payment (Solana or BSC)",
        "• /watching — Show active tracking",
        "• /stop — Stop tracking in this chat",
        "• /trackboost &lt;address&gt; — Track Boost payments",
        "• /groups — (Owner) List groups I’m in",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

async def groups_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != 539312750:
        return await update.message.reply_text("❌ You are not authorized to use this command.")
    groups = context.application.bot_data.get("group_chats", {})
    text  = f"📊 I’m in <b>{len(groups)}</b> group(s)"
    if groups:
        text += "\n" + "\n".join(f"• {name}" for name in groups.values())
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)

# ——— Orders Tracking ——————————————————————————————————————————————————————
async def track_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_group_chat(update, context)
    chat_id = update.effective_chat.id
    args    = context.args
    if not args:
        return await update.message.reply_text("Please provide a token address after /track")

    address = args[0].strip()
    chain = detect_chain(address)
    if not chain:
        return await update.message.reply_text("❌ Invalid address. Provide a Solana (base58) or BSC (0x...) address.")

    client = await ensure_dex_client(context)
    info   = await client.fetch_all(chain, address)

    td_map  = context.application.bot_data.setdefault("tracked_tokens_by_chat", {})
    tracked = td_map.setdefault(chat_id, {})
    pd_map  = context.application.bot_data.setdefault("pending_tokens", {})

    cur_rank  = status_rank(info.status)
    best_rank = tracked.get(address, {}).get("best_rank", cur_rank)
    display_status = status_from_rank(max(cur_rank, best_rank))
    if display_status != info.status:
        info = TokenInfo(chain, info.address, display_status, info.payment_ts, info.symbol, info.header)

    kb = make_action_buttons(chain, address)

    if address in tracked:
        add_subscriber(tracked[address], update.effective_user)
        title   = "🔄 Already Tracking"
        caption = build_status_card(info, title=title)
        caption += mentions_line(tracked[address].get("subs")) + REFERRAL_TEXT
    else:
        title   = "Tracking Started"
        caption = build_status_card(info, title=title) + REFERRAL_TEXT

    if info.header:
        text = f'<a href="{info.header}">&#8203;</a>\n\n{caption}'
    else:
        if (info.status or "").lower() in ("approved", "updated"):
            caption += "\n\n⚠️ Paid but no banner available"
        text = caption

    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=False,
        reply_markup=kb
    )

    if address in tracked or cur_rank >= 2:
        return

    if len(tracked) >= MAX_TRACKING_SLOTS:
        pd_map[chat_id] = (chain, address)
        buttons = [
            InlineKeyboardButton(f"Replace {i+1}: {meta['symbol']}", callback_data=f"replace_{i}")
            for i,(a,meta) in enumerate(list(tracked.items())[:MAX_TRACKING_SLOTS])
        ]
        return await update.message.reply_text(
            "⚠️ Tracking slots full—choose one to replace:",
            reply_markup=InlineKeyboardMarkup([buttons])
        )

    tracked[address] = {
        "chain":       chain,
        "symbol":      info.symbol,
        "last_status": info.status,
        "best_rank":   cur_rank,
        "last_change": time.time(),
        "header":      info.header or None,
        "subs":        {}
    }
    add_subscriber(tracked[address], update.effective_user)

    job_name = f"track_{chat_id}"
    if not context.job_queue.get_jobs_by_name(job_name):
        context.job_queue.run_repeating(
            check_for_updates,
            interval=TRACK_INTERVAL,
            first=TRACK_INTERVAL,
            chat_id=chat_id,
            name=job_name
        )

async def handle_replace_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query   = update.callback_query
    await query.answer()
    register_group_chat(update, context)
    chat_id = query.message.chat_id
    pd_map  = context.application.bot_data.get("pending_tokens", {})
    td_map  = context.application.bot_data.get("tracked_tokens_by_chat", {})
    pending_entry = pd_map.get(chat_id)
    tracked = td_map.get(chat_id, {})

    if not pending_entry:
        return await query.edit_message_text("No pending token to replace.")

    idx = int(query.data.split("_")[1])
    old_addrs = list(tracked.keys())
    if idx >= len(old_addrs):
        return await query.edit_message_text("Invalid slot selection.")

    del tracked[old_addrs[idx]]

    p_chain, p_addr = pending_entry
    client = await ensure_dex_client(context)
    info   = await client.fetch_all(p_chain, p_addr)
    cur_rank = status_rank(info.status)

    tracked[p_addr] = {
        "chain":       p_chain,
        "symbol":      info.symbol,
        "last_status": info.status,
        "best_rank":   cur_rank,
        "last_change": time.time(),
        "header":      info.header or None,
        "subs":        {}
    }
    add_subscriber(tracked[p_addr], query.from_user)

    pd_map.pop(chat_id, None)

    await query.message.reply_text(f"🔄 Replaced slot {idx+1} with {info.symbol} ({p_addr})")

    caption = build_status_card(info)
    caption += mentions_line(tracked[p_addr].get("subs")) + REFERRAL_TEXT
    kb      = make_action_buttons(p_chain, p_addr)
    header  = info.header or tracked[p_addr].get("header")
    if header:
        text = f'<a href="{header}">&#8203;</a>\n\n{caption}'
    else:
        if (info.status or "").lower() in ("approved", "updated"):
            caption += "\n\n⚠️ Paid but no banner available"
        text = caption

    await context.bot.send_message(
        chat_id,
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=False,
        reply_markup=kb
    )

async def check_for_updates(context: ContextTypes.DEFAULT_TYPE) -> None:
    job     = context.job
    chat_id = job.chat_id
    td_map  = context.application.bot_data.get("tracked_tokens_by_chat", {})
    tracked = td_map.get(chat_id, {})

    if not tracked:
        try:
            await context.bot.send_message(chat_id, "✅ All slots free, tracking stopped.")
        except Forbidden:
            context.application.bot_data.get("tracked_tokens_by_chat", {}).pop(chat_id, None)
            context.application.bot_data.get("pending_tokens", {}).pop(chat_id, None)
            context.application.bot_data.get("group_chats", {}).pop(chat_id, None)
        finally:
            return job.schedule_removal()

    client = await ensure_dex_client(context)
    to_remove = []

    for addr, meta in list(tracked.items()):
        chain = meta.get("chain") or detect_chain(addr) or "solana"
        info = await client.fetch_all(chain, addr)
        if not info.status:
            continue

        if info.header:
            meta["header"] = info.header  # cache

        new_rank  = status_rank(info.status)
        best_rank = meta.get("best_rank", 0)

        if new_rank < best_rank:
            continue

        progressed   = new_rank > best_rank
        changed_text = (info.status != meta.get("last_status"))

        if progressed or changed_text:
            meta["best_rank"]   = max(best_rank, new_rank)
            meta["last_status"] = info.status
            meta["last_change"] = time.time()

            caption = build_status_card(info)
            caption += mentions_line(meta.get("subs")) + REFERRAL_TEXT
            kb      = make_action_buttons(chain, addr)
            header  = info.header or meta.get("header")
            if header:
                text = f'<a href="{header}">&#8203;</a>\n\n{caption}'
            else:
                if new_rank >= 2:
                    caption += "\n\n⚠️ Paid but no banner available"
                text = caption

            try:
                await context.bot.send_message(
                    chat_id,
                    text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=False,
                    reply_markup=kb
                )
            except Forbidden:
                logging.info(f"Bot kicked from {chat_id}, cleaning up.")
                context.application.bot_data.get("tracked_tokens_by_chat", {}).pop(chat_id, None)
                context.application.bot_data.get("pending_tokens", {}).pop(chat_id, None)
                context.application.bot_data.get("group_chats", {}).pop(chat_id, None)
                return job.schedule_removal()

            if new_rank >= 2:
                to_remove.append(addr)

        elif time.time() - meta.get("last_change", time.time()) > TRACK_TIMEOUT:
            try:
                await context.bot.send_message(
                    chat_id,
                    f"⏰ Stopped tracking {meta['symbol']} ({addr}) — no change for 30 min"
                )
            except Forbidden:
                logging.info(f"Bot kicked from {chat_id} during timeout notice, cleaning up.")
                context.application.bot_data.get("tracked_tokens_by_chat", {}).pop(chat_id, None)
                context.application.bot_data.get("pending_tokens", {}).pop(chat_id, None)
                context.application.bot_data.get("group_chats", {}).pop(chat_id, None)
                return job.schedule_removal()
            to_remove.append(addr)

    for addr in to_remove:
        tracked.pop(addr, None)

    if not tracked:
        try:
            await context.bot.send_message(chat_id, "✅ All slots free, tracking stopped.")
        except Forbidden:
            logging.info(f"Bot kicked from {chat_id}, cleaning up.")
            context.application.bot_data.get("tracked_tokens_by_chat", {}).pop(chat_id, None)
            context.application.bot_data.get("pending_tokens", {}).pop(chat_id, None)
            context.application.bot_data.get("group_chats", {}).pop(chat_id, None)
        finally:
            return job.schedule_removal()

# ——— Boosts Tracking ———————————————————————————————————————————————————————
async def trackboost_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_group_chat(update, context)
    chat_id = update.effective_chat.id
    args    = context.args
    if not args:
        return await update.message.reply_text("Please provide a token address after /trackboost")

    address = args[0].strip()
    chain = detect_chain(address)
    if not chain:
        return await update.message.reply_text("❌ Invalid address. Provide a Solana (base58) or BSC (0x...) address")

    client = await ensure_dex_client(context)
    info   = await client.fetch_all(chain, address)
    active = await client.get_boosts_active(chain, address)
    if active is None:
        active = 0

    bm_all = context.application.bot_data.setdefault("tracked_boosts_by_chat", {})
    boosts = bm_all.setdefault(chat_id, {})

    already = address in boosts
    title   = "🔄 Already Tracking Boosts" if already else "Boost Tracking Started"
    caption = build_boost_card(chain, info.symbol, address, active_now=int(active), delta=None, title=title) + REFERRAL_TEXT
    kb      = make_action_buttons(chain, address)

    if info.header:
        text = f'<a href="{info.header}">&#8203;</a>\n\n{caption}'
    else:
        text = caption

    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=False,
        reply_markup=kb
    )

    if already:
        return

    boosts[address] = {
        "chain":       chain,
        "symbol":      info.symbol,
        "last_active": int(active),
        "last_change": time.time()
    }

    job_name = f"track_boosts_{chat_id}"
    if not context.job_queue.get_jobs_by_name(job_name):
        context.job_queue.run_repeating(
            check_for_boost_updates,
            interval=TRACK_INTERVAL,
            first=TRACK_INTERVAL,
            chat_id=chat_id,
            name=job_name
        )

async def check_for_boost_updates(context: ContextTypes.DEFAULT_TYPE) -> None:
    job     = context.job
    chat_id = job.chat_id
    bm_all  = context.application.bot_data.get("tracked_boosts_by_chat", {})
    boosts  = bm_all.get(chat_id, {})

    if not boosts:
        try:
            await context.bot.send_message(chat_id, "✅ All boost slots free, tracking stopped.")
        except Forbidden:
            context.application.bot_data.get("tracked_boosts_by_chat", {}).pop(chat_id, None)
            context.application.bot_data.get("group_chats", {}).pop(chat_id, None)
        finally:
            return job.schedule_removal()

    client = await ensure_dex_client(context)

    for addr, meta in list(boosts.items()):
        chain = meta.get("chain") or detect_chain(addr) or "solana"
        current = await client.get_boosts_active(chain, addr)
        if current is None:
            current = meta.get("last_active", 0)

        current = int(current)
        last    = int(meta.get("last_active", 0))

        if current > last:
            delta   = current - last
            symbol  = meta.get("symbol", addr)
            card    = build_boost_card(chain, symbol, addr, active_now=current, delta=delta, title="Boost Payment Detected") + REFERRAL_TEXT
            kb      = make_action_buttons(chain, addr)
            header  = await client.get_header(chain, addr)

            if header:
                text = f'<a href="{header}">&#8203;</a>\n\n{card}'
            else:
                text = card

            try:
                await context.bot.send_message(
                    chat_id,
                    text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=False,
                    reply_markup=kb
                )
            except Forbidden:
                logging.info(f"Bot kicked from {chat_id} (boosts). Cleaning up.")
                context.application.bot_data.get("tracked_boosts_by_chat", {}).pop(chat_id, None)
                context.application.bot_data.get("group_chats", {}).pop(chat_id, None)
                return job.schedule_removal()

            meta["last_active"] = current
            meta["last_change"] = time.time()

        elif time.time() - meta.get("last_change", time.time()) > TRACK_TIMEOUT:
            try:
                await context.bot.send_message(
                    chat_id,
                    f"⏰ Stopped boost tracking {meta.get('symbol', addr)} ({addr}) — no new payments for 30 min"
                )
            except Forbidden:
                logging.info(f"Bot kicked from {chat_id} (boosts timeout). Cleaning up.")
            boosts.pop(addr, None)

    if not boosts:
        try:
            await context.bot.send_message(chat_id, "✅ All boost slots free, tracking stopped.")
        except Forbidden:
            logging.info(f"Bot kicked from {chat_id} (boosts stop).")
            context.application.bot_data.get("tracked_boosts_by_chat", {}).pop(chat_id, None)
            context.application.bot_data.get("group_chats", {}).pop(chat_id, None)
        finally:
            return job.schedule_removal()

# ——— Watching (orders) ——————————————————————————————————————————————————————
async def watching(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_group_chat(update, context)
    chat_id = update.effective_chat.id
    td_map  = context.application.bot_data.get("tracked_tokens_by_chat", {})
    tracked = td_map.get(chat_id, {})

    if not tracked:
        return await update.message.reply_text(
            "📋 <b>No active tracking</b>",
            parse_mode=ParseMode.HTML
        )

    await update.message.reply_text(
        f"📋 <b>Currently Tracking {len(tracked)} token(s)</b>",
        parse_mode=ParseMode.HTML
    )
    client = await ensure_dex_client(context)

    for addr, meta in tracked.items():
        chain = meta.get("chain") or detect_chain(addr) or "solana"
        info = await client.fetch_all(chain, addr)
        cur_rank  = status_rank(info.status)
        best_rank = meta.get("best_rank", cur_rank)
        display_status = status_from_rank(max(cur_rank, best_rank))
        if display_status != info.status:
            info = TokenInfo(chain, info.address, display_status, info.payment_ts, info.symbol, info.header)

        caption = build_status_card(info, title="Currently Tracking")
        caption += mentions_line(meta.get("subs")) + REFERRAL_TEXT
        kb      = make_action_buttons(chain, addr)
        header  = info.header or meta.get("header")
        if header:
            text = f'<a href="{header}">&#8203;</a>\n\n{caption}'
        else:
            if status_rank(info.status) >= 2:
                caption += "\n\n⚠️ Paid but no banner available"
            text = caption

        await update.message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=False,
            reply_markup=kb
        )

# ——— Stop (orders) ———————————————————————————————————————————————————————————
async def stop_tracking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_group_chat(update, context)
    chat_id = update.effective_chat.id
    td_map  = context.application.bot_data.get("tracked_tokens_by_chat", {})
    tracked = td_map.pop(chat_id, {})
    await update.message.reply_text(f"🛑 Stopped tracking {len(tracked)} token(s).")
    job_name = f"track_{chat_id}"
    for job in context.job_queue.get_jobs_by_name(job_name):
        job.schedule_removal()

# ——— Group presence ——————————————————————————————————————————————————————————
async def handle_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat  = update.my_chat_member.chat
    title = chat.title
    cid   = chat.id
    context.application.bot_data.setdefault("group_chats", {})[cid] = title
    logging.info(f"Group update: {title} ({cid})")

# ——— Startup ————————————————————————————————————————————————————————————————
async def on_startup(context: ContextTypes.DEFAULT_TYPE) -> None:
    # Ensure HTTP session and Dex client exist
    await ensure_dex_client(context)

    # publish commands so typing "/" shows the list
    await context.bot.set_my_commands(COMMANDS)

    # restore orders jobs
    td_map = context.application.bot_data.get("tracked_tokens_by_chat", {})
    for cid, tracked in td_map.items():
        if tracked:
            name = f"track_{cid}"
            if not context.job_queue.get_jobs_by_name(name):
                context.job_queue.run_repeating(
                    check_for_updates,
                    interval=TRACK_INTERVAL,
                    first=TRACK_INTERVAL,
                    chat_id=int(cid),
                    name=name
                )

    # restore boosts jobs
    bm_all = context.application.bot_data.get("tracked_boosts_by_chat", {})
    for cid, boosts in bm_all.items():
        if boosts:
            name = f"track_boosts_{cid}"
            if not context.job_queue.get_jobs_by_name(name):
                context.job_queue.run_repeating(
                    check_for_boost_updates,
                    interval=TRACK_INTERVAL,
                    first=TRACK_INTERVAL,
                    chat_id=int(cid),
                    name=name
                )

    groups = context.application.bot_data.get("group_chats", {})
    logging.info(f"Startup complete: in {len(groups)} group(s)")

def main() -> None:
    persistence = PicklePersistence(filepath="bot_data.pickle")
    app = ApplicationBuilder() \
        .token("YOUR_TELEGRAM_BOT_TOKEN_HERE") \
        .persistence(persistence) \
        .build()

    app.add_error_handler(error_handler)
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("groups", groups_command))

    # orders
    app.add_handler(CommandHandler("track", track_command))
    app.add_handler(CommandHandler("watching", watching))
    app.add_handler(CommandHandler("stop", stop_tracking))

    # boosts
    app.add_handler(CommandHandler("trackboost", trackboost_command))

    app.add_handler(CallbackQueryHandler(handle_replace_callback, pattern=r"^replace_"))
    app.add_handler(ChatMemberHandler(handle_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))

    app.job_queue.run_once(on_startup, 1)
    app.run_polling()

if __name__ == "__main__":
    main()
