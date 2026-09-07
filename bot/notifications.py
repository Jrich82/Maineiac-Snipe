"""
notifications.py — Telegram Notification System

Sends real-time alerts to your Telegram chat when important things happen:
  - New snipe executed (bought a token)
  - Take profit or stop loss hit (sold a token)
  - High-score token spotted (even if not auto-sniped)
  - Periodic learning digests (see bot/digest.py)

Setup:
  1. Message @BotFather on Telegram and create a bot
  2. Copy the bot token to TELEGRAM_BOT_TOKEN in your .env
  3. Message your bot, then get your chat ID from https://api.telegram.org/bot<TOKEN>/getUpdates
  4. Copy the chat ID to TELEGRAM_CHAT_ID in your .env
"""

import html
import httpx
from bot.config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID


def _esc(v) -> str:
    """Escape deployer-controlled text (token names, symbols, reasons) for parse_mode=HTML."""
    return html.escape(str(v if v is not None else ""), quote=True)

# Telegram Bot API base URL
TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"


def telegram_configured() -> bool:
    """True when both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set."""
    return bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)


async def send_telegram(message: str) -> bool:
    """
    Send a message to your Telegram chat.
    Returns True on success. Silently fails if Telegram is not configured.
    """
    if not telegram_configured():
        return False  # Telegram not set up — skip silently

    url = TELEGRAM_API.format(token=TELEGRAM_BOT_TOKEN)
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                print(f"[TELEGRAM] Failed to send: {resp.status_code}")
                return False
            return True
    except Exception as e:
        # Don't crash the bot if Telegram is down
        print(f"[TELEGRAM] Send error: {e}")
        return False


# ── Pre-built notification templates ───────────────────────

async def notify_snipe(position: dict):
    """Alert when a new token is sniped (bought)."""
    symbol = _esc(position.get("symbol", "???"))
    sol = position.get("amount_sol", 0)
    score = position.get("score", 0)
    address = _esc(position.get("address", ""))

    msg = (
        f"⚡ <b>SNIPED: {symbol}</b>\n"
        f"💰 Amount: {sol} SOL\n"
        f"📊 Score: {score}/100\n"
        f"📍 <code>{address}</code>\n"
        f"🔗 <a href='https://solscan.io/token/{address}'>Solscan</a>"
    )
    await send_telegram(msg)


async def notify_sell(position: dict, reason: str):
    """Alert when a position is sold (TP, SL, or manual)."""
    symbol = _esc(position.get("symbol", "???"))
    pnl_pct = position.get("pnl_pct", 0)
    pnl_sol = position.get("amount_sol", 0) * (pnl_pct / 100)
    won = pnl_pct > 0

    # Pick emoji based on reason
    reason_emoji = {"TP": "🎯", "SL": "🛑", "MANUAL": "👤"}.get(reason, "📤")
    pnl_emoji = "🟢" if won else "🔴"

    msg = (
        f"{reason_emoji} <b>SOLD: {symbol}</b> ({reason})\n"
        f"{pnl_emoji} PnL: {pnl_pct:+.1f}% ({pnl_sol:+.3f} SOL)\n"
        f"{'✅ Win!' if won else '❌ Loss'}"
    )
    await send_telegram(msg)


async def notify_high_score_token(token: dict):
    """Alert when a very high-scoring token is spotted (score >= 85)."""
    symbol = _esc(token.get("symbol", "???"))
    score = token.get("score", 0)
    mc_sol = token.get("market_cap_sol")
    mc = token.get("market_cap") or 0
    address = _esc(token.get("address", ""))
    reasons = [_esc(r) for r in (token.get("score_reasons") or [])]

    msg = (
        f"🔥 <b>HIGH SCORE TOKEN: {symbol}</b>\n"
        f"📊 Score: {score}/100\n"
        + (f"💵 MC: {float(mc_sol):.1f} SOL\n" if mc_sol else f"💵 MC: ${mc:,.0f}\n") +
        f"📋 {', '.join(reasons[:4])}\n"
        f"📍 <code>{address}</code>\n"
        f"🔗 <a href='https://solscan.io/token/{address}'>Solscan</a>"
    )
    await send_telegram(msg)


async def notify_bot_started():
    """Alert when the bot starts up."""
    await send_telegram("🚀 <b>Maineiac Snipe bot started!</b>\nScanning for tokens...")


async def notify_bot_stopped():
    """Alert when the bot shuts down."""
    await send_telegram("⏹ <b>Maineiac Snipe bot stopped.</b>")
