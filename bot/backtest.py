#!/usr/bin/env python3
"""History test: how would the three rule-based portfolios have done in past years?

It replays real daily prices through the SAME engine the live bot uses (bot/mizan.py),
one day at a time, with the same fees and slippage. Each day's decisions use only
candles that were already finished, and orders fill at the NEXT day's opening price.

What it cannot include: the AI desk (there is no way to replay past news and whale
positions honestly), real funding rates (a flat estimate is used) and coins before
they were listed. Nothing was tuned on this data: the settings come from published
research, so there is no "in-sample" part to hide. Past results are not a forecast.

Every part of every portfolio (trend, weekly buys, hold, sentiment, long/short) is then
put through five checks, and the verdict rule below was fixed BEFORE looking at results:

  1. stress       the whole replay again with slippage doubled
  2. random       the same position sizes and holding periods at 300 random times:
                  does the timing beat chance?
  3. best month   the result with its single best month removed
  4. regimes      result in rising, falling and sideways markets, and in high volatility
  5. funding      real hourly funding rates for the leveraged part (Hyperliquid, from 2023)

  PASS   stressed result above zero, timing better than 80% of random, still positive
         without the best month
  BLOCK  stressed result at or below zero AND timing worse than half of random
  WATCH  anything in between
  Parts that simply hold coins (hold, weekly buys, cash) make no timing claim and get no verdict.

Runs on its own (GitHub Actions) and writes data/backtest.json. The live experiment
never reads or is changed by it.
"""
import json
import os
import random
import sys
import time
import urllib.request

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


TIMING = ("trend", "longshort", "sentiment")       # parts that claim to pick their moments


def funding_history(coins, since, budget=300):
    """Real funding on Hyperliquid perps: {coin: {day: mean hourly rate}}. Stops politely when out of time."""
    out, deadline = {}, time.time() + budget
    for coin in coins:
        days, t = {}, since * 1000
        while time.time() < deadline:
            try:
                req = urllib.request.Request("https://api.hyperliquid.xyz/info",
                                             data=json.dumps({"type": "fundingHistory", "coin": coin, "startTime": t}).encode(),
                                             headers={"Content-Type": "application/json", "User-Agent": "mizan-paper-bot/1.0"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    rows = json.loads(r.read().decode("utf-8"))
            except Exception as e:
                print(f"  funding {coin}: stopped ({str(e)[:60]})")
                break
            if not rows:
                break
            for x in rows:
                days.setdefault(int(x["time"]) // 1000 // DAY * DAY, []).append(float(x["fundingRate"]))
            if len(rows) < 500:
                break
            t = int(rows[-1]["time"]) + 1
            time.sleep(0.12)
        if days:
            out[coin] = {d: sum(v) / len(v) for d, v in days.items()}
            print(f"  funding {coin}: {len(days)} days from {time.strftime('%Y-%m-%d', time.gmtime(min(days)))}")
    return out


def simulate(cfg, hist, fng, t0, t1, funding=None, detail=False):
    """Replay days t0..t1. Returns [(t, equity, btc_hold)] and the final state (plus per-part records when detail)."""
    by_day = {s: {r[0]: i for i, r in enumerate(rows)} for s, rows in hist.items()}
    state = mz.new_state(cfg, t0)
    curve, fvals = [], []
    rec = {"eq": {}, "w": {}, "px": [], "pnl": {}}
    seen = 0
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
        fund = {c: d[day] for c, d in (funding or {}).items() if day in d}
        market = {"daily": daily, "errors": [], "news": [], "funding": fund, "global": None,
                  "fng": (fvals[-1], day) if fvals else None, "fng_hist": fvals[-30:]}
        mz.step(state, cfg, market, nxt + 60)
        if detail:
            px = state["prices"]
            rec["px"].append({s: px[s] for s in daily})
            for tr in state["trades"]:
                if tr.get("id", 0) > seen and tr.get("pnl") is not None:
                    rec["pnl"].setdefault(tr["sleeve"], []).append(tr["pnl"])
            for sid, sl in state["sleeves"].items():
                e = sl["equity"]
                rec["eq"].setdefault(sid, []).append(e)
                w = {s: p["qty"] * px.get(s, 0.0) / e for s, p in sl["pos"].items()} if e > 0 else {}
                if e > 0:
                    for s, p in sl.get("perp", {}).items():
                        w[s] = w.get(s, 0.0) + p["qty"] * px.get(s, p["entry"]) / e
                rec["w"].setdefault(sid, []).append(w)
        seen = state.get("trade_seq", 0)
        state["trades"] = state["trades"][-50:]            # keep memory small; totals are kept below
        row = state["equity"][-1]
        curve.append((nxt, row[1], row[2]))
        state["equity"] = state["equity"][-5:]
    if detail:
        state["_rec"] = rec
    return curve, state


def gross_path(w, px, shift=0):
    """Total return of holding yesterday's weights through today's price change, weights moved `shift` days in time."""
    n, v = len(w), 1.0
    for i in range(n - 1):
        wi, r = w[(i + shift) % n], 0.0
        for s, x in wi.items():
            a, b = px[i].get(s), px[i + 1].get(s)
            if a and b:
                r += x * (b / a - 1)
        v *= max(0.0, 1 + r)
    return v - 1


def regimes(px):
    """A label per day from BTC alone, using only prices up to that day: up / down / range, and high volatility."""
    btc = [p.get("BTC") for p in px]
    lab, hv, vols = [], [], []
    for i in range(len(btc)):
        r60 = btc[i] / btc[i - 60] - 1 if i >= 60 and btc[i - 60] else 0.0
        lab.append("up" if r60 > 0.20 else "down" if r60 < -0.20 else "range")
        if i >= 30:
            rs = [btc[j] / btc[j - 1] - 1 for j in range(i - 29, i + 1)]
            m = sum(rs) / 30
            vols.append((sum((x - m) ** 2 for x in rs) / 29) ** 0.5)
            past = sorted(vols[-365:])
            hv.append(len(past) >= 90 and vols[-1] >= past[int(len(past) * 2 / 3)])
        else:
            hv.append(False)
    return lab, hv


def part_report(sid, eq, eq_stress, w, px, pnls, times, rng):
    n = len(eq)
    rets = [eq[i + 1] / eq[i] - 1 if eq[i] > 0 else 0.0 for i in range(n - 1)]
    out = {"total": round(eq[-1] / eq[0] - 1, 4), "stress": round(eq_stress[-1] / eq_stress[0] - 1, 4)}
    m = sum(rets) / len(rets)
    sd = (sum((r - m) ** 2 for r in rets) / (len(rets) - 1)) ** 0.5
    out["t"] = round(m / sd * len(rets) ** 0.5, 2) if sd > 0 else None
    peak, dd = eq[0], 0.0
    for v in eq:
        peak = max(peak, v)
        dd = max(dd, 1 - v / peak) if peak > 0 else dd
    out["max_dd"] = round(dd, 4)
    months = {}
    for i, r in enumerate(rets):                              # 3) without the best month
        k = time.strftime("%Y-%m", time.gmtime(times[i + 1]))
        months[k] = (1 + months.get(k, 0.0)) * (1 + r) - 1
    best = max(months, key=months.get)
    v = 1.0
    for k, r in months.items():
        if k != best:
            v *= 1 + r
    out["ex_best_month"], out["best_month"] = round(v - 1, 4), best
    lab, hv = regimes(px)                                     # 4) by market regime (label known before the day)
    reg = {}
    for i, r in enumerate(rets):
        for key in (lab[i], "hivol" if hv[i] else None):
            if key:
                a = reg.setdefault(key, [0.0, 0])
                a[0] += r
                a[1] += 1
    out["regimes"] = {k: {"ann": round(a[0] / a[1] * 365, 4), "days": a[1]} for k, a in reg.items()}
    closed = pnls or []
    out["closed"] = len(closed)
    tot = sum(closed)
    out["best_trade_share"] = round(max(closed) / tot, 3) if len(closed) >= 5 and tot > 0 else None
    if sid in TIMING:
        actual = gross_path(w, px)                            # 2) same sizes and holding periods at random times
        sims = sorted(gross_path(w, px, rng.randrange(30, max(31, n - 30))) for _ in range(300))
        out["gross"] = round(actual, 4)
        out["rand_median"] = round(sims[len(sims) // 2], 4)
        out["rand_pct"] = round(sum(1 for x in sims if x < actual) / len(sims) * 100)
        why = []
        if out["stress"] <= 0:
            why.append("stress")
        if out["rand_pct"] < 80:
            why.append("random")
        if out["ex_best_month"] <= 0:
            why.append("month")
        out["why"] = why
        out["verdict"] = "PASS" if not why else "BLOCK" if out["stress"] <= 0 and out["rand_pct"] < 50 else "WATCH"
    else:
        out["verdict"] = "HOLD"
    return out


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


def run(hist=None, fng=None, start=START, out_path=None, funding=None):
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
    perp_coins = sorted({s for p in cfg["portfolios"].values() for k, sl in p["sleeves"].items() if k == "longshort" for s in sl["assets"]})
    if funding is None:
        funding = funding_history(perp_coins, t0)
    t1 = max(r[-1][0] for r in hist.values())
    res = {"generated": int(time.time()), "start": t0, "end": t1, "fee_pct": cfg["fee_pct"], "slippage_pct": cfg["slippage_pct"],
           "listed": {s: hist[s][0][0] for s in hist}, "books": {}, "parts": {},
           "funding_from": min((min(d) for d in funding.values()), default=None), "random_runs": 300}
    bench = None
    rng = random.Random(20261211)
    for pid, pc in cfg["portfolios"].items():
        bcfg = dict(cfg, sleeves=pc["sleeves"], risk=pc["risk"], name=pid)
        curve, state = simulate(bcfg, hist, fng, t0, t1, funding, detail=True)
        m = metrics([(t, v) for t, v, _ in curve])
        if not m:
            continue
        scurve, sstate = simulate(dict(bcfg, slippage_pct=cfg["slippage_pct"] * 2), hist, fng, t0, t1, funding, detail=True)
        m["stress"] = round(scurve[-1][1] / scurve[0][1] - 1, 4)
        rec, srec, times = state.pop("_rec"), sstate.pop("_rec"), [c[0] for c in curve]
        res["parts"][pid] = {sid: part_report(sid, rec["eq"][sid], srec["eq"][sid], rec["w"][sid], rec["px"], rec["pnl"].get(sid), times, rng)
                             for sid in rec["eq"] if len(rec["eq"][sid]) == len(times) and rec["eq"][sid][0] > 0}
        for sid, r in res["parts"][pid].items():
            r["alloc"] = pc["sleeves"][sid]["alloc"]
            print(f"    {pid}/{sid}: {r['total'] * 100:+.1f}%  stressed {r['stress'] * 100:+.1f}%  vs random {r.get('rand_pct', '-')}  -> {r['verdict']}")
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
