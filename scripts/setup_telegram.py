"""
setup_telegram.py — finish Telegram setup without pasting secrets anywhere.

Telegram alerts need two values. Only one of them is yours to fetch by hand:

  TELEGRAM_BOT_TOKEN   created by @BotFather, in Telegram. Nobody else can do
                       this for you. Put it in .env yourself.
  TELEGRAM_CHAT_ID     just a number Telegram already knows. This script asks
                       for it and writes it to .env for you.

So: create the bot, paste the token into .env, send your bot any message, then
run this. The token is read from .env and never printed, never logged, and
never has to be pasted into a chat window or a terminal history.

What it does:
  1. Reads TELEGRAM_BOT_TOKEN from .env.
  2. getMe          — is the token valid? Prints the bot's @username only.
  3. getUpdates     — finds the chat that has messaged the bot.
  4. Writes TELEGRAM_CHAT_ID into .env (replacing any existing line).
  5. Sends a test message so you know the whole path works.

Run:
  python scripts/setup_telegram.py
  python scripts/setup_telegram.py --chat-id 123456789   (skip discovery)
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ENV_PATH = ROOT / ".env"
API = "https://api.telegram.org/bot{token}/{method}"

PLACEHOLDER = re.compile(r"your|here|xxx|<", re.I)


def read_env_value(key: str) -> str:
    if not ENV_PATH.exists():
        return ""
    for line in ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(rf"\s*{key}\s*=\s*(.*)", line)
        if m:
            return m.group(1).strip().strip("\"'")
    return ""


def write_env_value(key: str, value: str) -> None:
    """Set key=value in .env, replacing an existing line or appending."""
    lines = ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines() if ENV_PATH.exists() else []
    out, replaced = [], False
    for line in lines:
        if re.match(rf"\s*{key}\s*=", line):
            out.append(f"{key}={value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chat-id", default="", help="skip discovery and use this chat id")
    args = ap.parse_args()

    import httpx

    token = read_env_value("TELEGRAM_BOT_TOKEN")
    if not token:
        print("TELEGRAM_BOT_TOKEN is not set in .env.\n"
              "  1. In Telegram, message @BotFather and send /newbot\n"
              "  2. Put the token it gives you in .env as TELEGRAM_BOT_TOKEN=...\n"
              "  3. Send your new bot any message\n"
              "  4. Run this again")
        return 1
    if PLACEHOLDER.search(token):
        print("TELEGRAM_BOT_TOKEN still looks like a placeholder. Put the real token from @BotFather in .env.")
        return 1

    # 1. Is the token real? Only the username is printed.
    try:
        r = httpx.get(API.format(token=token, method="getMe"), timeout=15)
    except Exception as e:
        print(f"Could not reach Telegram: {type(e).__name__}: {e}")
        return 1
    if r.status_code == 401:
        print("Telegram rejected the token (401). Check it was copied whole, or /revoke and reissue in @BotFather.")
        return 1
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if not body.get("ok"):
        print(f"getMe failed: {str(body)[:200]}")
        return 1
    username = body["result"].get("username", "?")
    print(f"Token OK - bot is @{username}")

    # 2. Which chat should alerts go to?
    chat_id = args.chat_id.strip()
    if not chat_id:
        r = httpx.get(API.format(token=token, method="getUpdates"), timeout=15)
        updates = (r.json() or {}).get("result") or []
        chats = {}
        for u in updates:
            msg = u.get("message") or u.get("channel_post") or {}
            chat = msg.get("chat") or {}
            if chat.get("id") is not None:
                label = chat.get("username") or chat.get("title") or chat.get("first_name") or "?"
                chats[str(chat["id"])] = label
        if not chats:
            print(f"\nNo messages found yet. Open Telegram, find @{username}, send it any message\n"
                  f"(a plain \"hi\" is enough), then run this again.\n"
                  f"Telegram only reveals a chat id after the chat exists.")
            return 1
        if len(chats) > 1:
            print("\nMore than one chat has messaged this bot. Re-run with the one you want:")
            for cid, label in chats.items():
                print(f"  --chat-id {cid}    ({label})")
            return 1
        chat_id, label = next(iter(chats.items()))
        print(f"Found chat {chat_id} ({label})")

    # 3. Persist and prove it works end to end.
    write_env_value("TELEGRAM_CHAT_ID", chat_id)
    print(f"Wrote TELEGRAM_CHAT_ID={chat_id} to {ENV_PATH}")

    r = httpx.post(API.format(token=token, method="sendMessage"),
                   json={"chat_id": chat_id, "parse_mode": "HTML",
                         "text": "✅ <b>Maineiac Snipe</b>\nTelegram alerts are working. "
                                 "You will get a message if a loop stalls, and one when it recovers."},
                   timeout=15)
    if not (r.json() or {}).get("ok"):
        print(f"Test message failed: {r.text[:200]}")
        return 1

    print("Test message sent - check Telegram.\n"
          "Restart the bot so it picks this up:\n"
          "  Stop-ScheduledTask -TaskName MaineiacSnipe   (then kill the python process)\n"
          "  Start-ScheduledTask -TaskName MaineiacSnipe\n"
          "The startup log should then say: Health watchdog started - Telegram alert on stall")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
