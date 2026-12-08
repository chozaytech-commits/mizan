#!/usr/bin/env python3
"""
Mizan - paper-trading bot (no real money, no exchange keys, no AI in the loop).

Reads public market prices, applies fixed rules, and records virtual trades
in data/state.json. Pure standard library: nothing to install.

Usage:
  python bot/mizan.py              one run (what GitHub Actions calls)
  python bot/mizan.py --loop 900   keep running locally, one run every 900s
  python bot/mizan.py --reset      delete the saved state and start over
"""
import argparse
import csv
import json
import math
import os
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
CONFIG_PATH = os.path.join(ROOT, "config.json")
DAY = 86400
MIN_TRADE_USD = 5.0
MAX_TRADES = 500


# --------------------------------------------------------------------------
# Market data (public endpoints, no key)
# --------------------------------------------------------------------------
def fetch_json(url, tries=3, timeout=20):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "mizan-paper-bot/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # network errors are expected now and then
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"fetch failed: {url}: {last}")


def daily_from_kraken(pair):
    d = fetch_json(f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=1440")
    if d.get("error"):
        raise RuntimeError(f"kraken: {d['error']}")
    key = next(k for k in d["result"] if k != "last")
    return [(int(r[0]), float(r[4]), float(r[6]), float(r[1]), float(r[2]), float(r[3])) for r in d["result"][key]]


def daily_from_coinbase(product):
    d = fetch_json(f"https://api.exchange.coinbase.com/products/{product}/candles?granularity=86400")
    rows = sorted(d, key=lambda r: r[0])
    return [(int(r[0]), float(r[4]), float(r[5]), float(r[3]), float(r[2]), float(r[1])) for r in rows]


def fetch_headlines(feeds, per_feed=15):
    """Best-effort news headlines (title + link only) from public RSS feeds."""
    out = []
    for source, url in feeds.items():
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "mizan-paper-bot/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                root = ET.fromstring(r.read())
            for item in list(root.iter("item"))[:per_feed]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                if title and link.startswith("http"):
                    out.append((source, title[:200], link[:400]))
        except Exception:
            pass  # news is optional; trading never depends on it
    return out


def fetch_market(cfg):
    """Returns {"daily": {sym: [(ts, close), ...]}, "fng": (value, ts) | None, "errors": [...]}.
    The last candle of each series is the one still in progress (its close = latest price)."""
    out = {"daily": {}, "fng": None, "errors": [], "news": fetch_headlines(cfg.get("news_feeds", {}))}
    universe = dict(cfg.get("watch", {}))
    universe.update(cfg["assets"])
    for sym, ids in universe.items():
        time.sleep(0.25 if "PYTEST_FAST" not in os.environ else 0)                 # stay well inside the public rate limits
        try:
            out["daily"][sym] = daily_from_kraken(ids["kraken"])
        except Exception as e1:
            try:
                out["daily"][sym] = daily_from_coinbase(ids["coinbase"])
            except Exception as e2:
                out["errors"].append(f"{sym}: {e1} / {e2}")
    try:
        d = fetch_json("https://api.alternative.me/fng/?limit=30")
        row = d["data"][0]
        out["fng"] = (int(row["value"]), int(row["timestamp"]))
        out["fng_hist"] = [int(r["value"]) for r in d["data"]][::-1]
    except Exception as e:
        out["errors"].append(f"fng: {e}")
    out["funding"] = fetch_funding()
    try:
        g = fetch_json("https://api.coingecko.com/api/v3/global", tries=1)["data"]
        out["global"] = {"mcap": g["total_market_cap"]["usd"], "volume": g["total_volume"]["usd"],
                         "btc_dom": g["market_cap_percentage"]["btc"], "eth_dom": g["market_cap_percentage"].get("eth"),
                         "mcap_chg_24h": g.get("market_cap_change_percentage_24h_usd")}
    except Exception:
        pass  # optional
    return out


def fetch_funding():
    """Current hourly funding rate per coin on perpetual futures (Hyperliquid public data).
    Positive = longs pay shorts. Returns {} when unavailable; the bot then assumes a cost."""
    try:
        req = urllib.request.Request("https://api.hyperliquid.xyz/info", data=b'{"type":"metaAndAssetCtxs"}',
                                     headers={"Content-Type": "application/json", "User-Agent": "mizan-paper-bot/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            meta, ctxs = json.loads(r.read().decode("utf-8"))
        return {u["name"]: float(c["funding"]) for u, c in zip(meta["universe"], ctxs) if c.get("funding") is not None}
    except Exception:
        return {}


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains = losses = 0.0
    for i in range(-n, 0):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    return 100.0 if losses == 0 else 100 - 100 / (1 + gains / losses)


def market_stats(candles, now):
    """Descriptive numbers per coin, for the dashboard and the saved logs."""
    done = completed(candles, now)
    price = candles[-1][1]
    closes = [c[1] for c in done]
    if len(closes) < 2:
        return {"price": price}
    back = lambda n: (price / closes[-n] - 1) if len(closes) >= n else None
    sig = daily_sigma(closes)
    hi = max(closes[-90:] + [price])
    lo = min(closes[-90:] + [price])
    sma100 = sum(closes[-100:]) / 100 if len(closes) >= 100 else None
    vols = [c[2] for c in done[-30:] if len(c) > 2]
    cur = candles[-1]
    return {"price": price, "chg_1d": back(1), "chg_7d": back(7), "chg_30d": back(30), "chg_90d": back(90),
            "vol_annual": sig * math.sqrt(365) if sig else None, "rsi14": rsi(closes + [price]),
            "vs_sma100": (price / sma100 - 1) if sma100 else None,
            "from_high_90d": price / hi - 1, "from_low_90d": price / lo - 1,
            "volume_usd_today": cur[2] * price if len(cur) > 2 and cur[0] + DAY > now else None,
            "volume_usd_avg30": (sum(vols) / len(vols)) * price if vols else None}


# --------------------------------------------------------------------------
# Accounting
# --------------------------------------------------------------------------
def new_state(cfg, now):
    cap = float(cfg["start_capital"])
    sleeves = {}
    for sid, sc in cfg["sleeves"].items():
        start = round(cap * sc["alloc"], 2)
        sleeves[sid] = {"alloc": sc["alloc"], "start": start, "cash": start, "pos": {},
                        "realized": 0.0, "fees": 0.0, "equity": start}
    return {
        "version": 1, "name": cfg["name"], "started_at": now, "updated_at": now,
        "start_capital": cap, "prices": {}, "prev_close": {}, "sleeves": sleeves,
        "trades": [], "equity": [], "signals": {}, "spark": {},
        "risk": {"peak": cap, "dd": 0.0, "max_dd": 0.0, "paused": False},
        "bench": None, "caution": {"active": False, "reasons": []}, "events": [], "news": [],
        "trade_seq": 0, "event_seq": 0,
        "last": {"trend_day": 0, "sent_ts": 0, "dca_next": now, "dca_done": 0, "hold_done": False},
        "runs": 0, "errors": [],
        "costs": {"fee_pct": cfg["fee_pct"], "slippage_pct": cfg["slippage_pct"]},
    }


class Book:
    """Executes virtual orders against one sleeve, with fees and slippage."""

    def __init__(self, state, cfg, now):
        self.s, self.now = state, now
        self.fee = cfg["fee_pct"] / 100.0
        self.slip = cfg["slippage_pct"] / 100.0

    def _log(self, **kw):
        kw["t"] = self.now
        self.s["trade_seq"] = self.s.get("trade_seq", 0) + 1
        kw["id"] = self.s["trade_seq"]
        self.s["trades"].append(kw)
        del self.s["trades"][:-MAX_TRADES]

    def buy(self, sid, sym, usd, price, reason):
        sl = self.s["sleeves"][sid]
        usd = min(usd, sl["cash"])
        if usd < MIN_TRADE_USD or price <= 0:
            return False
        px = price * (1 + self.slip)
        fee = usd * self.fee
        qty = (usd - fee) / px
        pos = sl["pos"].setdefault(sym, {"qty": 0.0, "cost": 0.0})
        pos["qty"] += qty
        pos["cost"] += usd
        sl["cash"] -= usd
        sl["fees"] += fee
        self._log(sleeve=sid, sym=sym, side="buy", qty=qty, price=px, value=usd, fee=fee, pnl=None, reason=reason)
        return True

    def sell(self, sid, sym, qty, price, reason):
        sl = self.s["sleeves"][sid]
        pos = sl["pos"].get(sym)
        if not pos or pos["qty"] <= 0 or price <= 0:
            return False
        qty = min(qty, pos["qty"])
        px = price * (1 - self.slip)
        gross = qty * px
        if gross < MIN_TRADE_USD and qty < pos["qty"]:
            return False
        fee = gross * self.fee
        net = gross - fee
        cost_part = pos["cost"] * qty / pos["qty"]
        pnl = net - cost_part
        pos["qty"] -= qty
        pos["cost"] -= cost_part
        if pos["qty"] * price < 0.01:
            del sl["pos"][sym]
        sl["cash"] += net
        sl["fees"] += fee
        sl["realized"] += pnl
        self._log(sleeve=sid, sym=sym, side="sell", qty=qty, price=px, value=net, fee=fee, pnl=pnl, reason=reason)
        return True


def perp_trade(book, sid, sym, dqty, price, reason):
    """Paper perpetual-futures order. dqty > 0 buys, dqty < 0 sells; a position may be
    negative (short). Cash is the margin balance: fees and realised results go through it."""
    sl = book.s["sleeves"][sid]
    if price <= 0 or abs(dqty) * price < MIN_TRADE_USD:
        return False
    px = price * (1 + book.slip) if dqty > 0 else price * (1 - book.slip)
    perp = sl.setdefault("perp", {})
    pos = perp.get(sym, {"qty": 0.0, "entry": 0.0})
    fee = abs(dqty) * px * book.fee
    pnl = None
    if pos["qty"] == 0 or (pos["qty"] > 0) == (dqty > 0):            # opening or adding
        new_qty = pos["qty"] + dqty
        pos = {"qty": new_qty, "entry": (pos["qty"] * pos["entry"] + dqty * px) / new_qty}
    else:                                                            # reducing, closing or flipping
        closing = min(abs(dqty), abs(pos["qty"]))
        gross = closing * (px - pos["entry"]) * (1 if pos["qty"] > 0 else -1)
        sl["cash"] += gross
        pnl = gross - fee
        sl["realized"] += pnl
        new_qty = pos["qty"] + dqty
        pos = {"qty": new_qty, "entry": pos["entry"] if abs(dqty) <= abs(pos["qty"]) else px}
    sl["cash"] -= fee
    sl["fees"] += fee
    if abs(pos["qty"]) * price < 0.01:
        perp.pop(sym, None)
    else:
        perp[sym] = pos
    book._log(sleeve=sid, sym=sym, side="buy" if dqty > 0 else "sell", qty=abs(dqty), price=px,
              value=abs(dqty) * px, fee=fee, pnl=pnl, reason=reason, perp=True)
    return True


def sleeve_equity(sl, prices):
    spot = sum(p["qty"] * prices.get(sym, 0.0) for sym, p in sl["pos"].items())
    perp = sum(p["qty"] * (prices.get(sym, p["entry"]) - p["entry"]) for sym, p in sl.get("perp", {}).items())
    return sl["cash"] + spot + perp


def mark(state):
    total = 0.0
    for sl in state["sleeves"].values():
        sl["equity"] = sleeve_equity(sl, state["prices"])
        total += sl["equity"]
    return total


def update_risk(state, cfg, total):
    r = state["risk"]
    r["peak"] = max(r["peak"], total)
    r["dd"] = max(0.0, 1 - total / r["peak"]) if r["peak"] > 0 else 0.0
    r["max_dd"] = max(r["max_dd"], r["dd"])
    if not r["paused"] and r["dd"] >= cfg["risk"]["dd_pause"]:
        r["paused"] = True
    elif r["paused"] and r["dd"] <= cfg["risk"]["dd_resume"]:
        r["paused"] = False


# --------------------------------------------------------------------------
# Strategies
# --------------------------------------------------------------------------
def completed(candles, now):
    """Drop the candle that is still forming."""
    return [c for c in candles if c[0] + DAY <= now]


def donchian_models(closes, lookbacks):
    """Breakout ensemble after Zarattini, Pagani & Barbon (2025), "Catching Crypto Trends".
    Model n goes long when the daily close is the highest close of the last n days, and
    leaves when the close falls below a trailing stop: the channel midpoint, never lowered.
    History is replayed on every run, so nothing has to be remembered between runs."""
    out = []
    for n in lookbacks:
        if len(closes) < n + 1:
            continue
        is_long, stop = False, 0.0
        for i in range(n - 1, len(closes)):
            w = closes[i - n + 1:i + 1]
            hi, lo, c = max(w), min(w), closes[i]
            if is_long:
                stop = max(stop, (hi + lo) / 2)
                if c < stop:
                    is_long = False
            elif c >= hi:
                is_long, stop = True, (hi + lo) / 2
        out.append((n, is_long))
    return out


def trend_signal(closes, sc):
    """Average of the breakout models, scaled down when the coin is more volatile than the target."""
    models = donchian_models(closes, sc["lookbacks"])
    sig = daily_sigma(closes, sc["vol_window"])
    if not models or not sig:
        return None
    votes = [m[1] for m in models]
    score = sum(votes) / len(votes)
    vol = sig * math.sqrt(365)
    scale = min(1.0, sc["target_vol"] / vol) if vol > 0 else 1.0
    return {"score": score, "votes": votes, "lookbacks": [m[0] for m in models], "vol": vol, "scale": scale,
            "target": score * scale / len(sc["assets"])}


# The AI desk can only brake. Level 0 normal, 1 no new buying, 2 also halve, 3 exit.
AI_FACTOR = {0: 1.0, 1: 1.0, 2: 0.5, 3: 0.0}


def ai_levels(state):
    d = state.get("ai_dir") or {}
    return int(d.get("long", 0)), int(d.get("short", 0)), int(d.get("id", 0))


def run_trend(state, cfg, market, book, now):
    if "trend" not in cfg["sleeves"] or "trend" not in state["sleeves"]:
        return
    sc = cfg["sleeves"]["trend"]
    sl = state["sleeves"]["trend"]
    ai_long, _, ai_id = ai_levels(state)
    sig, newest = {}, 0
    for sym in sc["assets"]:
        done = completed(market["daily"].get(sym, []), now)
        if not done or sym not in state["prices"]:
            continue
        s = trend_signal([c[1] for c in done], sc)
        if s:
            s["target"] *= AI_FACTOR[ai_long]
            sig[sym] = s
            newest = max(newest, done[-1][0])
    eq = sleeve_equity(sl, state["prices"])
    for sym, s in sig.items():
        pos = sl["pos"].get(sym)
        s["current"] = (pos["qty"] * state["prices"].get(sym, 0.0) / eq) if pos and eq > 0 else 0.0
    state["signals"]["trend"] = sig
    forced = state["last"].get("trend_ai", 0) != ai_id      # a new AI directive: rebalance now
    if not sig or (newest <= state["last"]["trend_day"] and not forced):
        return  # otherwise act once per finished daily candle
    state["last"]["trend_day"] = max(newest, state["last"]["trend_day"])
    state["last"]["trend_ai"] = ai_id
    band = sc["band"] / len(sc["assets"])
    orders = []
    for sym, s in sig.items():
        diff = s["target"] - s["current"]
        if abs(diff) > band or (s["target"] == 0 and s["current"] > 0):
            orders.append((diff, sym, s))
    for diff, sym, s in sorted(orders):  # sells first, to free cash
        px = state["prices"][sym]
        why = f"trend {sum(s['votes'])}/{len(s['votes'])}, vol {s['vol'] * 100:.0f}%" + (f", AI brake {ai_long}" if ai_long else "")
        if diff < 0:
            pos = sl["pos"][sym]
            qty = pos["qty"] if s["target"] == 0 else (-diff * eq) / px
            book.sell("trend", sym, qty, px, why)
        elif not state["risk"]["paused"] and not state["caution"]["active"] and ai_long == 0:
            book.buy("trend", sym, diff * eq, px, why)


def run_longshort(state, cfg, market, book, now):
    """Experimental sleeve: the same breakout models, but allowed to go short and to use
    leverage (capped), on simulated perpetual futures with funding costs and liquidation."""
    sc = cfg["sleeves"].get("longshort")
    sl = state["sleeves"].get("longshort")
    if not sc or not sl:
        return
    perp = sl.setdefault("perp", {})
    sl.setdefault("funding", 0.0)
    sl.setdefault("liquidations", 0)
    prices, last = state["prices"], state["last"]

    # 1) funding: longs pay shorts when the rate is positive, the reverse when negative
    hours = min(24.0, max(0.0, (now - last.get("fund_ts", now)) / 3600.0))
    last["fund_ts"] = now
    rates = market.get("funding") or {}
    fallback = sc["fallback_funding_8h_pct"] / 100.0 / 8.0
    for sym, p in perp.items():
        notional = p["qty"] * prices.get(sym, p["entry"])
        pay = notional * rates[sym] * hours if sym in rates else abs(notional) * fallback * hours
        sl["cash"] -= pay
        sl["funding"] += pay

    # 2) liquidation: equity below the maintenance margin closes everything
    eq = sleeve_equity(sl, prices)
    gross = sum(abs(p["qty"]) * prices.get(sym, p["entry"]) for sym, p in perp.items())
    if gross > 0 and eq < sc["maint_margin"] * gross:
        for sym in list(perp):
            perp_trade(book, "longshort", sym, -perp[sym]["qty"], prices[sym], "LIQUIDATED")
        sl["liquidations"] += 1
        eq = sleeve_equity(sl, prices)

    # 3) signals: share of models long minus share of models short
    sig, newest = {}, 0
    for sym in sc["assets"]:
        done = completed(market["daily"].get(sym, []), now)
        if not done or sym not in prices:
            continue
        closes = [c[1] for c in done]
        longs = donchian_models(closes, sc["lookbacks"])
        shorts = donchian_models([-c for c in closes], sc["lookbacks"])
        sigma = daily_sigma(closes, sc["vol_window"])
        if not longs or not sigma:
            continue
        vol = sigma * math.sqrt(365)
        n_long, n_short, n = sum(m[1] for m in longs), sum(m[1] for m in shorts), len(longs)
        net = (n_long - n_short) / n
        scale = min(1.0, sc["target_vol"] / vol) if vol > 0 else 1.0
        cur = perp[sym]["qty"] * prices[sym] if sym in perp else 0.0
        sig[sym] = {"long": n_long, "short": n_short, "n": n, "net": net, "vol": vol,
                    "target": net * scale * sc["max_leverage"] / len(sc["assets"]),
                    "current": cur / eq if eq > 0 else 0.0, "funding_hourly": rates.get(sym)}
        newest = max(newest, done[-1][0])
    state["signals"]["longshort"] = sig
    ai_long, ai_short, ai_id = ai_levels(state)
    forced = last.get("ls_ai", 0) != ai_id
    if not sig or eq <= 0 or (newest <= last.get("ls_day", 0) and not forced):
        return  # act once per finished daily candle, or when the AI directive changes
    last["ls_day"] = max(newest, last.get("ls_day", 0))
    last["ls_ai"] = ai_id
    band = sc["band"] * sc["max_leverage"] / len(sc["assets"])
    blocked = state["risk"]["paused"] or state["caution"]["active"]
    for sym, s in sig.items():
        cur, tgt = s["current"], s["target"]
        level = ai_long if tgt > 0 else ai_short if tgt < 0 else 0
        tgt *= AI_FACTOR[level]
        if blocked or level >= 1:  # may only reduce or close, never open or add
            tgt = 0.0 if (cur != 0 and cur * tgt <= 0) else (tgt if abs(tgt) < abs(cur) else cur)
        if abs(tgt - cur) > band or (tgt == 0 and cur != 0):
            side = "short" if s["net"] < 0 else "long" if s["net"] > 0 else "flat"
            why = f"{side} {s['long']}L/{s['short']}S of {s['n']}, vol {s['vol'] * 100:.0f}%" + (f", AI brake {level}" if level else "")
            perp_trade(book, "longshort", sym, (tgt - cur) * eq / prices[sym], prices[sym], why)


def run_dca(state, cfg, book, now):
    if "dca" not in cfg["sleeves"] or "dca" not in state["sleeves"]:
        return
    sc = cfg["sleeves"]["dca"]
    sl, last = state["sleeves"]["dca"], state["last"]
    hold_off = ai_levels(state)[0] >= 3          # instalments wait while the AI says "exit"
    while not hold_off and last["dca_done"] < sc["installments"] and now >= last["dca_next"]:
        n = last["dca_done"] + 1
        part = sl["start"] / sc["installments"]
        for sym, w in sc["weights"].items():
            if sym in state["prices"]:
                book.buy("dca", sym, part * w, state["prices"][sym], f"installment {n}/{sc['installments']}")
        last["dca_done"] = n
        last["dca_next"] += sc["interval_days"] * DAY
    state["signals"]["dca"] = {"done": last["dca_done"], "total": sc["installments"], "next": last["dca_next"]}


def run_hold(state, cfg, book):
    if "hold" not in cfg["sleeves"] or "hold" not in state["sleeves"]:
        return
    sc = cfg["sleeves"]["hold"]
    if state["last"]["hold_done"]:
        return
    if not all(sym in state["prices"] for sym in sc["weights"]):
        return
    start = state["sleeves"]["hold"]["start"]
    for sym, w in sc["weights"].items():
        book.buy("hold", sym, start * w, state["prices"][sym], "buy and hold")
    state["last"]["hold_done"] = True


def run_sentiment(state, cfg, market, book):
    if "sentiment" not in cfg["sleeves"] or "sentiment" not in state["sleeves"]:
        return
    sc = cfg["sleeves"]["sentiment"]
    sl = state["sleeves"]["sentiment"]
    fng = market.get("fng")
    if not fng:
        return
    value, ts = fng
    zone = "fear" if value <= sc["buy_below"] else "greed" if value >= sc["sell_above"] else "neutral"
    state["signals"]["sentiment"] = {"value": value, "ts": ts, "zone": zone}
    sym = sc["asset"]
    if ts <= state["last"]["sent_ts"] or sym not in state["prices"]:
        return  # act once per index reading (it updates daily)
    state["last"]["sent_ts"] = ts
    px = state["prices"][sym]
    if zone == "fear" and not state["risk"]["paused"] and ai_levels(state)[0] == 0:
        book.buy("sentiment", sym, sl["start"] * sc["step"], px, f"fear & greed {value}")
    elif zone == "greed" and sym in sl["pos"]:
        pos = sl["pos"][sym]
        qty = pos["qty"] * sc["step"]
        if (pos["qty"] - qty) * px < 10:
            qty = pos["qty"]
        book.sell("sentiment", sym, qty, px, f"fear & greed {value}")


def daily_sigma(closes, window=30):
    w = closes[-(window + 1):]
    if len(w) < 10:
        return None
    rets = [math.log(w[i + 1] / w[i]) for i in range(len(w) - 1)]
    mean = sum(rets) / len(rets)
    return math.sqrt(sum((x - mean) ** 2 for x in rets) / (len(rets) - 1))


def run_caution(state, cfg, market, now):
    """Turbulence filter. Flags (a) scheduled high-impact days and (b) abnormal moves:
    today's change larger than N x the asset's normal daily move. While active, the
    trend sleeve opens no new positions. Every abnormal move is logged as an event."""
    cc = cfg.get("caution", {})
    k = cc.get("shock_sigma", 2.0)
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    reasons, moves = [], {}
    label = cc.get("event_days", {}).get(today)
    if label:
        reasons.append(f"Scheduled event today: {label}")
    for sym, candles in market["daily"].items():
        done = completed(candles, now)
        if len(done) < 12 or sym not in state["prices"]:
            continue
        sigma = daily_sigma([c[1] for c in done])
        if not sigma:
            continue
        move = state["prices"][sym] / done[-1][1] - 1
        mult = abs(move) / sigma
        moves[sym] = {"move": move, "sigma": sigma, "mult": mult}
        if mult >= k:
            if sym == "BTC":
                reasons.append(f"BTC moved {move * 100:+.1f}% today ({mult:.1f}x its normal daily move)")
            key = f"{today}:{sym}"
            if not any(e["key"] == key for e in state["events"]):
                state["event_seq"] = state.get("event_seq", 0) + 1
                fng = (market.get("fng") or (None, None))[0]
                state["events"].append({
                    "id": state["event_seq"], "key": key, "t": now, "sym": sym, "move": move, "mult": mult,
                    "price": state["prices"][sym], "fng": fng, "label": label or "",
                    "headlines": [[n[1], n[2], n[3]] for n in state["news"][-5:]][::-1]})
                del state["events"][:-60]
    state["caution"] = {"active": bool(reasons), "reasons": reasons, "moves": moves, "k": k}


def merge_news(state, market, now):
    seen = {n[3] for n in state["news"]}
    fresh = []
    for source, title, link in reversed(market.get("news", [])):
        if link not in seen:
            seen.add(link)
            row = [now, source, title, link]
            state["news"].append(row)
            fresh.append(row)
    del state["news"][:-200]
    return fresh


# --------------------------------------------------------------------------
# One step
# --------------------------------------------------------------------------
def compact_equity(points, now):
    """Keep every point for the last 3 days, one per hour before that."""
    out, seen = [], set()
    for p in points:
        if now - p[0] <= 3 * DAY:
            out.append(p)
        else:
            h = p[0] // 3600
            if h not in seen:
                seen.add(h)
                out.append(p)
    return out


def step(state, cfg, market, now):
    state["errors"] = market.get("errors", [])
    for sym, candles in market["daily"].items():
        if not candles:
            continue
        state["prices"][sym] = candles[-1][1]
        done = completed(candles, now)
        if done:
            state["prev_close"][sym] = done[-1][1]
            state["spark"][sym] = [round(c[1], 6) for c in done[-90:]]
    if not state["prices"]:
        return state  # nothing to do without prices
    state["traded"] = list(cfg["assets"])
    # daily candles [time, open, high, low, close] for the price chart
    state["ohlc"] = {sym: [[c[0], c[3], c[4], c[5], c[1]] for c in market["daily"][sym][-120:] if len(c) >= 6]
                     for sym in market["daily"] if market["daily"].get(sym)}
    state["costs"] = {"fee_pct": cfg["fee_pct"], "slippage_pct": cfg["slippage_pct"]}
    state["market"] = {sym: market_stats(c, now) for sym, c in market["daily"].items() if c}
    if market.get("global"):
        state["global"] = market["global"]
    if market.get("fng_hist"):
        state["fng_hist"] = market["fng_hist"]

    book = Book(state, cfg, now)
    if state["bench"] is None and "BTC" in state["prices"]:
        # Reference line: the whole capital in BTC from the first run, same costs.
        px = state["prices"]["BTC"] * (1 + book.slip)
        cap = state["start_capital"]
        state["bench"] = {"sym": "BTC", "qty": cap * (1 - book.fee) / px, "start_price": state["prices"]["BTC"]}

    for k_, v_ in (("caution", {"active": False, "reasons": []}), ("events", []), ("news", [])):
        state.setdefault(k_, v_)          # older state files
    for sid, sc in cfg["sleeves"].items():
        if sid in state["sleeves"]:
            continue
        amount = round(state["start_capital"] * sc["alloc"], 2)
        donor = state["sleeves"].get(sc.get("fund_from", ""))
        if not donor or donor["cash"] < amount:
            continue                      # cannot be funded without selling something: skip
        donor["cash"] -= amount
        donor["start"] = round(donor["start"] - amount, 2)
        donor["alloc"] = cfg["sleeves"][sc["fund_from"]]["alloc"]
        state["sleeves"][sid] = {"alloc": sc["alloc"], "start": amount, "cash": amount, "pos": {},
                                 "realized": 0.0, "fees": 0.0, "equity": amount}
    state["_fresh_news"] = merge_news(state, market, now)
    update_risk(state, cfg, mark(state))
    run_caution(state, cfg, market, now)
    run_hold(state, cfg, book)
    run_dca(state, cfg, book, now)
    run_trend(state, cfg, market, book, now)
    run_longshort(state, cfg, market, book, now)
    run_sentiment(state, cfg, market, book)
    total = mark(state)
    update_risk(state, cfg, total)

    bench = state["bench"]["qty"] * state["prices"]["BTC"] if state["bench"] else state["start_capital"]
    row = [now, round(total, 2), round(bench, 2)] + [round(state["sleeves"][k]["equity"], 2) if k in state["sleeves"] else None for k in cfg["sleeves"]]
    state["equity"].append(row)
    state["equity"] = compact_equity(state["equity"], now)
    state["equity_cols"] = ["t", "total", "bench"] + list(cfg["sleeves"])
    state["updated_at"] = now
    state["runs"] += 1
    return state


def load_state(cfg, now):
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return new_state(cfg, now)


def append_csv(name, header, rows):
    if not rows:
        return
    path = os.path.join(DATA_DIR, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            first = f.readline().strip()
        if first != ",".join(header):
            n = 1
            while os.path.exists(f"{path[:-4]}_part{n}.csv"):
                n += 1
            os.replace(path, f"{path[:-4]}_part{n}.csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerows(rows)


def iso(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts))


def write_logs(state, cfg, now, trade_seq0, event_seq0, fresh_news, prefix="", book=True, shared=True):
    """Permanent, analysis-friendly logs (CSV opens in Excel / Google Sheets).
    prefix: sub-folder for one portfolio's own files; shared: the market-wide files."""
    syms = list(cfg["assets"])
    sleeves = list(cfg["sleeves"])
    mv = state["caution"].get("moves", {})
    fng = (state.get("fng_hist") or [state["signals"].get("sentiment", {}).get("value", "")])[-1]
    eq = state["equity"][-1] if state["equity"] else [now, "", ""] + [""] * len(sleeves)
    if book:
      append_csv(prefix + "history.csv",
               ["time_utc"] + [f"{s}_price" for s in syms] + [f"{s}_day_change_pct" for s in syms]
               + [f"{s}_normal_daily_move_pct" for s in syms]
               + ["fear_greed", "caution_active", "caution_reasons", "risk_gate_paused",
                  "equity_total", "btc_hold_benchmark"] + [f"equity_{k}" for k in sleeves] + ["drawdown_pct"],
               [[iso(now)] + [state["prices"].get(s, "") for s in syms]
                + [round(mv[s]["move"] * 100, 3) if s in mv else "" for s in syms]
                + [round(mv[s]["sigma"] * 100, 3) if s in mv else "" for s in syms]
                + [fng, int(state["caution"]["active"]), " | ".join(state["caution"]["reasons"]),
                   int(state["risk"]["paused"])] + eq[1:] + [round(state["risk"]["dd"] * 100, 3)]])
      append_csv(prefix + "trades.csv",
               ["id", "time_utc", "sleeve", "side", "symbol", "qty", "price", "value_usd", "fee_usd", "realized_pnl_usd", "reason", "market"],
               [[t["id"], iso(t["t"]), t["sleeve"], t["side"], t["sym"], t["qty"], t["price"], round(t["value"], 4),
                 round(t["fee"], 4), "" if t["pnl"] is None else round(t["pnl"], 4), t["reason"], "perp" if t.get("perp") else "spot"]
                for t in state["trades"] if t.get("id", 0) > trade_seq0])
    if not shared:
        return
    append_csv("events.csv",
               ["id", "time_utc", "symbol", "day_change_pct", "times_normal_move", "price", "fear_greed", "scheduled_event", "headlines_at_the_time"],
               [[e["id"], iso(e["t"]), e["sym"], round(e["move"] * 100, 3), round(e["mult"], 2), e["price"], e["fng"], e["label"],
                 " || ".join(h[1] for h in e["headlines"])]
                for e in state["events"] if e["id"] > event_seq0])
    r4 = lambda v, m=1: "" if v is None else round(v * m, 4)
    append_csv("market.csv",
               ["time_utc", "symbol", "price", "chg_1d_pct", "chg_7d_pct", "chg_30d_pct", "chg_90d_pct", "volatility_annual_pct",
                "rsi14", "vs_100d_avg_pct", "from_90d_high_pct", "from_90d_low_pct", "volume_usd_today", "volume_usd_avg30"],
               [[iso(now), sym, m.get("price"), r4(m.get("chg_1d"), 100), r4(m.get("chg_7d"), 100), r4(m.get("chg_30d"), 100),
                 r4(m.get("chg_90d"), 100), r4(m.get("vol_annual"), 100), r4(m.get("rsi14")), r4(m.get("vs_sma100"), 100),
                 r4(m.get("from_high_90d"), 100), r4(m.get("from_low_90d"), 100), r4(m.get("volume_usd_today")), r4(m.get("volume_usd_avg30"))]
                for sym, m in state.get("market", {}).items()])
    g = state.get("global")
    if g:
        append_csv("global.csv", ["time_utc", "total_market_cap_usd", "total_volume_usd", "btc_dominance_pct", "eth_dominance_pct",
                                  "market_cap_change_24h_pct", "fear_greed"],
                   [[iso(now), g.get("mcap"), g.get("volume"), g.get("btc_dom"), g.get("eth_dom"), g.get("mcap_chg_24h"), fng]])
    append_csv("news.csv", ["first_seen_utc", "source", "title", "link"],
               [[iso(n[0]), n[1], n[2], n[3]] for n in fresh_news])


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, separators=(",", ":"))
    os.replace(tmp, STATE_PATH)


def run_once():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    now = int(time.time())
    state = load_state(cfg, now)
    n_before = len(state["trades"])
    t0, e0 = state.get("trade_seq", 0), state.get("event_seq", 0)
    for i, t in enumerate(state["trades"]):       # ids for trades saved by an older version
        t.setdefault("id", 0)
    market = fetch_market(cfg)
    step(state, cfg, market, now)
    fresh = state.pop("_fresh_news", [])
    if state["prices"]:
        write_logs(state, cfg, now, t0, e0, fresh)
    save_state(state)
    total = sum(sl["equity"] for sl in state["sleeves"].values())
    print(f"[mizan] equity ${total:,.2f} | new trades {len(state['trades']) - n_before} | "
          f"drawdown {state['risk']['dd'] * 100:.1f}% | caution {state['caution']['active']} | errors {len(state['errors'])}")
    for e in state["errors"]:
        print("  warn:", e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", type=int, default=0, help="seconds between runs (local use)")
    ap.add_argument("--reset", action="store_true")
    a = ap.parse_args()
    if a.reset and os.path.exists(STATE_PATH):
        os.remove(STATE_PATH)
        print("[mizan] state reset")
    while True:
        try:
            run_once()
        except Exception as e:
            print("[mizan] run failed:", e, file=sys.stderr)
            if not a.loop:
                sys.exit(1)
        if not a.loop:
            break
        time.sleep(a.loop)


if __name__ == "__main__":
    main()
