#!/usr/bin/env python3
"""History test: how would the three rule-based portfolios have done in past years?

It replays real daily prices through the SAME engine the live bot uses (bot/mizan.py),
one day at a time, with the same fees and slippage. Each day's decisions use only
candles that were already finished, and orders fill at the NEXT day's opening price.

What it cannot include: the AI desk (there is no way to replay past news and whale
positions honestly), real funding rates (a flat estimate is used) and coins before
they were listed. Nothing was tuned on this data: the settings come from published
research, so there is no "in-sample" part to hide. Past results are not a forecast.

Runs on its own (GitHub Actions) and writes data/backtest.json. The live experiment
never reads or is changed by it.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mizan as mz  # noqa: E402

DAY = 86400
START = "2022-01-01"
WARMUP_DAYS = 400              # history loaded before START so the slow trend models have data


def ts(day):
    import calendar
    return calendar.timegm(time.strptime(day, "%Y-%m-%d"))


def coinbase_history(sym, since):
    """Daily candles (t, close, volume, open, high, low) from Coinbase, oldest first."""
    rows, end = {}, int(time.time()) // DAY * DAY + DAY
    while end > since:
        start = max(since, end - 300 * DAY)
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        try:
            d = mz.fetch_json(f"https://api.exchange.coinbase.com/products/{sym}-USD/candles?granularity=86400"
                              f"&start={iso(start)}&end={iso(end)}")
        except Exception as e:
            print(f"  {sym}: stopped at {iso(end)[:10]} ({str(e)[:60]})")
            break
        for r in d:
            rows[int(r[0])] = (int(r[0]), float(r[4]), float(r[5]), float(r[3]), float(r[2]), float(r[1]))
        end = start
        time.sleep(0.2)
    out = [rows[k] for k in sorted(rows)]
    # keep only the latest unbroken stretch (some coins were suspended for a while)
    cut = 0
    for i in range(1, len(out)):
        if out[i][0] - out[i - 1][0] > 3 * DAY:
            cut = i
    return out[cut:]


def fng_history():
    try:
        d = mz.fetch_json("https://api.alternative.me/fng/?limit=0")
        return {int(r["timestamp"]) // DAY * DAY: int(r["value"]) for r in d["data"]}
    except Exception as e:
        print("  fear & greed history unavailable:", str(e)[:80])
        return {}


def simulate(cfg, hist, fng, t0, t1):
    """Replay days t0..t1. Returns [(t, equity, btc_hold)] and the final state."""
    by_day = {s: {r[0]: i for i, r in enumerate(rows)} for s, rows in hist.items()}
    state = mz.new_state(cfg, t0)
    curve, fvals = [], []
    for day in range(t0, t1, DAY):
        nxt = day + DAY
        daily = {}
        for s, rows in hist.items():
            i, j = by_day[s].get(day), by_day[s].get(nxt)
            if i is None or j is None:
                continue                                   # not listed (or no data) on this day
            o = rows[j][3]                                 # tomorrow's open: where today's decision is filled
            daily[s] = rows[max(0, i - 420):i + 1] + [(nxt, o, 0.0, o, o, o)]
        if "BTC" not in daily:
            continue
        if day in fng:
            fvals.append(fng[day])
        market = {"daily": daily, "errors": [], "news": [], "funding": {}, "global": None,
                  "fng": (fvals[-1], day) if fvals else None, "fng_hist": fvals[-30:]}
        mz.step(state, cfg, market, nxt + 60)
        state["trades"] = state["trades"][-50:]            # keep memory small; totals are kept below
        row = state["equity"][-1]
        curve.append((nxt, row[1], row[2]))
        state["equity"] = state["equity"][-5:]
    return curve, state


def metrics(points):
    """points: [(t, value)] daily."""
    if len(points) < 30:
        return None
    v0, peak, dd = points[0][1], points[0][1], 0.0
    rets, years = [], {}
    for (ta, a), (tb, b) in zip(points, points[1:]):
        rets.append(b / a - 1)
        peak = max(peak, b)
        dd = max(dd, 1 - b / peak)
        y = time.gmtime(tb).tm_year
        years.setdefault(y, [a, b])[1] = b
    n = len(rets)
    m = sum(rets) / n
    sd = (sum((r - m) ** 2 for r in rets) / (n - 1)) ** 0.5
    span = (points[-1][0] - points[0][0]) / (365.25 * DAY)
    total = points[-1][1] / v0 - 1
    return {"total": round(total, 4), "cagr": round((1 + total) ** (1 / span) - 1, 4) if total > -1 else -1,
            "max_dd": round(dd, 4), "sharpe": round(m / sd * 365 ** 0.5, 2) if sd else None,
            "t": round(m / sd * n ** 0.5, 2) if sd else None,
            "years": {str(y): round(b / a - 1, 4) for y, (a, b) in sorted(years.items())},
            "curve": [[t, round(v, 2)] for i, (t, v) in enumerate(points) if i % 7 == 0 or i == len(points) - 1]}


def run(hist=None, fng=None, start=START, out_path=None):
    with open(mz.CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    t0 = ts(start)
    symbols = sorted({s for p in cfg["portfolios"].values() for sl in p["sleeves"].values()
                      for s in list(sl.get("assets", [])) + list(sl.get("weights", {})) + ([sl["asset"]] if sl.get("asset") else [])})
    if hist is None:
        hist = {}
        for s in symbols:
            rows = coinbase_history(s, t0 - WARMUP_DAYS * DAY)
            if rows:
                hist[s] = rows
                print(f"  {s}: {len(rows)} days from {time.strftime('%Y-%m-%d', time.gmtime(rows[0][0]))}")
    fng = fng_history() if fng is None else fng
    t1 = max(r[-1][0] for r in hist.values())
    res = {"generated": int(time.time()), "start": t0, "end": t1, "fee_pct": cfg["fee_pct"], "slippage_pct": cfg["slippage_pct"],
           "listed": {s: hist[s][0][0] for s in hist}, "books": {}}
    bench = None
    for pid, pc in cfg["portfolios"].items():
        bcfg = dict(cfg, sleeves=pc["sleeves"], risk=pc["risk"], name=pid)
        curve, state = simulate(bcfg, hist, fng, t0, t1)
        m = metrics([(t, v) for t, v, _ in curve])
        if not m:
            continue
        m["trades"] = state.get("trade_seq", 0)
        m["fees"] = round(sum(sl.get("fees", 0) for sl in state["sleeves"].values()), 2)
        res["books"][pid] = m
        bench = bench or metrics([(t, b) for t, _, b in curve])
        print(f"  {pid}: total {m['total'] * 100:+.1f}%  max drawdown -{m['max_dd'] * 100:.1f}%  Sharpe {m['sharpe']}  trades {m['trades']}")
    res["bench"] = bench
    out_path = out_path or os.path.join(mz.DATA_DIR, "backtest.json")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(res, f, separators=(",", ":"))
    return res


if __name__ == "__main__":
    run()
