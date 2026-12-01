import json
import os
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone

from bot import sim
from bot.config import Settings
from bot.demo import DemoProvider
from bot.engine import Engine
from bot.market import Article, Quote
from bot.notify import TelegramNotifier
from bot.sessions import Session
from bot.scorer import ClaudeScorer, LexiconScorer
from bot.store import Store
from bot.timeutil import et_hhmm, iso, parse_ts, to_et


class ImportTests(unittest.TestCase):
    def test_every_module_compiles(self):
        import importlib
        import pkgutil

        import bot

        for m in pkgutil.iter_modules(bot.__path__):
            if m.name == "market_moomoo":
                continue  # needs the optional moomoo package
            importlib.import_module(f"bot.{m.name}")

    def test_cli_demo_run_writes_continue_flag_on_time_cap(self):
        from bot import run as run_mod

        d = tempfile.mkdtemp()
        flag = f"{d}/.continue"
        self.assertEqual(run_mod.main(["--demo", "--demo-date", "2026-11-24", "--data-dir", d,
                                       "--max-runtime-min", "30", "--continue-flag", flag]), 0)
        self.assertTrue(os.path.exists(flag))


class SimTests(unittest.TestCase):
    def test_fills_are_one_cent_worse(self):
        self.assertEqual(sim.entry_fill("LONG", 100.0, 0.01), 100.01)
        self.assertEqual(sim.exit_fill("LONG", 100.0, 0.01), 99.99)
        self.assertEqual(sim.entry_fill("SHORT", 100.0, 0.01), 99.99)
        self.assertEqual(sim.exit_fill("SHORT", 100.0, 0.01), 100.01)

    def test_round_trip_at_same_price_loses_two_cents(self):
        usd, _ = sim.pnl("LONG", sim.entry_fill("LONG", 50, 0.01), sim.exit_fill("LONG", 50, 0.01), 100)
        self.assertAlmostEqual(usd, -2.0)
        usd, _ = sim.pnl("SHORT", sim.entry_fill("SHORT", 50, 0.01), sim.exit_fill("SHORT", 50, 0.01), 100)
        self.assertAlmostEqual(usd, -2.0)

    def test_short_profits_when_price_falls(self):
        usd, pct = sim.pnl("SHORT", 99.99, 95.01, 10)
        self.assertGreater(usd, 0)
        self.assertGreater(pct, 0)


class TimeTests(unittest.TestCase):
    def test_eastern_dst(self):
        self.assertEqual(et_hhmm(datetime(2026, 11, 27, 14, 30, tzinfo=timezone.utc)), "09:30")  # EST
        self.assertEqual(et_hhmm(datetime(2026, 7, 1, 13, 30, tzinfo=timezone.utc)), "09:30")   # EDT

    def test_parse_nanoseconds(self):
        self.assertEqual(parse_ts("2026-11-27T14:30:00.123456789Z").microsecond, 123456)
        self.assertEqual(to_et(parse_ts("2026-11-27T09:30:00-05:00")).hour, 9)


class LexiconTests(unittest.TestCase):
    def test_direction(self):
        q = {"X": Quote("X", 20.0, prev_close=20.0)}
        now = datetime.now(timezone.utc)
        up = LexiconScorer().score([Article("1", "X beats estimates and raises guidance", "", ["X"], now)], q)
        dn = LexiconScorer().score([Article("2", "X misses estimates, cuts outlook", "", ["X"], now)], q)
        self.assertGreater(up[0].p_up, 70)
        self.assertLess(dn[0].p_up, 30)


class _FakeMessages:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        block = types.SimpleNamespace(type="text", text=json.dumps(self.payload))
        return types.SimpleNamespace(content=[block], stop_reason="end_turn",
                                     usage=types.SimpleNamespace(input_tokens=100, output_tokens=20))


class ClaudeScorerTests(unittest.TestCase):
    def test_parses_structured_output(self):
        try:
            sc = ClaudeScorer("claude-opus-5-5")
        except Exception:
            self.skipTest("anthropic SDK not installed")
        fake = _FakeMessages({"items": [{"article_id": "a1", "symbol": "X", "p_up": 83, "impact": "high", "reason": "beat"}]})
        sc.client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=fake), messages=fake)
        q = {"X": Quote("X", 20.0, prev_close=19.0)}
        sigs = sc.score([Article("a1", "X beats", "", ["X"], datetime.now(timezone.utc))], q, {"X": "Xylo Corp."})
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].p_up, 83)
        self.assertEqual(fake.calls[0]["fallbacks"], "default")
        self.assertEqual(fake.calls[0]["output_config"]["format"]["type"], "json_schema")
        sent = json.loads(fake.calls[0]["messages"][0]["content"])
        self.assertEqual(sent[0]["tickers"][0]["company"], "Xylo Corp.")
        self.assertIn("Takeovers", fake.calls[0]["system"])

    def test_haiku_gets_no_fallbacks_param(self):
        try:
            sc = ClaudeScorer("claude-haiku-5-5")
        except Exception:
            self.skipTest("anthropic SDK not installed")
        fake = _FakeMessages({"items": []})
        sc.client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=fake), messages=fake)
        sc.score([Article("a1", "X beats", "", ["X"], datetime.now(timezone.utc))], {"X": Quote("X", 20.0)})
        self.assertNotIn("fallbacks", fake.calls[0])


class EngineNewsTests(unittest.TestCase):
    class _CountingScorer:
        model = "fake"
        name = "claude"

        def __init__(self):
            self.input_tokens = 0
            self.output_tokens = 0
            self.seen = []

        def score(self, articles, quotes, names=None, context=None):
            self.input_tokens += 100
            self.output_tokens += 10
            self.seen.append((articles, names))
            return []

    def test_tokens_accumulate_across_restarts_and_otc_is_dropped(self):
        store = Store(tempfile.mkdtemp())
        now = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)
        for _ in range(2):  # second engine = bot restarted mid-day, scorer counters start at 0 again
            sc = self._CountingScorer()
            e = Engine(Settings(), None, sc, store)
            e.day = store.load_day("2026-11-27") or e._new_day("2026-11-27", now)
            e.names = {"AAPL": "Apple Inc."}
            e.quotes = {"AAPL": Quote("AAPL", 200.0), "BIOF": Quote("BIOF", 6.0)}
            e._score([Article("1", "Apple beats", "", ["AAPL"], now)], now)
            store.save_day(e.day)
        self.assertEqual(e.day["llm"]["input_tokens"], 200)
        self.assertEqual(e.day["llm"]["output_tokens"], 20)
        self.assertEqual(sc.seen[0][1], {"AAPL": "Apple Inc."})

        class P:
            def news(self, since):
                return [Article("9", "OTC thing", "", ["BIOF"], now), Article("8", "Apple", "", ["AAPL", "BIOF"], now)]

        e.p = P()
        e.day["seen_article_ids"] = []
        kept = e._fetch_news(now)
        self.assertEqual([a.symbols for a in kept], [["AAPL"]])


def _sess(date="2026-11-27", close="16:00", end="2000"):
    return Session.from_calendar_row({"date": date, "open": "09:30", "close": close,
                                      "session_open": "0400", "session_close": end})


class SessionTests(unittest.TestCase):
    def test_session_spans_8pm_to_8pm_et(self):
        s = _sess("2026-12-01")  # EST: ET = UTC-5
        self.assertEqual(iso(s.start), "2026-12-01T01:00:00Z")  # Mon 20:00 ET
        self.assertEqual(iso(s.pre_open), "2026-12-01T09:00:00Z")
        self.assertEqual(iso(s.open), "2026-12-01T14:30:00Z")
        self.assertEqual(iso(s.end), "2026-12-02T01:00:00Z")  # Tue 20:00 ET
        self.assertEqual(s.phase(parse_ts("2026-12-01T03:00:00Z")), "overnight")
        self.assertEqual(s.phase(parse_ts("2026-12-01T12:00:00Z")), "pre-market")
        self.assertEqual(s.phase(parse_ts("2026-12-01T15:00:00Z")), "regular")
        self.assertEqual(s.phase(parse_ts("2026-12-01T22:00:00Z")), "after-hours")
        self.assertEqual(s.phase(parse_ts("2026-12-02T01:00:00Z")), "closed")

    def test_summer_time_and_half_day(self):
        s = _sess("2026-07-01")  # EDT: ET = UTC-4
        self.assertEqual(iso(s.open), "2026-07-01T13:30:00Z")
        h = _sess("2026-11-27", close="13:00", end="1700")
        self.assertTrue(h.half_day)
        self.assertEqual(iso(h.end), "2026-11-27T22:00:00Z")


class ExitRuleTests(unittest.TestCase):
    def _engine(self):
        s = Settings()
        e = Engine(s, None, LexiconScorer(), Store(tempfile.mkdtemp()))
        now = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)
        e.day = e._new_day("2026-11-27", now)
        sess = _sess()
        e.day["session"] = sess.to_dict()
        return e, now, sess

    def _pos(self, side="LONG", entry=100.01, peak=0.0):
        return {"id": "t", "symbol": "X", "side": side, "shares": 100, "entry_time": "2026-11-27T14:40:00Z",
                "entry_market_price": 100.0, "entry_price": entry, "peak_pnl_pct": peak}

    def test_stop_loss(self):
        e, now, sess = self._engine()
        e.day["positions"] = [self._pos()]
        e.quotes = {"X": Quote("X", 98.3)}
        e._manage_exits(now, sess, {})
        self.assertEqual(len(e.day["trades"]), 1)
        self.assertIn("Stop-loss", e.day["trades"][0]["exit_reason"])

    def test_breakeven_protection_never_lets_winner_become_loser(self):
        e, now, sess = self._engine()
        e.day["positions"] = [self._pos(peak=1.0)]
        e.quotes = {"X": Quote("X", 100.08)}
        e._manage_exits(now, sess, {})
        t = e.day["trades"][0]
        self.assertIn("Break-even", t["exit_reason"])
        self.assertGreaterEqual(t["pnl_usd"], 0)

    def test_holds_when_nothing_triggers(self):
        e, now, sess = self._engine()
        e.day["positions"] = [self._pos()]
        e.quotes = {"X": Quote("X", 100.3)}
        e._manage_exits(now, sess, {})
        self.assertEqual(len(e.day["positions"]), 1)

    def test_flat_before_session_end_at_8pm_et(self):
        e, now, sess = self._engine()
        e.day["positions"] = [dict(self._pos(), entry_time="2026-11-28T00:30:00Z")]
        e.quotes = {"X": Quote("X", 100.3)}
        e._manage_exits(parse_ts("2026-11-28T00:45:00Z"), sess, {})  # 19:45 ET: still open
        self.assertEqual(len(e.day["positions"]), 1)
        e._manage_exits(parse_ts("2026-11-28T00:52:00Z"), sess, {})  # 19:52 ET: 8 min left
        self.assertIn("End of session", e.day["trades"][0]["exit_reason"])


class NewDayTests(unittest.TestCase):
    def test_news_catch_up_is_capped_after_a_weekend(self):
        store = Store(tempfile.mkdtemp())
        e = Engine(Settings(), None, LexiconScorer(), store)
        friday = e._new_day("2026-11-27", parse_ts("2026-11-27T20:00:00Z"))
        friday["news_cursor"] = "2026-11-27T22:30:00Z"
        monday_start = parse_ts("2026-11-30T01:00:00Z")  # Sun 20:00 ET
        monday = e._new_day("2026-11-30", monday_start, prev=friday)
        self.assertEqual(monday["news_cursor"], "2026-11-29T19:00:00Z")  # 6 h back, not Friday
        tuesday = e._new_day("2026-12-01", parse_ts("2026-12-01T01:00:00Z"),
                             prev=dict(monday, news_cursor="2026-12-01T00:58:00Z"))
        self.assertEqual(tuesday["news_cursor"], "2026-12-01T00:58:00Z")  # back-to-back: continue exactly


class MarketTimeTests(unittest.TestCase):
    def test_news_after_market_time_is_ignored(self):
        e = Engine(Settings(), None, LexiconScorer(), Store(tempfile.mkdtemp()))
        now = parse_ts("2026-12-01T12:00:00Z")
        e.day = e._new_day("2026-12-01", now)
        e.day["signals"] = [
            {"symbol": "A", "p_up": 90, "impact": "high", "published_at": "2026-12-01T11:50:00Z", "headline": "old"},
            {"symbol": "B", "p_up": 90, "impact": "high", "published_at": "2026-12-01T12:05:00Z", "headline": "future"},
        ]
        agg = e.aggregate(now)
        self.assertIn("A", agg)
        self.assertNotIn("B", agg)  # published after market time: must not be known yet

    def test_illiquid_overnight_quote_is_skipped(self):
        e = Engine(Settings(), None, LexiconScorer(), Store(tempfile.mkdtemp()))
        sess = _sess("2026-12-01")
        now = parse_ts("2026-12-01T05:00:00Z")  # 00:00 ET overnight
        e.day = e._new_day("2026-12-01", now)
        e.day["session"] = sess.to_dict()
        e.quotes = {"A": Quote("A", 50.0, ts=parse_ts("2026-12-01T04:00:00Z"))}  # last trade 1 h ago
        for i in range(5):
            e.history["A"].append((now - timedelta(minutes=5 - i), 50.0))
        agg = {"A": {"p_up": 90.0, "n": 1, "latest": now - timedelta(minutes=2), "top": {"headline": "x"}}}
        e._consider_entries(now, sess, agg)
        self.assertEqual(e.day["positions"], [])
        self.assertIn("too illiquid", e.day["skips"][-1]["why"])


class DemoDayTest(unittest.TestCase):
    def test_full_demo_session_runs_and_grades(self):
        d = tempfile.mkdtemp()
        s = Settings()
        s.poll_seconds = 180  # 3-minute steps keep the 24 h demo session quick
        s.publish_every_min = 1e9
        # a run that hits its time cap asks for a successor and the next run resumes the same session
        sent = RecordingNotifier()
        first = Engine(s, DemoProvider("2026-11-24", seed=3), LexiconScorer(), Store(d), tag="-demo", notifier=sent)
        self.assertEqual(first.run(max_runtime_min=600), "continue")
        e = Engine(s, DemoProvider("2026-11-24", seed=3), LexiconScorer(), Store(d), tag="-demo", notifier=sent)
        e.p.now = first.p.now  # the next run starts where the first one stopped
        self.assertEqual(e.run(max_runtime_min=100_000), "done")
        day = json.loads(open(f"{d}/days/2026-11-24-demo.json", encoding="utf-8").read())
        self.assertTrue(day["finalized"])
        self.assertEqual(day["positions"], [])
        for t in day["trades"]:
            self.assertIn("exit_reason", t)
            self.assertLessEqual(parse_ts(t["exit_time"]), parse_ts(day["session"]["end"]))
            self.assertIn("call_correct_at_close", t)
        self.assertTrue(all(p["correct"] is not None for p in day["predictions"]))
        idx = json.loads(open(f"{d}/index.json", encoding="utf-8").read())
        self.assertEqual([r["date"] for r in idx["days"]], ["2026-11-24-demo"])  # one row per day, no duplicates
        # one Telegram alert per entry and one per exit, none repeated across the restart
        self.assertGreater(len(day["trades"]), 0)
        self.assertEqual(sum(m.startswith(("🟢", "🔻")) for m in sent.msgs), len(day["trades"]))
        self.assertEqual(sum(m.startswith(("✅", "❌", "➖")) for m in sent.msgs), len(day["trades"]))


class RecordingNotifier(TelegramNotifier):
    def __init__(self):
        super().__init__("t", "c")
        self.msgs = []

    def send(self, text):
        self.msgs.append(text)
        return True


class TelegramTests(unittest.TestCase):
    pos = {"symbol": "NVDA", "side": "SHORT", "shares": 70, "confidence": 81, "headline": "Chip export ban widens",
           "entry_time": "2026-12-01T14:41:00Z", "entry_market_price": 142.10, "entry_price": 142.09,
           "entry_session": "regular", "exit_time": "2026-12-01T15:30:00Z", "exit_price": 140.51,
           "exit_session": "regular", "pnl_usd": 110.6, "pnl_pct": 1.11, "held_min": 49, "exit_reason": "Trailing stop",
           "plan": {"stop_price": 144.24, "target_price": 136.4, "latest_exit_time": "2026-12-02T00:50:00Z"}}

    def test_messages_show_singapore_time_first(self):
        msg = TelegramNotifier.entry_text(self.pos)
        self.assertIn("SHORT NVDA", msg)
        self.assertIn("Tue 22:41 SGT (09:41 ET)", msg)
        self.assertIn("out by Wed 08:50 SGT (19:50 ET)", msg)
        self.assertNotIn("delayed", msg)
        out = TelegramNotifier.exit_text(self.pos, delay_min=15)
        self.assertIn("COVERED NVDA  +$110.60 (+1.11%)", out)
        self.assertIn("Tue 23:30 SGT", out)
        self.assertIn("15 min delayed", out)

    def test_send_failure_never_raises(self):
        import bot.notify as notify

        def boom(*a, **k):
            raise OSError("network down")

        orig, notify._call = notify._call, boom
        try:
            n = TelegramNotifier("t", "c")
            self.assertFalse(n.send("hi"))
            self.assertEqual(n.failures, 1)
        finally:
            notify._call = orig

    def test_from_env_needs_both_values(self):
        old = {k: os.environ.pop(k, None) for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")}
        try:
            os.environ["TELEGRAM_BOT_TOKEN"] = "x"
            self.assertIsNone(TelegramNotifier.from_env())
            os.environ["TELEGRAM_CHAT_ID"] = "1"
            self.assertIsNotNone(TelegramNotifier.from_env())
        finally:
            for k, v in old.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v


class MoomooTests(unittest.TestCase):
    def setUp(self):
        try:
            import moomoo  # noqa: F401
            import pandas  # noqa: F401
        except Exception:  # noqa: BLE001
            self.skipTest("moomoo-api not installed")

    def test_snapshot_parsing(self):
        import pandas as pd
        from moomoo import RET_OK

        from bot.market_moomoo import MoomooProvider

        class FakeQuote:
            def __init__(self):
                self.calls = []

            def get_market_snapshot(self, codes):
                self.calls.append(codes)
                return RET_OK, pd.DataFrame([{"code": "US.NVDA", "last_price": 181.5, "prev_close_price": 180.0,
                                              "open_price": 180.5, "bid_price": 181.49, "ask_price": 181.51,
                                              "volume": 1e6}])

        fq = FakeQuote()
        p = MoomooProvider("k", "s", quote_ctx=fq)
        q = p.snapshots(["NVDA"])["NVDA"]
        self.assertEqual(fq.calls[0], ["US.NVDA"])
        self.assertEqual(q.price, 181.5)
        self.assertEqual(q.source, "moomoo")
        self.assertAlmostEqual(q.change_pct, (181.5 / 180 - 1) * 100)

    def test_otc_ticker_is_dropped_and_remembered(self):
        import pandas as pd
        from moomoo import RET_ERROR, RET_OK

        from bot.market_moomoo import MoomooProvider

        class FakeQuote:
            def __init__(self):
                self.calls = []

            def get_market_snapshot(self, codes):
                self.calls.append(list(codes))
                if "US.BIOF" in codes:
                    return RET_ERROR, "US OTC market quote is not available for BIOF."
                return RET_OK, pd.DataFrame([{"code": c, "last_price": 10.0} for c in codes])

        fq = FakeQuote()
        p = MoomooProvider("k", "s", quote_ctx=fq)
        q = p.snapshots(["AAPL", "BIOF", "NVDA"])
        self.assertEqual(sorted(q), ["AAPL", "NVDA"])
        self.assertEqual(p.rejected, {"BIOF"})
        p.snapshots(["AAPL", "BIOF"])
        self.assertEqual(fq.calls[-1], ["US.AAPL"])  # BIOF no longer requested

    def test_paper_mirror_only_ever_uses_simulate(self):
        import pandas as pd
        from moomoo import RET_OK, TrdSide

        from bot.market_moomoo import MoomooPaperMirror

        class FakeTrade:
            def __init__(self):
                self.calls = []

            def place_order(self, **kw):
                self.calls.append(kw)
                return RET_OK, pd.DataFrame([{"order_id": "123"}])

        ft = FakeTrade()
        m = MoomooPaperMirror(ctx=ft)
        pos = {"symbol": "TSLA", "side": "SHORT", "shares": 10, "entry_price": 399.99, "exit_price": 390.01}
        self.assertIn("123", m.open(pos))
        m.close(pos)
        self.assertEqual([c["trd_env"] for c in ft.calls], ["SIMULATE", "SIMULATE"])
        self.assertEqual([c["trd_side"] for c in ft.calls], [TrdSide.SELL_SHORT, TrdSide.BUY_BACK])
        self.assertEqual(ft.calls[0]["code"], "US.TSLA")


if __name__ == "__main__":
    unittest.main()
