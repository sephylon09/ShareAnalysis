"""The trading-simulation engine: news -> signals -> picks -> paper entries/exits -> end-of-day grading."""
from __future__ import annotations

import logging
from collections import defaultdict, deque
from datetime import datetime, timedelta

from . import sim
from .config import Settings
from .market import Article, Quote
from .scorer import IMPACT_WEIGHT, LexiconScorer, Signal
from .sessions import FEED_LABELS, Session
from .store import Store
from .timeutil import et_hhmm, iso, minutes_between, parse_ts

log = logging.getLogger(__name__)


def call_of(p_up: float) -> str:
    return "RISE" if p_up >= 50 else "FALL"


def confidence_of(p_up: float) -> int:
    """Chance (50-99) of the predicted direction."""
    return int(round(max(p_up, 100 - p_up)))


class Engine:
    def __init__(self, settings: Settings, provider, scorer, store: Store, tag: str = "", mirror=None,
                 notifier=None):
        self.tag = tag  # "-demo" keeps demo days separate from live days
        self.mirror = mirror  # optional: copies entries/exits into a broker PAPER account
        self.notifier = notifier  # optional: Telegram alert on every entry/exit
        self.s = settings
        self.p = provider
        self.scorer = scorer
        self.keyword_scorer = LexiconScorer()
        self.store = store
        self.day: dict | None = None
        self.names: dict[str, str] = {}  # symbol -> company name for US-listed stocks ({} = unknown, don't filter)
        self.history: dict[str, deque] = defaultdict(lambda: deque(maxlen=60))  # sym -> (time, price)
        self.hot: dict[str, str] = {}
        self.hot_refreshed: datetime | None = None
        self.last_publish: datetime | None = None
        self.quotes: dict[str, Quote] = {}

    # ================================================================== lifecycle
    GRACE = timedelta(minutes=20)  # after a session ends, delayed prices still need ~15 min to catch up

    def _is_finalized(self, sess: Session) -> bool:
        if self.day and self.day["date"] == sess.date:
            return bool(self.day.get("finalized"))
        d = self.store.load_day(sess.date + self.tag)
        return bool(d and d.get("finalized"))

    def run(self, max_runtime_min: float | None = None) -> str:
        """Loop until there's no session to work on (weekend / holiday) or the runtime cap is reached.

        Returns "continue" when it stopped only because of the runtime cap (the caller should start the next run
        right away), or "done" when there's nothing to do for hours.

        In 15-min-delayed phases the whole simulation runs 15 minutes behind the wall clock ("market time"):
        every decision uses only news and prices known at that market time, and fills at that time's price.
        """
        max_runtime_min = max_runtime_min or self.s.max_runtime_min
        started = self.p.wall_now()
        last_now: datetime | None = None
        while True:
            wall = self.p.wall_now()
            if minutes_between(started, wall) >= max_runtime_min:
                log.info("Max runtime reached; saving and handing over to the next run.")
                if self.day:
                    self.save()
                self.publish(force=True)
                return "continue"
            sessions = self.p.sessions(wall)
            active = next((s for s in sessions if s.start <= wall < s.end + self.GRACE and not self._is_finalized(s)),
                          None)
            if active is None:
                nxt = next((s for s in sessions if s.start > wall), None)
                left = timedelta(minutes=max_runtime_min - minutes_between(started, wall))
                if nxt and nxt.start - wall <= min(left, timedelta(hours=5)):
                    # next session starts within this run's time: wait for it here
                    self.store.write_latest({"status": "closed", "updated_at": iso(wall), "next_start": iso(nxt.start),
                                             "day": self.store.latest_day()})
                    self.publish()
                    self.p.sleep(min(self.s.poll_seconds * 5, max(1.0, (nxt.start - wall).total_seconds())))
                    continue
                log.info("No trading session now; next starts %s. Nothing to do.", iso(nxt.start) if nxt else "?")
                self.store.write_latest({"status": "closed", "updated_at": iso(wall),
                                         "next_start": iso(nxt.start) if nxt else None, "day": self.store.latest_day()})
                self.publish(force=True)
                return "done"
            phase = active.phase(wall)
            feed, delay = self.p.price_mode(phase if phase != "closed" else "after-hours")
            now = wall - timedelta(minutes=delay)
            if now >= active.end:
                self._ensure_day(active, now)
                self.finalize(now)
                self.publish(force=True)
                log.info("Session %s finished and graded.", active.date)
                continue
            if now < active.start or (last_now and now <= last_now):
                # switching to a delayed feed moves market time back 15 min: wait until it passes where we were
                self.p.sleep(self.s.poll_seconds)
                continue
            self._ensure_day(active, now)
            self.cycle(now, active, feed, delay)
            last_now = now
            self.p.sleep(self.s.poll_seconds)

    def _ensure_day(self, sess: Session, now: datetime) -> None:
        if self.day is None or self.day["date"] != sess.date:
            prev = self.day
            self.day = self.store.load_day(sess.date + self.tag) or self._new_day(sess.date, now, prev)
        self.day["session"] = sess.to_dict()

    def _new_day(self, today: str, now: datetime, prev: dict | None = None) -> dict:
        if prev is None:
            latest = self.store.latest_day()
            prev = self.store.load_day(latest) if latest and latest != today + self.tag else None
        # continue reading news where the previous session stopped, and carry its last 3 h of signals over
        # ...but never further back than 6 h (after a weekend or a gap, older news has no trading value and would
        # only use up the day's Claude budget)
        oldest = now - timedelta(hours=6)
        cursor = prev["news_cursor"] if prev and prev.get("news_cursor") else iso(oldest)
        if parse_ts(cursor) < oldest:
            cursor = iso(oldest)
        carry = [sg for sg in (prev or {}).get("signals", [])
                 if parse_ts(sg["published_at"]) >= now - timedelta(hours=3)]
        return {
            "id": today + self.tag,
            "date": today,
            "demo": bool(self.tag),
            "price_source": getattr(self.p, "name", "unknown"),
            "created_at": iso(now),
            "session": {},
            "status": "overnight",
            "scorer": getattr(self.scorer, "name", "keywords") if not hasattr(self.scorer, "model")
                      else f"claude ({self.scorer.model})",
            "rules": self._rules_dict(),
            "news_cursor": cursor,
            "seen_article_ids": list((prev or {}).get("seen_article_ids", []))[-1500:],
            "signals": carry,
            "predictions": [],
            "picks": [],
            "positions": [],
            "trades": [],
            "skips": [],
            "price_paths": {},
            "last_prices": {},
            "llm": {"articles_scored": 0, "input_tokens": 0, "output_tokens": 0},
            "finalized": False,
            "summary": {},
        }

    def _rules_dict(self) -> dict:
        s = self.s
        return {
            "position_usd": s.position_usd, "slippage": s.slippage, "entry_confidence": s.entry_conf,
            "stop_loss_pct": s.stop_loss_pct, "breakeven_trigger_pct": s.breakeven_trigger_pct,
            "trail_trigger_pct": s.trail_trigger_pct, "trail_pct": s.trail_pct, "take_profit_pct": s.take_profit_pct,
            "force_exit_before_close_min": s.force_exit_before_close_min,
            "no_entry_before_close_min": s.no_entry_before_close_min, "fresh_news_min": s.fresh_news_min,
            "max_open_positions": s.max_open_positions, "max_trades_per_day": s.max_trades_per_day,
        }

    # ================================================================== one loop
    def cycle(self, now: datetime, sess: Session, feed: str, delay: int = 0) -> None:
        """One minute of simulation at market time `now` (= wall clock minus `delay` minutes)."""
        d = self.day
        d["status"] = sess.phase(now)
        d["price_feed"] = FEED_LABELS.get(feed, feed)
        d["delay_min"] = delay
        self.feed_label = d["price_feed"]
        if hasattr(self.p, "company_names"):
            self.names = self.p.company_names()
        self._refresh_hot(now)
        articles = self._fetch_news(now)
        tracked = set(self.s.watchlist) | set(self.hot) | {p["symbol"] for p in d["positions"]}
        tracked |= {sig["symbol"] for sig in d["signals"][-300:]}
        news_syms = {s for a in articles for s in a.symbols}
        self.quotes = self.p.snapshots(sorted(tracked | news_syms), feed)
        for sym, q in self.quotes.items():
            self.history[sym].append((now, q.price))
            d["last_prices"][sym] = [iso(now), q.price]
        self._score(articles, now, sess)
        agg = self.aggregate(now)
        self._update_predictions(now, agg)
        self._manage_exits(now, sess, agg)
        self._consider_entries(now, sess, agg)
        self._record_paths(now)
        self._update_picks(now, agg)
        d["updated_at"] = iso(now)
        d["wall_updated_at"] = iso(self.p.wall_now())
        self.save()
        self.publish()

    # ------------------------------------------------------------------ inputs
    def _refresh_hot(self, now: datetime) -> None:
        if self.hot_refreshed and minutes_between(self.hot_refreshed, now) < 5:
            return
        hot = {}
        for h in self.p.hot_symbols(20):
            hot.setdefault(h.symbol, h.reason)
        self.hot = hot
        self.hot_refreshed = now

    def _fetch_news(self, now: datetime) -> list[Article]:
        d = self.day
        since = parse_ts(d["news_cursor"]) - timedelta(minutes=2)
        seen = set(d["seen_article_ids"])
        fresh = [a for a in self.p.news(since) if a.id not in seen and a.created_at <= now]
        if fresh:
            d["news_cursor"] = iso(max(a.created_at for a in fresh))
            d["seen_article_ids"].extend(a.id for a in fresh)
            d["seen_article_ids"] = d["seen_article_ids"][-3000:]
        # keep the articles worth analysing: few tickers, or tickers we care about
        focus = set(self.s.watchlist) | set(self.hot) | {p["symbol"] for p in d["positions"]}
        keep = []
        for a in fresh:
            syms = a.symbols if len(a.symbols) <= self.s.max_symbols_per_article else [s for s in a.symbols if s in focus]
            if self.names:  # only stocks listed on a US exchange (drops OTC / foreign tickers)
                syms = [s for s in syms if s in self.names]
            if syms and a.headline:
                a.symbols = syms
                keep.append(a)
        return keep

    def _score(self, articles: list[Article], now: datetime, sess: Session | None = None) -> None:
        d = self.day
        tradable = {s: q for s, q in self.quotes.items() if q.price >= self.s.min_price}
        articles = [a for a in articles if any(s in tradable for s in a.symbols)]
        if not articles:
            return
        budget_left = self.s.llm_max_articles_per_day - d["llm"]["articles_scored"]
        use_llm = articles[: max(0, budget_left)] if hasattr(self.scorer, "model") else []
        rest = articles[len(use_llm):] if use_llm else articles
        sigs: list[Signal] = []
        if use_llm:
            in0 = getattr(self.scorer, "input_tokens", 0)
            out0 = getattr(self.scorer, "output_tokens", 0)
            ctx = None
            if sess is not None:
                ctx = {"time_et": et_hhmm(now), "session_phase": sess.phase(now),
                       "session_end_et": et_hhmm(sess.end), "trading_day": sess.date}
            sigs += self.scorer.score(use_llm, tradable, self.names, ctx)
            d["llm"]["articles_scored"] += len(use_llm)
            # add this cycle's usage, so the day's total survives restarts
            d["llm"]["input_tokens"] += getattr(self.scorer, "input_tokens", 0) - in0
            d["llm"]["output_tokens"] += getattr(self.scorer, "output_tokens", 0) - out0
        if rest:
            sigs += self.keyword_scorer.score(rest, tradable, self.names)
        for sg in sigs:
            row = sg.to_dict()
            row["scored_at"] = iso(now)
            d["signals"].append(row)
        log.info("Scored %d articles -> %d signals", len(articles), len(sigs))

    # ------------------------------------------------------------------ aggregation
    def aggregate(self, now: datetime) -> dict[str, dict]:
        """Combine all of today's signals per symbol, recent + high-impact news weighing most."""
        by_sym: dict[str, list[dict]] = defaultdict(list)
        for sg in self.day["signals"]:
            if parse_ts(sg["published_at"]) <= now:  # never use news from after market time `now`
                by_sym[sg["symbol"]].append(sg)
        out = {}
        for sym, sigs in by_sym.items():
            num = wsum = 0.0
            latest = None
            top = None
            for sg in sigs:
                age = max(0.0, minutes_between(parse_ts(sg["published_at"]), now))
                w = IMPACT_WEIGHT.get(sg["impact"], 0.5) * 0.5 ** (age / 60.0)
                num += w * (sg["p_up"] - 50)
                wsum += w
                t = parse_ts(sg["published_at"])
                latest = t if latest is None or t > latest else latest
                if top is None or w * abs(sg["p_up"] - 50) > top[0]:
                    top = (w * abs(sg["p_up"] - 50), sg)
            if wsum <= 0:
                continue
            p_up = 50 + (num / wsum) * min(1.0, wsum)
            out[sym] = {
                "p_up": round(p_up, 1),
                "n": len(sigs),
                "latest": latest,
                "top": top[1] if top else None,
            }
        return out

    def _momentum(self, sym: str, now: datetime, minutes: float = 5) -> tuple[float | None, int]:
        h = self.history.get(sym)
        if not h or len(h) < 3:
            return None, len(h or [])
        ref = None
        for t, p in h:
            if minutes_between(t, now) <= minutes:
                ref = p
                break
        ref = ref if ref is not None else h[0][1]
        return (h[-1][1] / ref - 1) * 100, len(h)

    # ------------------------------------------------------------------ predictions
    def _update_predictions(self, now: datetime, agg: dict) -> None:
        d = self.day
        last_call = {}
        for pr in d["predictions"]:
            last_call[pr["symbol"]] = pr["call"]
        for sym, a in agg.items():
            conf = confidence_of(a["p_up"])
            q = self.quotes.get(sym)
            if conf < self.s.pick_conf or not q or q.price < self.s.min_price:
                continue
            call = call_of(a["p_up"])
            if last_call.get(sym) == call:
                continue
            top = a["top"] or {}
            d["predictions"].append({
                "time": iso(now), "symbol": sym, "call": call, "confidence": conf, "p_up": a["p_up"],
                "price": q.price, "headline": top.get("headline", ""), "reason": top.get("reason", ""),
                "session": d["status"], "close_price": None, "move_pct": None, "correct": None,
            })

    # ------------------------------------------------------------------ exits
    def _manage_exits(self, now: datetime, sess: Session, agg: dict) -> None:
        d = self.day
        s = self.s
        mins_left = minutes_between(now, sess.end)
        still_open = []
        for pos in d["positions"]:
            q = self.quotes.get(pos["symbol"])
            if not q:
                still_open.append(pos)
                continue
            side = pos["side"]
            live = sim.live_pnl_pct(side, pos["entry_price"], q.price, s.slippage)
            pos["peak_pnl_pct"] = max(pos.get("peak_pnl_pct", live), live)
            pos["last_price"] = q.price
            pos["live_pnl_pct"] = live
            peak = pos["peak_pnl_pct"]
            held = minutes_between(parse_ts(pos["entry_time"]), now)
            a = agg.get(pos["symbol"])
            reason = None
            if live <= -s.stop_loss_pct:
                reason = f"Stop-loss: down {live:.2f}% (limit -{s.stop_loss_pct}%). Cut the loss before it grows."
            elif peak >= s.trail_trigger_pct and live <= peak - s.trail_pct:
                reason = (f"Trailing stop: peaked at +{peak:.2f}%, gave back {peak - live:.2f}% "
                          f"-> locked +{live:.2f}%.")
            elif peak >= s.breakeven_trigger_pct and live <= s.breakeven_floor_pct:
                reason = (f"Break-even protection: was up +{peak:.2f}%, slipped back to {live:+.2f}%. "
                          f"Exit so a winner never turns into a loser.")
            elif live >= s.take_profit_pct:
                reason = f"Take-profit: +{live:.2f}% reached the +{s.take_profit_pct}% target."
            elif a and a["latest"] and a["latest"] > parse_ts(pos["entry_time"]) and (
                    (side == "LONG" and a["p_up"] <= s.reversal_p) or (side == "SHORT" and a["p_up"] >= 100 - s.reversal_p)):
                reason = (f"News reversal: new headline flipped the combined call to {call_of(a['p_up'])} "
                          f"{confidence_of(a['p_up'])}% ('{(a['top'] or {}).get('headline', '')[:90]}').")
            elif held >= s.stall_minutes and 0 < live < 0.5:
                reason = f"Stalled: {held:.0f} min with only {live:+.2f}%. Take the small gain, free the capital."
            elif mins_left <= s.force_exit_before_close_min:
                reason = (f"End of session: {mins_left:.0f} min before the {et_hhmm(sess.end)} ET session end, "
                          f"every trade is closed and graded. Exit at {live:+.2f}%.")
            if reason:
                self._close(pos, now, q.price, reason)
            else:
                still_open.append(pos)
        d["positions"] = still_open

    def _close(self, pos: dict, now: datetime, market_price: float, reason: str) -> None:
        fill = sim.exit_fill(pos["side"], market_price, self.s.slippage)
        usd, pct = sim.pnl(pos["side"], pos["entry_price"], fill, pos["shares"])
        pos.update({
            "exit_time": iso(now), "exit_market_price": market_price, "exit_price": fill,
            "exit_reason": reason, "pnl_usd": usd, "pnl_pct": pct,
            "held_min": round(minutes_between(parse_ts(pos["entry_time"]), now), 1),
            "exit_session": self.day.get("status"), "exit_feed": getattr(self, "feed_label", ""),
        })
        if self.mirror:
            pos["mirror_exit"] = self.mirror.close(pos)
        self.day["trades"].append(pos)
        if self.notifier:
            self.notifier.send(self.notifier.exit_text(pos, self.day.get("delay_min") or 0))
        log.info("EXIT %s %s @ %.2f  %+.2f USD (%s)", pos["side"], pos["symbol"], fill, usd, reason)

    # ------------------------------------------------------------------ entries
    def _skip(self, now: datetime, sym: str, why: str) -> None:
        skips = self.day["skips"]
        if any(x["symbol"] == sym and x["why"] == why for x in skips[-40:]):
            return
        skips.append({"time": iso(now), "symbol": sym, "why": why})
        self.day["skips"] = skips[-200:]

    def _consider_entries(self, now: datetime, sess: Session, agg: dict) -> None:
        d = self.day
        s = self.s
        # settle-in windows: the first minutes of the session and of the regular open are the noisiest
        since_start = min((m for m in (minutes_between(sess.start, now), minutes_between(sess.open, now)) if m >= 0),
                          default=0)
        mins_left = minutes_between(now, sess.end)
        traded = {t["symbol"] for t in d["trades"]} | {p["symbol"] for p in d["positions"]}
        n_trades = len(d["trades"]) + len(d["positions"])
        cands = sorted(agg.items(), key=lambda kv: -abs(kv[1]["p_up"] - 50))
        for sym, a in cands:
            conf = confidence_of(a["p_up"])
            if conf < s.entry_conf:
                break  # sorted: nothing stronger left
            side = "LONG" if a["p_up"] >= 50 else "SHORT"
            q = self.quotes.get(sym)
            if sym in traded:
                continue
            if not q or q.price < s.min_price:
                continue
            if since_start < s.entry_start_delay_min:
                self._skip(now, sym, f"waiting {s.entry_start_delay_min:.0f} min after the open for prices to settle")
                continue
            if mins_left < s.no_entry_before_close_min:
                self._skip(now, sym, f"too close to the session end ({mins_left:.0f} min left)")
                continue
            age = minutes_between(a["latest"], now)
            if age > s.fresh_news_min:
                self._skip(now, sym, f"news is {age:.0f} min old - likely priced in")
                continue
            if len(d["positions"]) >= s.max_open_positions:
                self._skip(now, sym, f"already holding {s.max_open_positions} positions")
                continue
            if n_trades >= s.max_trades_per_day:
                self._skip(now, sym, f"daily trade limit ({s.max_trades_per_day}) reached")
                continue
            chg = q.change_pct
            if chg is not None and ((side == "LONG" and chg > s.max_chase_pct) or (side == "SHORT" and chg < -s.max_chase_pct)):
                self._skip(now, sym, f"already moved {chg:+.1f}% today - not chasing")
                continue
            if q.fresh_ts is not None and minutes_between(q.fresh_ts, now) > s.max_quote_age_min:
                self._skip(now, sym, f"no trade or quote for {minutes_between(q.fresh_ts, now):.0f} min in the "
                                     f"{sess.phase(now)} session - too illiquid")
                continue
            if q.spread_pct is not None and q.spread_pct > s.max_spread_pct:
                self._skip(now, sym, f"spread too wide ({q.spread_pct:.2f}%)")
                continue
            mom, samples = self._momentum(sym, now)
            if mom is None:
                self._skip(now, sym, "collecting a few minutes of live prices to confirm the move")
                continue
            if (side == "LONG" and mom < -s.against_momentum_pct) or (side == "SHORT" and mom > s.against_momentum_pct):
                self._skip(now, sym, f"price moving against the news ({mom:+.2f}% last 5 min) - waiting")
                continue
            self._open(now, sess, sym, side, a, q, mom)
            traded.add(sym)
            n_trades += 1

    def _open(self, now: datetime, sess: Session, sym: str, side: str, a: dict, q: Quote, mom: float) -> None:
        s = self.s
        fill = sim.entry_fill(side, q.price, s.slippage)
        shares = sim.shares_for(s.position_usd, fill)
        top = a["top"] or {}
        conf = confidence_of(a["p_up"])
        why = [
            f"News: \"{top.get('headline', '')}\"",
            f"Analysis ({top.get('scored_by', '?')}): {top.get('reason', '')}",
            f"Combined call from {a['n']} article(s): {call_of(a['p_up'])} {conf}% (entry needs >= {s.entry_conf:.0f}%)",
            f"Session: {sess.phase(now)}, priced from {getattr(self, 'feed_label', '?')} ({q.basis})",
            (f"Price confirms: {mom:+.2f}% over the last 5 min, in the news direction"
             if (mom >= 0.05 if side == "LONG" else mom <= -0.05)
             else f"Price not moving against the news ({mom:+.2f}% last 5 min, limit {self.s.against_momentum_pct}%)"),
        ]
        if q.change_pct is not None:
            why.append(f"Today so far: {q.change_pct:+.2f}% (not over-extended)")
        pos = {
            "id": f"{self.day['date']}-{sym}",
            "symbol": sym, "side": side, "shares": shares,
            "entry_time": iso(now), "entry_market_price": q.price, "entry_price": fill,
            "entry_p_up": a["p_up"], "confidence": conf, "headline": top.get("headline", ""),
            "entry_reason": why,
            "entry_session": sess.phase(now), "entry_feed": getattr(self, "feed_label", ""),
            "plan": {
                "stop_price": sim.price_for_pnl(side, fill, -s.stop_loss_pct, s.slippage),
                "breakeven_arm_price": sim.price_for_pnl(side, fill, s.breakeven_trigger_pct, s.slippage),
                "trail_arm_price": sim.price_for_pnl(side, fill, s.trail_trigger_pct, s.slippage),
                "target_price": sim.price_for_pnl(side, fill, s.take_profit_pct, s.slippage),
                "latest_exit_time": iso(sess.end - timedelta(minutes=s.force_exit_before_close_min)),
            },
            "peak_pnl_pct": sim.live_pnl_pct(side, fill, q.price, s.slippage),
        }
        if self.mirror:
            pos["mirror_entry"] = self.mirror.open(pos)
        self.day["positions"].append(pos)
        self.day["price_paths"].setdefault(sym, [])
        if self.notifier:
            self.notifier.send(self.notifier.entry_text(pos, self.day.get("delay_min") or 0))
        log.info("ENTER %s %s x%d @ %.2f (%s %d%%)", side, sym, shares, fill, call_of(a["p_up"]), conf)

    def _record_paths(self, now: datetime) -> None:
        paths = self.day["price_paths"]
        for sym in paths:
            q = self.quotes.get(sym)
            if q:
                if not paths[sym] or paths[sym][-1][0] != iso(now):
                    paths[sym].append([iso(now), q.price])

    # ------------------------------------------------------------------ picks
    def _update_picks(self, now: datetime, agg: dict) -> None:
        d = self.day
        status = {}
        for t in d["trades"]:
            status[t["symbol"]] = f"traded {t['side'].lower()}: {t['pnl_usd']:+.2f} USD"
        for p in d["positions"]:
            status[p["symbol"]] = f"holding {p['side'].lower()} ({p.get('live_pnl_pct', 0):+.2f}%)"
        last_skip = {x["symbol"]: x["why"] for x in d["skips"]}
        picks = []
        for sym, a in agg.items():
            q = self.quotes.get(sym)
            conf = confidence_of(a["p_up"])
            if conf < self.s.pick_conf or not q or q.price < self.s.min_price:
                continue
            top = a["top"] or {}
            picks.append({
                "symbol": sym, "call": call_of(a["p_up"]), "confidence": conf, "p_up": a["p_up"],
                "price": q.price, "change_pct": round(q.change_pct, 2) if q.change_pct is not None else None,
                "articles": a["n"], "headline": top.get("headline", ""), "reason": top.get("reason", ""),
                "news_time": iso(a["latest"]), "hot": self.hot.get(sym),
                "status": status.get(sym) or (f"watching - {last_skip[sym]}" if sym in last_skip else "watching"),
            })
        picks.sort(key=lambda x: -x["confidence"])
        d["picks"] = picks[:25]

    # ------------------------------------------------------------------ end of day
    def finalize(self, now: datetime) -> None:
        d = self.day
        close_prices = {s: v[1] for s, v in d["last_prices"].items()}
        for pos in list(d["positions"]):  # safety: should be empty thanks to the end-of-day rule
            px = close_prices.get(pos["symbol"], pos.get("last_price", pos["entry_market_price"]))
            self._close(pos, parse_ts(d["session"]["end"]), px, "Session ended while holding (forced flat at close).")
        d["positions"] = []
        for pr in d["predictions"]:
            cp = close_prices.get(pr["symbol"])
            if cp is None:
                continue
            pr["close_price"] = cp
            pr["move_pct"] = round((cp / pr["price"] - 1) * 100, 2)
            pr["correct"] = (cp > pr["price"]) if pr["call"] == "RISE" else (cp < pr["price"])
        for t in d["trades"]:
            cp = close_prices.get(t["symbol"])
            if cp is None:
                continue
            t["close_price"] = cp
            _, hold_pct = sim.pnl(t["side"], t["entry_price"], sim.exit_fill(t["side"], cp, self.s.slippage), 1)
            t["hold_to_close_pnl_pct"] = hold_pct
            t["call_correct_at_close"] = (cp > t["entry_market_price"]) if t["side"] == "LONG" else (cp < t["entry_market_price"])
            t["went_as_planned"] = t["pnl_usd"] > 0
        d["summary"] = self.summarize()
        d["status"] = "closed"
        d["finalized"] = True
        d["updated_at"] = iso(now)
        self.save()

    def summarize(self) -> dict:
        d = self.day
        trades = d["trades"]
        wins = [t for t in trades if t["pnl_usd"] > 0]
        graded = [p for p in d["predictions"] if p["correct"] is not None]
        return {
            "trades": len(trades),
            "wins": len(wins),
            "losses": len([t for t in trades if t["pnl_usd"] < 0]),
            "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
            "pnl_usd": round(sum(t["pnl_usd"] for t in trades), 2),
            "capital_per_trade": self.s.position_usd,
            "predictions": len(d["predictions"]),
            "predictions_correct": len([p for p in graded if p["correct"]]),
            "prediction_accuracy": round(len([p for p in graded if p["correct"]]) / len(graded) * 100, 1) if graded else None,
            "best": max(trades, key=lambda t: t["pnl_usd"])["symbol"] if trades else None,
            "worst": min(trades, key=lambda t: t["pnl_usd"])["symbol"] if trades else None,
        }

    # ------------------------------------------------------------------ io
    def save(self) -> None:
        if not self.day:
            return
        d = self.day
        if not d.get("finalized"):
            d["summary"] = self.summarize()
            open_usd = 0.0
            for p in d["positions"]:
                if "live_pnl_pct" in p:
                    open_usd += p["live_pnl_pct"] / 100 * p["entry_price"] * p["shares"]
            d["summary"]["open_pnl_usd"] = round(open_usd, 2)
        self.store.save_day(d)
        self.store.write_latest({"status": d["status"], "updated_at": d.get("updated_at"), "day": d["id"],
                                 "session": d["session"]})

    def publish(self, force: bool = False) -> None:
        now = self.p.wall_now()
        if not force and self.last_publish and minutes_between(self.last_publish, now) < self.s.publish_every_min:
            return
        self.store.publish()
        self.last_publish = now
