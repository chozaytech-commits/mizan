#!/usr/bin/env python3
"""The sniper: a separate $10,000 paper account that trades rarely, with leverage, and gets out fast.

The rule was not invented, it was the only short-term setup that survived a test on real
hourly prices of BTC, ETH and SOL from January 2023 to December 2026 (settings chosen on
data up to June 2025, then checked on the later data they had never seen):

  WHEN   an hourly candle closes UP by at least 4 times the normal hourly move, on at
         least 3 times the normal volume: a real shock with real money behind it
  DO     buy with 5x leverage as soon as it is seen, hold 4 hours, then sell
  STOP   3 normal hourly moves below the entry (about 3% on the coin, 15% of the account)

In the test this happened about 22 times a year and made +0.61% per trade after costs
(t = 2.7, 55% winners, positive in each year and each coin; +0.76% on the data used to
choose the settings, +0.38% on the unseen data). What did NOT survive the same test:
several trend signals agreeing at once, breakouts, buying dips, fading the funding rate,
and the mirror trade (selling after a crash). The edge is small, recent results are
weaker, and it shrinks if the entry is late. Treat it as an experiment.

Whales, order book and the AI desk have no history to test against, so they do not
decide anything here: they are written down next to each trade to be studied later.

Runs on its own after the main bot and keeps its own file (data/sniper.json).
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mizan as mz  # noqa: E402

COINS = ("BTC", "ETH", "SOL")
START = 10_000.0
MOVE_ATR, VOL_X = 4.0, 3.0            # the trigger
HOLD_H, STOP_ATR, LEV = 4, 3.0, 5     # the trade
COST = 0.00045 + 0.0002               # taker fee + slippage, each side, on the position size
EARLY = 50 * 60                       # a candle this old (seconds) is judged without waiting for its close
FRESH = 25 * 60                       # a closed candle older than this is too late to chase
PATH = os.path.join(mz.DATA_DIR, "sniper.json")
RESEARCH = {"from": "2023-01", "to": "2026-12", "trades": 89, "per_year": 22, "avg": 0.0061, "t": 2.71, "win": 0.55,
            "train": {"n": 55, "avg": 0.0076}, "test": {"n": 34, "avg": 0.0038}, "worst": -0.0355,
            "years": {"2023": 0.0052, "2024": 0.0049, "2025": 0.0126, "2026": 0.0014},
            "lev5_maxdd": 0.44, "late_1h_test": -0.0029,
            "failed": ["confluence", "breakout", "dip", "funding", "short"]}


def candles(sym):
    """Hourly candles, oldest first: [t, open, high, low, close, volume]. The last one is still forming."""
    d = mz.fetch_json(f"https://api.exchange.coinbase.com/products/{sym}-USD/candles?granularity=3600", tries=2)
    return sorted([[int(r[0]), float(r[3]), float(r[2]), float(r[1]), float(r[4]), float(r[5])] for r in d])


def measure(rows, i):
    """Normal hourly move (smoothed true range, as a fraction) and normal volume, known BEFORE candle i."""
    a = 0.0
    for j in range(1, i):
        tr = max(rows[j][2] - rows[j][3], abs(rows[j][2] - rows[j - 1][4]), abs(rows[j][3] - rows[j - 1][4])) / rows[j - 1][4]
        a = (a * (j - 1) + tr) / j if j < 25 else a + (tr - a) / 24
    vol = sum(r[5] for r in rows[i - 48:i]) / 48
    return a, vol


def reading(rows, now):
    """How strong is the newest usable candle? Returns None when there is not enough history."""
    if len(rows) < 120:
        return None
    i = len(rows) - 1                                   # the forming candle
    if now - rows[i][0] < EARLY:                        # too young: look at the last closed one
        i -= 1
    atr, vol = measure(rows, i)
    if atr <= 0 or vol <= 0:
        return None
    c = rows[i]
    return {"t": c[0], "move": (c[4] / rows[i - 1][4] - 1) / atr, "vol": c[5] / vol, "atr": atr, "px": rows[-1][4],
            "age": now - (c[0] + 3600)}


def funding_paid(coin, t0, t1):
    try:
        import flow as fl
        rows = fl.hl({"type": "fundingHistory", "coin": coin, "startTime": int(t0 * 1000)}, tries=2)
        return sum(float(r["fundingRate"]) for r in rows if int(r["time"]) / 1000 <= t1)
    except Exception:
        return 0.0001 * (t1 - t0) / 3600 / 8            # no data: assume the usual small cost


def context():
    """What the other desks saw at this moment. Recorded only."""
    try:
        with open(mz.STATE_PATH, encoding="utf-8") as f:
            sh = json.load(f)
        out, s = {}, sh.get("shared", {})
        d = (sh.get("ai") or {}).get("directive") or {}
        out["brake"] = [d.get("long"), d.get("short")]
        for c, g in ((s.get("flow") or {}).get("agg") or {}).items():
            out[c + "_whales_long"] = round(g["long"] / ((g["long"] + g["short"]) or 1), 2)
        for c, g in (((s.get("flow") or {}).get("ord") or {}).get("coins") or {}).items():
            out[c + "_orders_buy"] = round(g["buy"] / ((g["buy"] + g["sell"]) or 1), 2)
        for c, b in (s.get("book") or {}).items():
            n = int(round(0.02 / b["step"]))
            bb, aa = sum(b["bids"][:n]), sum(b["asks"][:n])
            out[c + "_book_buy"] = round(bb / ((bb + aa) or 1), 2)
        return out
    except Exception:
        return {}


def step(st, data, now, ctx=None):
    """One pass. data: {coin: hourly rows}. Returns the list of things that happened."""
    did = []
    pos = st.get("pos")
    if pos and pos["coin"] in data:
        rows = data[pos["coin"]]
        px, why = rows[-1][4], None
        for r in rows:                                   # was the stop touched in a candle that began after entry?
            if r[0] >= pos["t"] and r[3] <= pos["stop"]:
                px, why = min(pos["stop"], r[1]), "stop"
                break
        if not why and px <= pos["stop"]:                # or is the price below it right now?
            why = "stop"
        if not why and now >= pos["exit_t"]:
            why = "time"
        if why:
            fund = funding_paid(pos["coin"], pos["t"], now) if ctx is None else 0.0
            ret = px * (1 - COST) / pos["entry"] - 1 - fund      # entry already includes its cost
            pnl = pos["size"] * ret
            st["equity"] = max(0.0, st["equity"] + pnl)
            tr = {"id": len(st["trades"]) + 1, "coin": pos["coin"], "t_in": pos["t"], "t_out": now, "entry": pos["entry"],
                  "exit": px, "size": round(pos["size"]), "ret": round(ret, 5), "pnl": round(pnl, 2), "why": why,
                  "move": pos["move"], "vol": pos["vol"], "equity": round(st["equity"], 2), "ctx": pos.get("ctx", {})}
            st["trades"].append(tr)
            st["pos"] = pos = None
            st["curve"].append([now, round(st["equity"], 2)])
            did.append(("exit", tr))
    radar, best = {}, None
    for c in COINS:
        if c not in data:
            continue
        r = reading(data[c], now)
        if not r:
            continue
        radar[c] = {"move": round(r["move"], 2), "vol": round(r["vol"], 2), "t": r["t"], "px": r["px"]}
        hit = r["move"] >= MOVE_ATR and r["vol"] >= VOL_X and r["age"] <= FRESH
        if hit and st.get("last", {}).get(c) != r["t"] and (best is None or r["move"] > best[1]["move"]):
            best = (c, r)
    st["radar"], st["t"] = radar, now
    if best and not pos and st["equity"] > 100:
        c, r = best
        entry = r["px"] * (1 + COST)
        st["pos"] = {"coin": c, "t": now, "entry": entry, "size": st["equity"] * LEV, "stop": r["px"] * (1 - STOP_ATR * r["atr"]),
                     "exit_t": now + HOLD_H * 3600, "move": round(r["move"], 2), "vol": round(r["vol"], 2),
                     "late_min": round(max(0, r["age"]) / 60), "ctx": context() if ctx is None else ctx}
        did.append(("enter", st["pos"]))
    for c, r in radar.items():                           # a signal is used or skipped once, never chased later
        if r["move"] >= MOVE_ATR and r["vol"] >= VOL_X:
            st.setdefault("last", {})[c] = r["t"]
    return did


def new_state(now):
    return {"version": 1, "started_at": now, "equity": START, "start": START, "pos": None, "trades": [], "curve": [[now, START]],
            "radar": {}, "last": {}, "rule": {"move": MOVE_ATR, "vol": VOL_X, "hold_h": HOLD_H, "stop": STOP_ATR, "lev": LEV},
            "research": RESEARCH}


def run():
    now = int(time.time())
    try:
        with open(PATH, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = new_state(now)
    st["research"], st["rule"] = RESEARCH, {"move": MOVE_ATR, "vol": VOL_X, "hold_h": HOLD_H, "stop": STOP_ATR, "lev": LEV}
    data = {}
    for c in COINS:
        try:
            data[c] = candles(c)
        except Exception as e:
            print(f"  warn: sniper candles {c}: {str(e)[:100]}")
    for kind, x in step(st, data, now):
        if kind == "exit":
            mz.append_csv("sniper_trades.csv", ["id", "coin", "time_in_utc", "time_out_utc", "entry", "exit", "position_usd", "return_on_position",
                                                "pnl_usd", "exit_reason", "move_x_normal", "volume_x_normal", "equity_after", "context"],
                          [[x["id"], x["coin"], mz.iso(x["t_in"]), mz.iso(x["t_out"]), round(x["entry"], 4), round(x["exit"], 4), x["size"], x["ret"],
                            x["pnl"], x["why"], x["move"], x["vol"], x["equity"], json.dumps(x["ctx"], separators=(",", ":"))]])
        print(f"[sniper] {kind}: {json.dumps(x)[:300]}")
    st["trades"] = st["trades"][-200:]
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    with open(PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, separators=(",", ":"))
    print(f"[sniper] equity ${st['equity']:,.0f} | position {st['pos']['coin'] if st['pos'] else 'none'} | "
          + " ".join(f"{c} move {r['move']:+.1f}x vol {r['vol']:.1f}x" for c, r in st["radar"].items()))


if __name__ == "__main__":
    run()
