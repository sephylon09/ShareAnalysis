"""Telegram alerts for simulated buys and sells.

Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (GitHub secrets, or .env on a PC). Without them nothing is sent.

  python -m bot.notify          # setup helper: finds your chat id, then sends a test message
"""
from __future__ import annotations

import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from .timeutil import et_hhmm, parse_ts, sgt_str

log = logging.getLogger(__name__)
API = "https://api.telegram.org/bot{token}/{method}"

PHASES = {"overnight": "overnight session", "pre-market": "pre-market", "regular": "regular hours",
          "after-hours": "after-hours"}


def _when(iso_ts: str) -> str:
    t = parse_ts(iso_ts)
    return f"{sgt_str(t)} ({et_hhmm(t)} ET)"


def _call(token: str, method: str, params: dict | None = None, timeout: float = 10) -> dict:
    data = urllib.parse.urlencode(params).encode() if params else None
    req = urllib.request.Request(API.format(token=token, method=method), data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str):
        self.token, self.chat_id = token, chat_id
        self.failures = 0

    @classmethod
    def from_env(cls) -> "TelegramNotifier | None":
        token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(), os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        return cls(token, chat) if token and chat else None

    def send(self, text: str) -> bool:
        """Never raises: an alert failing must not stop the simulation."""
        if self.failures >= 20:  # clearly misconfigured: stop trying for this run
            return False
        try:
            _call(self.token, "sendMessage", {"chat_id": self.chat_id, "text": text,
                                              "disable_web_page_preview": "true"})
            return True
        except Exception as e:  # noqa: BLE001
            self.failures += 1
            # the token is part of the URL: log only the error type/code, never the URL
            code = getattr(e, "code", "")
            log.warning("Telegram alert not sent (%s %s)", type(e).__name__, code)
            return False

    # ------------------------------------------------------------------ messages
    @staticmethod
    def entry_text(pos: dict, delay_min: int = 0) -> str:
        long = pos["side"] == "LONG"
        plan = pos.get("plan", {})
        lines = [
            f"{'🟢 BUY' if long else '🔻 SHORT'} {pos['symbol']}  ({pos['confidence']}% {'rise' if long else 'fall'} call)",
            f"{pos['shares']} sh @ ${pos['entry_price']:.2f}  (market ${pos['entry_market_price']:.2f} "
            f"{'+' if long else '−'} $0.01)",
            f"Time: {_when(pos['entry_time'])} · {PHASES.get(pos.get('entry_session'), pos.get('entry_session', ''))}",
            f"Plan: stop ${plan.get('stop_price', 0):.2f} · target ${plan.get('target_price', 0):.2f} · "
            f"out by {_when(plan['latest_exit_time']) if plan.get('latest_exit_time') else '?'}",
            f"News: {pos.get('headline', '')}",
        ]
        if delay_min:
            lines.append(f"(Prices are {delay_min} min delayed in this session, so this alert arrives ~{delay_min} min "
                         f"after the trade time.)")
        lines.append("Simulation only, no real money.")
        return "\n".join(lines)

    @staticmethod
    def exit_text(pos: dict, delay_min: int = 0) -> str:
        long = pos["side"] == "LONG"
        usd, pct = pos["pnl_usd"], pos["pnl_pct"]
        icon = "✅" if usd > 0 else "❌" if usd < 0 else "➖"
        lines = [
            f"{icon} {'SOLD' if long else 'COVERED'} {pos['symbol']}  {'+' if usd >= 0 else '−'}${abs(usd):,.2f} "
            f"({pct:+.2f}%)",
            f"{pos['shares']} sh @ ${pos['exit_price']:.2f}  (in @ ${pos['entry_price']:.2f}, held "
            f"{round(pos.get('held_min', 0))} min)",
            f"Time: {_when(pos['exit_time'])} · {PHASES.get(pos.get('exit_session'), pos.get('exit_session', ''))}",
            f"Why: {pos.get('exit_reason', '')}",
        ]
        if delay_min:
            lines.append(f"(Prices are {delay_min} min delayed in this session, so this alert arrives ~{delay_min} min "
                         f"after the trade time.)")
        return "\n".join(lines)


def main() -> int:
    from .config import load_dotenv

    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    load_dotenv()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("Put TELEGRAM_BOT_TOKEN=... (from @BotFather) in .env first.")
        return 1
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not chat:
        try:
            upd = _call(token, "getUpdates").get("result", [])
        except urllib.error.HTTPError as e:
            print(f"Telegram rejected the token (HTTP {e.code}). Check TELEGRAM_BOT_TOKEN.")
            return 1
        chats = {}
        for u in upd:
            c = (u.get("message") or u.get("channel_post") or {}).get("chat") or {}
            if c.get("id"):
                chats[c["id"]] = c.get("username") or c.get("title") or c.get("first_name") or ""
        if not chats:
            print("No messages found. Open your bot in Telegram, press Start (or send it any message), "
                  "then run this again.")
            return 1
        for cid, who in chats.items():
            print(f"TELEGRAM_CHAT_ID={cid}    ({who})")
        print("Add that value to .env and as a GitHub secret, then run this again to send a test message.")
        return 0
    ok = TelegramNotifier(token, chat).send("✅ ShareAnalysis bot connected. You'll get a message for every "
                                            "simulated buy, short, sell and cover.")
    print("Test message sent - check Telegram." if ok else "Sending failed - check the token and chat id.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
