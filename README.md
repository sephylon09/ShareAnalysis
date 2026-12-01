# News Sim Desk

An app that runs on its own around the clock on US trading days. It reads US stock news in real time, predicts
whether each stock will **rise or fall** (as a 1-99 % chance), and paper-trades the strongest calls (long or short)
in every session: overnight, pre-market, regular hours and after-hours. Every buy and sell decision uses only the
news and prices known at that moment. At the end of each session (20:00 ET), every call and trade is checked against
the session-end price.

**No real money is used. This is a simulation for learning, not investment advice.**

```
 GitHub Actions (free, runs Sun 20:00 to Fri 20:00 ET)     GitHub Pages (free)
 ┌─────────────────────────────────────────────┐         ┌──────────────────────┐
 │ every 60 s:                                  │  push   │ docs/index.html      │
 │  Alpaca news ─► Claude / keyword scorer      │ ──────► │ reads data branch    │
 │  Alpaca prices ─► picks ─► paper entries/exits│ `data`  │ auto-refreshes 60 s  │
 │ 20:00 ET: grade every call vs session end    │ branch  └──────────────────────┘
 └─────────────────────────────────────────────┘
```

## What you get on the dashboard

- **Hot picks**: stocks with a strong news call right now, e.g. `NVDA ▲ RISE 78%`, with the headline and the reasoning.
- **Simulated trades**: for each trade, when it bought (or shorted) and at what price, why, the exit plan set at entry,
  when and why it sold (or covered), the P&L, and a price chart with buy and sell markers.
- **Result at session end**: whether the call was right, whether the trade made money, and how our exit compares
  with holding until the session end.
- **Prediction log**: every strong call graded right ✔ or wrong ✘ against the session-end price, plus overall accuracy.
- **History**: P&L, win rate and accuracy for every day.
- Times are shown in ET and in **your local time**.

## Trading hours

Each trading day is one session from **20:00 ET the evening before to 20:00 ET** (17:00 on half days). Monday's
session starts Sunday 20:00 ET, so the bot trades from Sunday evening to Friday evening. Holidays and half days
come from Alpaca's exchange calendar.

| Phase (ET) | Prices used (free Alpaca plan) | Timing |
|---|---|---|
| Overnight 20:00-04:00 | Alpaca "overnight" feed | live |
| Pre-market 04:00-09:30 | SIP feed, **15 min delayed** | simulation runs 15 min behind |
| Regular 09:30-16:00 | IEX feed | live |
| After-hours 16:00-20:00 | SIP feed, **15 min delayed** | simulation runs 15 min behind |

Real-time pre-market and after-hours prices need a paid data plan. Instead, during those hours the bot runs
15 minutes behind the clock: at 07:15 it acts as if it were 07:00, uses only news published by 07:00 and fills at
the 07:00 price. Nothing from the future leaks in. When switching from a live phase to a delayed one (04:00 and
16:00), the bot pauses for 15 minutes so its clock never goes backwards.

Overnight markets are thin: a stock may not trade for half an hour while its bid/ask quotes stay current. When the
last trade is more than 5 minutes older than the quotes, the bot uses the bid/ask midpoint as the price, and it
won't enter a stock with no trade or quote in the last 20 minutes.

## Trading rules (all in `bot/config.py`, each can be changed with an env variable)

| | Rule |
|---|---|
| Fill price | buy = last price **+ $0.01**, sell = last price **− $0.01** (a short is the reverse) |
| Size | $10,000 per trade, at most 5 open trades and 12 trades a session, one trade per stock per session |
| Enter | combined news chance ≥ 70 % RISE (long) or FALL (short); the news is ≤ 45 min old; the price is not moving against the news over the last 5 min; the stock has not already moved > 15 % today; spread ≤ 1 %; price ≥ $5; a trade or quote in the last 20 min; no entries in the first 5 min of the session or of the regular open, or in the last 30 min of the session |
| Exit (checked every minute) | stop-loss −1.5 % · **break-even lock**: once a trade is up +0.8 %, it sells if the gain falls back to about zero, so a winner doesn't turn into a loser · trailing stop 0.7 % below the peak once up +1.5 % · take-profit +4 % · new news flips the call · stalled for 2 h with a small gain · always flat 10 min before the 20:00 ET session end (half days included) |

No rule can promise a trade without a loss. The stop-loss limits the damage, and the break-even lock stops a
trade that was already winning from ending as a loss.

## Setup (about 15 minutes, all free except the optional Claude key)

### 1. Get the API keys

| Key | Needed? | Where | Cost |
|---|---|---|---|
| **Alpaca** `ALPACA_KEY_ID` + `ALPACA_SECRET_KEY` | **required**: live prices, the news feed, the market clock (handles holidays and half days) | sign up at alpaca.markets → *Paper Trading* account → *API Keys* → Generate | free |
| **Anthropic** `ANTHROPIC_API_KEY` | optional but strongly recommended: Claude reads each headline in context | console.anthropic.com → API Keys | pay per use (below) |

Without an Anthropic key the bot uses a free keyword model. It works, but it is much weaker. For example, it
can't tell whether news is already priced in.

**Claude cost estimate**: roughly 500-2,000 articles a day (including overnight news), sent 10 per request.
With the default model `claude-haiku-5-5` this is at most about **$0.12 per trading day**. For deeper analysis,
set the repository variable `CLAUDE_MODEL` to `claude-opus-5-5` (several dollars a day at this volume).
`LLM_MAX_ARTICLES_PER_DAY` (default 2,000) caps the spend. Articles past the cap use the keyword model.

### 2. Put the code on GitHub

1. Create a **public** repository on github.com. GitHub Actions is free with no minute limit for public repos.
   A private repo gets only 2,000 free minutes a month, and the bot needs about 8,000.
2. Upload this folder. You can drag and drop the files on the repo page, or use git:
   ```
   git init && git add . && git commit -m "news sim bot"
   git branch -M main && git remote add origin https://github.com/<you>/<repo>.git && git push -u origin main
   ```
   Make sure `.github/workflows/trader.yml` is uploaded. Folders starting with `.` are easy to miss.

### 3. Add the secrets

Repo → **Settings → Secrets and variables → Actions**:
- *Secrets*: `ALPACA_KEY_ID`, `ALPACA_SECRET_KEY`, and optionally `ANTHROPIC_API_KEY`
- *Variables* (optional): `CLAUDE_MODEL` (default `claude-haiku-5-5`; e.g. `claude-opus-5-5`)

### 4. Turn on the dashboard

Repo → **Settings → Pages** → Source: *Deploy from a branch* → Branch `main`, folder **`/docs`** → Save.
The dashboard is at `https://<you>.github.io/<repo>/`.

### 5. Test it

Repo → **Actions → news-sim-bot → Run workflow**, set `demo` = `true`. This runs a simulated day in about
1 minute and publishes it, so you can check the whole pipeline and dashboard before the market opens.
(The demo day is labelled `-demo`.)

After that it runs by itself every weekday. It wakes about 90 min before the open to analyse overnight news,
trades during the session, and grades everything at the close. Results appear on the dashboard within about
5 minutes, because GitHub caches the data files.

## Optional: Telegram alerts for every buy and sell

The bot can message you on Telegram whenever it opens (buy / short) or closes (sell / cover) a simulated trade:
symbol, shares, fill price, time in Singapore time (ET in brackets), the plan, the news, and the P&L on exit.
In pre-market and after-hours the simulation runs 15 minutes behind, so those alerts arrive about 15 minutes after
the trade time they show.

1. In Telegram, open **@BotFather**, send `/newbot`, pick a name. It replies with a **bot token**.
2. Open your new bot in Telegram and press **Start** (a bot can only message people who have started it).
3. On your PC put `TELEGRAM_BOT_TOKEN=<the token>` in `.env`, then run `python -m bot.notify`.
   It prints your `TELEGRAM_CHAT_ID`. Add that to `.env` too and run `python -m bot.notify` again: you should get a
   test message.
4. On GitHub add both as repository secrets: `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. The next run picks them up
   (the run log says `Telegram alerts: on`).

Leave the secrets out and the bot runs as before without alerts. A failed alert never stops the simulation.

## Optional: desktop copy with moomoo prices (currently switched off)

> The desktop copy is turned off; only the GitHub copy runs. Its Windows scheduled task was written for regular
> market hours (10 h a day). Re-installing it as is would not cover the 24-hour sessions.

A second copy can run on your Windows PC at the same time as the cloud copy. It uses **moomoo real-time prices**
through moomoo OpenD. News, the market clock and the hot-stock list still come from Alpaca, using the same keys.
It saves to `data-moomoo/` and publishes to the `data-moomoo` branch. On the dashboard, pick
**Desktop · moomoo prices** at the top. The **Cloud vs desktop** table compares the two day by day.

1. **Install and log in to moomoo OpenD.** Download it from moomoo's OpenAPI page, log in with your moomoo account,
   and complete the API questionnaire on first login. Leave it running on the default port `11111`.
   Your moomoo login stays inside OpenD. The bot never sees it.
2. **Install the Python packages** (from the project folder):
   ```powershell
   python -m venv .venv
   .venv\Scripts\pip install -r requirements-desktop.txt
   ```
   `pycryptodome` is pinned to 3.20.0 because Windows Smart App Control blocks the newest build's native file.
3. **Add your keys:** copy `.env.example` to `.env` and fill in the Alpaca and Anthropic keys.
   `.env` is git-ignored.
4. **Try one run by hand:**
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\run-desktop.ps1
   ```
   The log is in `logs\desktop-YYYYMMDD.log`. When the market is closed, it logs "Market closed" and exits.
5. **Make it automatic:**
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\install-desktop-task.ps1
   ```
   This registers the Windows task `NewsSimDesk-moomoo`. It runs on US trading days, every 30 min for 10 h from
   12:00 UTC (20:00 in Singapore), and wakes the PC from sleep. When the bot starts, it opens a minimized window
   titled **News Sim Desk bot** in the taskbar, showing its live log. Closing that window stops the bot for the
   day. Set `DESKTOP_WINDOW` in `.env` to `Normal` to make the window pop up, or `Hidden` to hide it. Remove the task
   with `Unregister-ScheduledTask -TaskName NewsSimDesk-moomoo`.

   Resource use: about 170 MB of RAM and under 1% of one CPU core, only while the US market is open (plus about 90 min
   of pre-market). Outside those hours the bot isn't running at all. OpenD itself uses about 200 MB while it's open.

Options in `.env`:
- `MOOMOO_PAPER_MIRROR=1` also places each simulated entry and exit as a market order in your moomoo **paper**
  account, so you can watch it in the moomoo app. The code always sends orders to moomoo's SIMULATE environment
  and cannot trade real money. Paper fills follow moomoo's own rules, so they can differ slightly from the
  ±$0.01 simulation.
- `MOOMOO_SECURITY_FIRM` is your moomoo broker entity (`FUTUSG` for Singapore).
- `PUBLISH_DESKTOP=0` keeps desktop results only on your PC.

If OpenD stops responding, the desktop copy uses Alpaca prices for that minute and keeps going.
Your PC must stay on, or at least able to wake from sleep, during US market hours.

## Run it on your own PC instead

```powershell
python -m bot.run --demo --data-dir demo-data            # offline demo, no keys
python -m http.server 8765                                # then open http://localhost:8765/docs/?data=../demo-data/
```
For a live run, set the environment variables and run `python -m bot.run`. Results go to `data/`, which you can
view at `http://localhost:8765/docs/`.

## Files

| Path | What it does |
|---|---|
| `bot/market.py` | Alpaca client: clock, news, real-time IEX snapshots, most-active and movers screener |
| `bot/market_moomoo.py` | moomoo price source and the optional paper-account mirror (desktop copy) |
| `scripts/` | desktop run script and the Windows scheduled-task installer |
| `bot/scorer.py` | Claude scorer (structured JSON output) and the keyword fallback |
| `bot/engine.py` | the loop: picks, entry rules, exit rules, end-of-session grading |
| `bot/sessions.py` | 20:00-to-20:00 ET sessions and their phases (overnight, pre-market, regular, after-hours) |
| `bot/sim.py` | fill and P&L math with the ±$0.01 rule |
| `bot/notify.py` | optional Telegram alerts, and `python -m bot.notify` to find your chat id |
| `bot/demo.py` | synthetic market for offline testing |
| `docs/index.html` | dashboard (single file, no build step) |
| `.github/workflows/trader.yml` | the scheduler |
| `tests/test_bot.py` | unit tests: `python -m unittest tests.test_bot` |

## Known limits

- Alpaca's free plan: regular hours come from the IEX exchange (real time, but only part of the market's volume);
  overnight comes from a live overnight venue feed; pre-market and after-hours use 15-minute-delayed SIP data, so
  the simulation runs 15 minutes behind in those hours. Overnight and extended-hours markets are much thinner than
  regular hours, with wider spreads; the ±$0.01 fill rule is most optimistic there.
- The bot now runs on GitHub Actions almost continuously on weekdays. Public repos get unlimited free minutes, but
  GitHub's terms expect Actions to be used for the repository's own build/test work, and very heavy, service-like
  use could get the workflow disabled. If that happens, the same code runs unchanged on any always-on machine.
- GitHub's scheduler can start a run 5-15 minutes late. The bot catches up on any news it missed, but it can only
  trade at the prices it sees after it starts.
- The workflow fires every 30 min. When a run is already going, the next one waits, and older waiting runs show
  as *cancelled* in the Actions tab. This is expected.
