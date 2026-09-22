# Maineiac-Snipe Cheat Sheet

Picking this up cold? [`HANDOFF.md`](HANDOFF.md) is the orientation doc; this file is the day-to-day reference.

Everything runs through one command.

```powershell
cd C:\dev\Maineiac-Snipe     # wherever you cloned it
.\maineiac status            # note the .\
```

**PowerShell needs the `.\` prefix.** It does not run programs from the current
folder unless you say so, so `maineiac status` fails with *"maineiac is not
recognized"* even though the file is right there. `.\maineiac status` works.
Command Prompt and the `START.bat` double-click do not need it. On macOS/Linux
it is `./maineiac.sh <command>`. All of them call `python -m bot.cli <command>`,
which also always works.

Every `maineiac ...` example below is written without the prefix for
readability — add `.\` if you are in PowerShell.

## 1. First-time setup (once)

```powershell
py -3.13 -m venv .venv          # optional but recommended; maineiac uses it automatically
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env          # paper mode, auto-entry off: the recommended starting point
cd dashboard; npm install; cd ..
maineiac doctor                 # every line should be PASS, WARN, or INFO. Fix any FAIL.
```

`maineiac` prefers `.venv` when one exists and falls back to whatever `python` is
on PATH. Without a venv, install the requirements into that Python instead.

`doctor` makes a real `getSlot` call, so `[PASS] rpc` means your key works — not
just that the host answered. Paper mode needs `RPC_URL` as much as live does:
the journal reads bonding-curve prices over it.

You do **not** need a private key, a Helius URL, or Telegram to run in paper mode.

## 2. Every day

| What you want | Command |
|---|---|
| Start everything (API, dashboard, browser) | `maineiac start` or double-click `START.bat` |
| Stop everything | `Ctrl+C` in the start window |
| Is it healthy? What is it doing? | `maineiac status` (the **Health** line is the one that matters on a long run) |
| Machine-readable liveness for a monitor | `curl -fsS http://127.0.0.1:8000/health` (exit code is non-zero once a loop stalls) |
| Preflight before starting | `maineiac doctor` |
| Base rate from the journal | `maineiac summary` (or `maineiac summary -- --hours 24`) |
| Which exit rule would have worked? | `maineiac sweep` (or `maineiac sweep -- --size 0.5 --hours 72`) |
| Does an entry feature predict anything? | `maineiac summary -- --by dev_buy` (also `socials`, `twitter`, `creator_nth`, `market_cap`, `v_sol`, `curve_pct`) |
| Fetch token socials from each launch's uri | `maineiac metadata --limit 500` (`--stats` for coverage) |
| Check the curve decoder against the chain (day one) | `maineiac verify` |
| Where is my API token? | `maineiac token` (`--show` prints it) |
| Set up Telegram alerts | `maineiac telegram` (after putting the @BotFather token in `.env`) |
| Run the tests | `maineiac test` |
| Remove synthetic sim trades | `maineiac wipe-sim` |
| Keep it running across reboots | `powershell -ExecutionPolicy Bypass -File scripts\install_task.ps1` (once) |

Dashboard: http://localhost:5173. API: http://127.0.0.1:8000 (`/status`, `/health`, `/limits`, `/risk`, `/decisions`, `/journal/summary`).

## 3. The recommended plan right now

1. Run in **paper mode with `AUTO_SNIPE=false`** for two to four weeks. The journal records every launch it sees and re-reads its price at +30s, +1m, +5m, +15m, +60m. Zero SOL at risk.
2. On day one, run `maineiac verify`. It should print `Result: OK` and a market cap close to PumpPortal's.
3. At the end, run `maineiac summary` (what fraction of launches reach 2x, fall to half, vanish) and `maineiac sweep` (which exit rules have a positive **median** trade).
4. Decide from those two tables whether to rebuild the entry around the Pump program or repurpose the stack. See `REVIEW.md` §3.1 and §3.2.

## 4. What the words mean

| Term | Meaning |
|---|---|
| **Paper mode** | Simulated fills from Jupiter quotes. Default. No key needed. |
| **Live mode** | Real transactions. Requires `PAPER_MODE=false` **and** `CONFIRM_LIVE=YES` **and** `PRIVATE_KEY`. `maineiac start` asks you to type `LIVE`. |
| **Hard limits** | `MAX_POSITION_SOL`, `MAX_TOTAL_EXPOSURE_SOL`, `MAX_DAILY_LOSS_SOL`. Checked on every buy, every source, both modes. Cannot be turned off. |
| **Risk governor** | Soft brake: after a loss streak or drawdown it cuts size and pauses auto entries for a cooldown. Manual snipes still go through the hard limits. |
| **Journal** | `decisions` (every candidate seen) + `candidate_path` (its price over the next hour) + `data/journal/events.jsonl`. |
| **Decision** | `SNIPE`, `SKIP_BELOW_GATE`, `SKIP_AUTO_OFF`, `SKIP_PAUSED`, `SKIP_COOLDOWN`, `SKIP_GOVERNOR`. `/decisions?decision=SKIP_BELOW_GATE` lists them. |
| **Position status** | `pending` (row written, not yet sent) → `sent` (broadcast, awaiting confirmation) → `open` → `closing_sent` (sell broadcast) → removed. Only `open` positions are priced and sold. |
| **STRANDED** | An open position with no price for `NO_PRICE_STRANDED_MINUTES`. Kept, flagged, Telegram-alerted. Usually a rug with no route. |
| **Reconciler** | Runs every trader tick and at startup. Finishes anything left `sent` / `closing_sent` by asking the chain what happened. |
| **Heartbeat / stale** | Each loop records a beat per pass. `GET /health` reports the age against a budget (scanner 300s, trader 60s, journal 60s) and answers 503 once one is past it. A scanner *reconnect* is not a beat: a socket that opens and then goes quiet is the failure being looked for. |
| **Watchdog** | Checks `/health` every 30s and alerts on edges only — once when a loop goes stale, once when it recovers. Telegram if configured, CRITICAL in the log either way. An alert channel that floods is one you mute. |
| **Breakdown** | `--by <field>` splits journaled outcomes into equal-count buckets of an entry feature. A feature with lift moves the median and the two exit rates monotonically across buckets; one without repeats the base rate five times. |
| **Pool** | Which launchpad a launch came from. The feed carries `pump` and `bonk`; only `pump` sends a bonding-curve key, so bonk launches are recorded but never priced and are excluded from outcome analysis. |
| **Socials** | Whether a launch's metadata document declares a twitter, telegram or website. Fetched by `maineiac metadata` from the `uri` the scanner already records; `--by socials` splits outcomes by the count. |
| **Sweep** | Replays journaled paths with curve-math fills under a grid of exit rules. Ranked by median then p10, never mean. |

## 5. FAQ

**Why does every pump.fun token score 10, and why does the bot never auto-snipe?**
By design, for now. PumpPortal's feed gives exactly one scorable signal (market cap in SOL). The old scorer awarded 30 points for "0% tax" and 30 for "LP locked" on fields the feed never sends; that was removed. Until scoring is rebuilt on journal data, `MIN_SCORE=65` is unreachable from the scanner. Manual snipes from the dashboard still work and still go through the hard limits.

**How do I know the paper run is actually still collecting?**
`maineiac status` — the **Health** line. `OK` means the scanner, trader, and journal loops all beat inside their budgets. `STALE` names the loop that stopped and how long ago. This matters because the loops are written so they cannot crash: if PumpPortal stops delivering on an open socket, or the RPC starts failing, the bot keeps running and quietly records nothing. For an unattended run, point any uptime monitor at `GET /health` — it returns 503 when stale.

**How do I keep it running for a month?**
Run `scripts\install_task.ps1` once. It registers a per-user scheduled task that starts `maineiac api` at logon and restarts it if it exits, so a reboot or a Windows update does not silently end the run. Output goes to `<data dir>\bot.log`. No dashboard and no browser — open those yourself with `maineiac dashboard`. Remove it with the same script and `-Uninstall`.

**Is the bot broken because nothing is being bought?**
No. In the recommended plan (`AUTO_SNIPE=false`) it should buy nothing. Check `maineiac status`: the "Journal 24h" line should show candidates accumulating. If it shows zero after ten minutes, see Troubleshooting.

**How do I go live safely?**
1. Run paper for weeks first. 2. Fund a **dedicated** wallet with only what you would lose in a day. 3. Set `MAX_TOTAL_EXPOSURE_SOL` and `MAX_DAILY_LOSS_SOL` to that number or lower. 4. Get a Helius or QuickNode `RPC_URL` and a free `JUPITER_API_KEY`. 5. Set `PAPER_MODE=false`, `CONFIRM_LIVE=YES`, `PRIVATE_KEY`. 6. `maineiac doctor` then `maineiac start`, type `LIVE`. 7. Do **one** manual snipe of a tiny amount and watch it go `pending → sent → open` and then sell. Every live-path test runs against fakes; this is the real test.

**Can I switch between paper and live with positions open?**
Don't. The bot refuses to sell a position in a different mode from the one it was opened in, and at startup it pauses auto-trading if it finds a mismatch. Close positions first, in their own mode.

**Where is the money-safety net if I click Snipe by accident?**
The button asks for confirmation (and says LIVE MODE when live). The amount is capped by `MAX_POSITION_SOL`, the total by `MAX_TOTAL_EXPOSURE_SOL`, and buys stop for the day at `MAX_DAILY_LOSS_SOL`.

**What does copy trading do?**
Nothing, and it's off (`COPY_TRADING_ENABLED=false`). The copier reads a field the RPC doesn't send, so it can't fire, and if it were "fixed" without a budget it would blind-buy on every swap of a watched wallet. Leave it off.

**Why do I need an API token for my own dashboard?**
Every POST/DELETE to the bot needs `Authorization: Bearer <token>` so a web page you visit can't close your positions or trigger buys. The dashboard's dev proxy injects it for you. `maineiac token` shows where it is.

**What's in `data/`?**
`maineiac.db` (positions, trades, journal, learner), `api_token`, `journal/events.jsonl`. It is gitignored. Back it up if you care about the history; delete it to start fresh.

**What do the learner and risk governor actually know?**
Only what closed trades tell them, and at current sample sizes that is mostly noise. Treat `/learning` as descriptive. Sim-replay rows are excluded unless `LEARNING_INCLUDE_SIM=true`.

**Do I need Telegram?**
No, but for an unattended run it is the difference between being told a loop stalled and finding out when you next look. Without it a stall is still logged CRITICAL and shown by `maineiac status`; with it, the watchdog messages you once when a loop goes stale and once when it recovers, plus buy/sell/stranded/digest alerts.

**How do I set up Telegram?**
Two steps are yours because they need your Telegram account, and the rest is automated:
1. Message **@BotFather**, send `/newbot`, follow the prompts, and paste the token it gives you into `.env` as `TELEGRAM_BOT_TOKEN=...`.
2. Open your new bot in Telegram and send it any message (a plain "hi"). Telegram only reveals a chat id once the chat exists.
3. Run `maineiac telegram`. It validates the token, finds your chat id, writes `TELEGRAM_CHAT_ID` to `.env`, and sends a test message.
4. Restart the bot. The startup log should say `Health watchdog started - Telegram alert on stall`.

The token is read from `.env` and never printed, so it does not end up in a terminal history or a screenshot.

**Jupiter says 429.**
You're on the keyless tier (0.5 requests/second). Get a free key at portal.jup.ag and set `JUPITER_API_KEY`. Tokens still on their bonding curve are priced from the curve account and don't hit Jupiter at all.

**How do I know the bonding-curve decoding is right?**
`maineiac verify`. It derives the curve address from a mint, compares to what PumpPortal reported, decodes the live account, and prints the market cap next to PumpPortal's. It should say `Result: OK`. This could not be checked from the review environment, so do it once.

## 6. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `maineiac` is not recognized (PowerShell) | PowerShell does not run programs from the current folder without `.\` | Use `.\maineiac <cmd>`. Still failing? You are in the wrong folder (`cd C:\dev\Maineiac-Snipe`), or Python is not on PATH — `python -m bot.cli <cmd>` works either way |
| `[FAIL] packages missing ...` | Dependencies not installed | `pip install -r requirements.txt` |
| `cannot import name 'TxOpts'` | Old code with a new `solana` package | Pull latest; requirements are pinned now |
| Dashboard shows "Disconnected" | API not running, or wrong port | `maineiac start`; check the API window; `maineiac doctor` |
| Dashboard buttons do nothing / console shows `401` | Dashboard started before the token existed | Stop the dashboard, `maineiac token` to confirm it exists, `maineiac dashboard` again |
| `415` on a POST | Request wasn't JSON | Use the dashboard, or `curl -H "Content-Type: application/json"` with the bearer token |
| `421 misdirected request` | Host header not localhost (reverse proxy, odd hostname) | Use `http://localhost:8000` or add the host to `API_ALLOWED_HOSTS` |
| No candidates in the journal after 10 min | PumpPortal WebSocket unreachable, or scanner stalled | `maineiac status` → Health line; `maineiac doctor` → `pumpportal reach`; check the API window for `[SCANNER]` lines; restart |
| Health says `STALE scanner` | Socket open but no messages, or the feed dropped | Restart the bot. If it recurs, PumpPortal is the suspect — the reconnect is automatic, a stall is not |
| Health says `STALE journal` | Path ticks are erroring — almost always the RPC | `maineiac doctor` → `rpc`. A journal that cannot read the chain records candidates with no price paths, which makes the whole run useless |
| `[FAIL] rpc ... placeholder key` | `.env` still has the `.env.example` RPC_URL | Put a real Helius/QuickNode key in `RPC_URL`. Paper mode needs it too: curve prices come from the RPC |
| `Jupiter rate limit (429)` in the log | Keyless tier | Set `JUPITER_API_KEY` |
| Health says `journal ... tick wrote nothing`, log shows `rpc HTTP 429` | The Solana RPC is throttling or its monthly quota is spent. Checkpoints missed by more than `PATH_GRACE_SECONDS` are skipped, not backfilled, so this loses data for as long as it lasts | Check the provider dashboard for quota first — a spent monthly allowance 429s everything until it resets. The logger backs off to `PATH_BACKOFF_MAX_SECONDS` (default 300s) on its own, so it will recover unattended once the limit clears |
| `blocked by hard limits: ...` | A cap did its job | Read the reason; raise the cap only if you mean it; daily loss resets at 00:00 UTC |
| `Risk governor blocked snipe` | Loss streak / drawdown cooldown | Wait out `RISK_COOLDOWN_MINUTES`, or set `RISK_GOVERNOR_ENABLED=false` (the hard limits still apply) |
| `Auto-trading PAUSED ... mode` at startup | Positions from the other mode in the DB | Switch back, close them, then switch; or delete `data/maineiac.db` if they're paper leftovers you don't need |
| A position shows `sent` or `closing_sent` for a long time | Confirmation timed out; reconciler waiting on the chain | Normal for a minute. After `RECONCILE_GIVE_UP_MINUTES` it resolves either way. Check the signature on Solscan |
| `STRANDED` alert | No price for 30 min: usually a rug with no route | Nothing to sell into. Check the mint on Solscan. Position is kept for the record |
| `CRITICAL ... differ by >1000x; refusing to act` | Entry and first price are in different units or the fill was fabricated | Do not trade it; report it. The guard exists because of the original units bug |
| `[WARN] data dir sync` | OneDrive/Dropbox is syncing your live database | Set `DATA_DIR` to a local path and restart. Syncing an open SQLite file risks conflict copies and corruption |
| `maineiac verify` prints `SUSPICIOUS_LAYOUT` or `ACCOUNT_NOT_FOUND` | Decoder offsets wrong, non-pump mint, or RPC lag | Try another recent pump.fun mint; if it persists the decoder needs fixing before trusting curve prices |
| `ModuleNotFoundError: bot` | Running from the wrong directory | `cd` to the repo root |
| `python -m bot.sweep` says no usable paths | Journal hasn't collected checkpoints yet | Run in paper mode for a while; `maineiac status` shows the 24h count |
| Tests fail after a dependency upgrade | Pins changed | Bump deliberately, run `maineiac test`, then commit |
| Windows: two extra console windows appear | Expected: API and dashboard each get a window | Use `maineiac start --one-window` to keep everything in one |

## 7. Files that matter

| File | What |
|---|---|
| `.env` | Your settings. Never commit. `.env.example` documents every knob. |
| `data/maineiac.db` | SQLite: positions, trades, journal, learner. Gitignored. |
| `data/journal/events.jsonl` | The 2am record: every candidate, buy, sell, stranded event with a `decision_id`. |
| `REVIEW.md`, `review/agents/` | The five-agent review and its action plan. |
| `README.md` → **Status** | What works, what's fixed, what's known broken. |
| `scripts/verify_curve_decode.py` | The one live check to run on day one. |
