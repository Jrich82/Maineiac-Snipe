#!/usr/bin/env sh
# Maineiac-Snipe shortcut (macOS/Linux). Examples: ./maineiac.sh start | doctor | status | summary | sweep
#
# Prefers .venv if one exists: a bare python3 is usually a system install with
# none of the requirements in it, and every command then dies on an import.
cd "$(dirname "$0")" || exit 1
if [ -x ".venv/bin/python" ]; then
    exec .venv/bin/python -m bot.cli "$@"
elif [ -x ".venv/Scripts/python.exe" ]; then   # venv made on Windows, run from a POSIX shell
    exec .venv/Scripts/python.exe -m bot.cli "$@"
else
    exec python3 -m bot.cli "$@"
fi
