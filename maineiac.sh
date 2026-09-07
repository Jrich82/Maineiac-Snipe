#!/usr/bin/env sh
# Maineiac-Snipe shortcut (macOS/Linux). Examples: ./maineiac.sh start | doctor | status | summary | sweep
cd "$(dirname "$0")" && exec python3 -m bot.cli "$@"
