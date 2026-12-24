#!/usr/bin/env python3
"""History test of the sniper's rule on real hourly prices (BTC and ETH from January 2020, SOL from mid-2021).

Two views of the same rule are saved to data/sniper_bt.json:
  each     every signal on every coin taken on its own, no leverage: is there an edge at all?
  account  one $10,000 account exactly like the live sniper: up to two trades at once (the
           strongest signals win), each 3.5x the balance and shrunk when its stop would cost
           more than 12%, profits and losses compound

Fills are at the next hour's opening price, costs are 0.065% each side plus funding (real
rates from May 2023, the usual 0.01% per 8 hours before that), and inside a candle the stop
is assumed to be hit first. The rule was chosen on 2020-2023; 2024 onward is data it had
never seen. Runs on GitHub when this file changes; the live sniper never reads this file.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mizan as mz  # noqa: E402
import sniper as sn  # noqa: E402

T0 = 1572566400                      # 2019-11-01: two months of warm-up before the first trade
FIRST = 1577836800                   # 2020-01-01
SPLIT = 1704067200                   # 2024-01-01: the rule was chosen on data before this date
WARM = 800                           # hours used only to measure "normal"
FLAT_FUNDING = 0.0001 / 8            # per hour, where no real funding history exists
EDGE = 0.02                          # how close to a threshold counts as "on the edge" in the fragility check


def history(sym, t0, t1):
    rows, s = {}, t0
    while s < t1:
        e = min(t1, s + 299 * 3600)
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        for k in range(4):
            try:
                d = mz.fetch_json(f"https://api.exchange.coinbase.com/products/{sym}-USD/candles?granularity=3600&start={iso(s)}&end={iso(e)}", tries=2)
                for r in d:
                    rows[int(r[0])] = [int(r[0]), float(r[3]), float(r[2]), float(r[1]), float(r[4]), float(r[5])]
                break
            except Exception as ex:
                print(f"  {sym} {iso(s)[:10]}: retry ({str(ex)[:50]})")
                time.sleep(2)
        s += 300 * 3600
        time.sleep(0.12)
    return [rows[k] for k in sorted(rows)]


def funding(sym, t0):
    out, t = {}, max(t0, 1683849600) * 1000
    import flow as fl
    for _ in range(200):
        try:
            r = fl.hl({"type": "fundingHistory", "coin": sym, "startTime": t})
        except Exception:
            break
        if not r:
            break
        for x in r:
            out[int(x["time"]) // 3600000 * 3600] = float(x["fundingRate"])
        if len(r) < 500:
            break
        t = int(r[-1]["time"]) + 1
        time.sleep(0.5)
    return out


def signals(rows, fund, tol=0.0):
    """Every trade the rule would take on one coin, ignoring the others. Same definitions as bot/sniper.py.
    tol tightens (positive) or loosens (negative) every threshold by that share (a quarter of it for price against
    its average, where 2% would be far from the line), for the fragility check only."""
    n, atr, ema, a, out, busy = len(rows), [0.0] * len(rows), [0.0] * len(rows), 0.0, [], -1
    k, ema[0] = 2 / (sn.TREND_H + 1), rows[0][4]
    for i in range(1, n):
        tr = max(rows[i][2] - rows[i][3], abs(rows[i][2] - rows[i - 1][4]), abs(rows[i][3] - rows[i - 1][4])) / rows[i - 1][4]
        a = (a * (i - 1) + tr) / i if i < 25 else a + (tr - a) / 24
        atr[i] = a
        ema[i] = rows[i][4] * k + ema[i - 1] * (1 - k)
    vsum = sum(r[5] for r in rows[WARM - 48:WARM])
    for i in range(WARM, n - sn.HOLD_H - 2):
        va = vsum / 48
        vsum += rows[i][5] - rows[i - 48][5]
        if rows[i][0] < FIRST or (busy >= 0 and rows[i + 1][0] - busy <= sn.HOLD_H * 3600):
            continue
        move = (rows[i][4] / rows[i - 1][4] - 1) / atr[i - 1] if atr[i - 1] else 0
        vol = rows[i][5] / va if va else 0
        if not (move > sn.MOVE_ATR * (1 + tol) and vol > sn.VOL_X * (1 + tol) and rows[i][4] > ema[i] * (1 + tol / 4) and time.gmtime(rows[i][0]).tm_wday < 5):
            continue
        past = sorted(atr[j] for j in range(i - sn.CALM_H, i, 12))
        if not atr[i - 1] < past[len(past) // 2] * (1 - tol):
            continue
        e = rows[i + 1][1]
        stop, x, why, f, j = e * (1 - sn.STOP_ATR * atr[i]), None, "time", 0.0, i + 1
        while j <= i + sn.HOLD_H:
            f += fund.get(rows[j][0], FLAT_FUNDING)
            if rows[j][3] <= stop:
                x, why = min(stop, rows[j][1]), "stop"
                break
            j += 1
        if x is None:
            j = i + sn.HOLD_H
            x = rows[j][4]
        busy = rows[i + 1][0]
        out.append({"t": rows[i + 1][0], "t_out": rows[j][0] + 3600, "entry": e, "exit": x, "why": why,
                    "ret": x / e - 1 - 2 * sn.COST - f, "move": round(move, 2), "vol": round(vol, 2),
                    "dist": sn.STOP_ATR * atr[i]})
    return out


def account(each, lev, slots, cap):
    """Replay the signals through one account in time order: at most `slots` trades open, one per coin, each sized
    lev x the balance at entry and shrunk when its stop would cost more than `cap` of the balance."""
    eq, peak, dd, taken, open_, curve = sn.START, sn.START, 0.0, [], [], []

    def settle(until):
        nonlocal eq, peak, dd
        for x in sorted([o for o in open_ if o["t_out"] <= until], key=lambda o: o["t_out"]):
            open_.remove(x)
            eq = max(0.0, eq + x["pnl"])
            peak = max(peak, eq)
            dd = max(dd, 1 - eq / peak)
            x["equity"] = round(eq, 2)
            curve.append([x["t_out"], round(eq, 2)])
    for s in each:
        settle(s["t"])
        if len(open_) >= slots or any(o["coin"] == s["coin"] for o in open_) or eq <= 100:
            continue
        use = min(lev, cap / s["dist"]) if cap and s["dist"] > 0 else lev
        x = dict(s, lev=round(use, 2), pnl=round(eq * use * max(-1 / use, s["ret"]), 2))
        open_.append(x)
        taken.append(x)
    settle(float("inf"))
    return {"final": round(eq, 2), "max_dd": round(dd, 4), "taken": taken, "curve": curve,
            "worst": round(min((x["pnl"] / (x["equity"] - x["pnl"]) for x in taken if x["equity"] != x["pnl"]), default=0), 4)}


def stats(tr):
    n = len(tr)
    if n < 2:
        return {"n": n}
    m = sum(x["ret"] for x in tr) / n
    sd = (sum((x["ret"] - m) ** 2 for x in tr) / (n - 1)) ** 0.5
    return {"n": n, "avg": round(m, 5), "t": round(m / sd * n ** 0.5, 2) if sd else None,
            "win": round(sum(1 for x in tr if x["ret"] > 0) / n, 3), "worst": round(min(x["ret"] for x in tr), 4),
            "best": round(max(x["ret"] for x in tr), 4)}


def run(data=None, fund=None, out_path=None):
    now = int(time.time()) // 3600 * 3600
    if data is None:
        data = {c: history(c, T0, now) for c in sn.COINS}
        fund = {c: funding(c, T0) for c in sn.COINS}
    each = []
    for c in sn.COINS:
        print(f"  {c}: {len(data[c])} hours, {len(fund.get(c, {}))} funding hours")
        for x in signals(data[c], fund.get(c, {})):
            each.append(dict(x, coin=c))
    each.sort(key=lambda x: (x["t"], -x["move"]))
    yr = lambda x: time.gmtime(x["t"]).tm_year
    res = {"generated": int(time.time()), "from": FIRST, "to": data["BTC"][-1][0], "split": SPLIT,
           "rule": {"move": sn.MOVE_ATR, "vol": sn.VOL_X, "hold_h": sn.HOLD_H, "stop": sn.STOP_ATR, "lev": sn.LEV, "slots": sn.SLOTS,
                    "loss_cap": sn.LOSS_CAP, "cost_side": sn.COST},
           "each": dict(stats(each), train=stats([x for x in each if x["t"] < SPLIT]), test=stats([x for x in each if x["t"] >= SPLIT]),
                        years={str(y): stats([x for x in each if yr(x) == y]) for y in sorted({yr(x) for x in each})},
                        coins={c: stats([x for x in each if x["coin"] == c]) for c in sn.COINS})}
    acc = account(each, sn.LEV, sn.SLOTS, sn.LOSS_CAP)
    taken, eq, dd = acc["taken"], acc["final"], acc["max_dd"]
    years = {}
    for x in sorted(taken, key=lambda x: x["t_out"]):
        y = years.setdefault(str(time.gmtime(x["t_out"]).tm_year), {"n": 0, "pnl": 0.0, "end": 0})
        y["n"] += 1
        y["pnl"] = round(y["pnl"] + x["pnl"], 2)
        y["end"] = x["equity"]
    res["account"] = dict(stats(taken), start=sn.START, final=eq, max_dd=dd, years=years, curve=[[res["from"], sn.START]] + acc["curve"],
                          worst_usd=min((x["pnl"] for x in taken), default=0), worst_pct=acc["worst"],
                          stops=sum(1 for x in taken if x["why"] == "stop"), capped=sum(1 for x in taken if x["lev"] < sn.LEV - 0.005))
    res["levs"] = {}                                    # other ways to size the same signals, to show what each choice buys
    for name, (lev, slots, cap) in {"now": (sn.LEV, sn.SLOTS, sn.LOSS_CAP), "before": (5, 1, None), "nocap": (sn.LEV, sn.SLOTS, None),
                                    "safer": (2.5, 2, 0.08), "bolder": (5, 2, 0.12), "one": (sn.LEV, 1, sn.LOSS_CAP)}.items():
        a = account(each, lev, slots, cap)
        res["levs"][name] = {"lev": lev, "slots": slots, "cap": cap, "n": len(a["taken"]), "final": a["final"], "max_dd": a["max_dd"], "worst": a["worst"]}
    # How fragile is the headline? One trade sitting on the edge of a threshold can appear or vanish when the exchange
    # revises an old candle, and with profits reinvested that moves the final figure a lot. So: rerun with every threshold
    # 2% tighter and 2% looser, and once more without the single best trade, and publish the range.
    frag, key = {"tol": EDGE}, lambda x: (x["t"], x["coin"])
    for name, tol in (("strict", EDGE), ("loose", -EDGE)):
        ev = sorted((dict(x, coin=c) for c in sn.COINS for x in signals(data[c], fund.get(c, {}), tol)), key=lambda x: (x["t"], -x["move"]))
        a, st = account(ev, sn.LEV, sn.SLOTS, sn.LOSS_CAP), stats(ev)
        frag[name] = {"signals": len(ev), "n": len(a["taken"]), "final": a["final"], "max_dd": a["max_dd"], "avg": st.get("avg"), "t": st.get("t"), "win": st.get("win")}
        frag[name + "_keys"] = {key(x) for x in ev}
    row = lambda x: [x["t"], x["coin"], round(x["ret"], 5)]
    frag["edge_in"] = [row(x) for x in each if key(x) not in frag["strict_keys"]]          # counted, but within 2% of not counting
    frag["edge_out"] = [row(x) for x in sorted((dict(x, coin=c) for c in sn.COINS for x in signals(data[c], fund.get(c, {}), -EDGE)), key=lambda x: x["t"])
                        if key(x) not in {key(y) for y in each}]                             # missed by less than 2%
    del frag["strict_keys"], frag["loose_keys"]
    if taken:
        best = max(taken, key=lambda x: x["pnl"] / (x["equity"] - x["pnl"]) if x["equity"] != x["pnl"] else 0)
        a = account([x for x in each if key(x) != key(best)], sn.LEV, sn.SLOTS, sn.LOSS_CAP)
        frag["no_best"] = {"t": best["t"], "coin": best["coin"], "ret": round(best["ret"], 5), "final": a["final"], "max_dd": a["max_dd"], "n": len(a["taken"])}
    finals = [eq, frag["strict"]["final"], frag["loose"]["final"]]
    frag["low"], frag["high"] = min(finals), max(finals)
    res["fragile"] = frag
    res["trades"] = [[x["t"], x["coin"], round(x["entry"], 4), round(x["exit"], 4), round(x["ret"], 5), x["why"], x["move"], x["vol"],
                      x["pnl"], x["equity"], x["lev"]] for x in taken]
    out_path = out_path or os.path.join(mz.DATA_DIR, "sniper_bt.json")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(res, f, separators=(",", ":"))
    print(f"each: {res['each']['n']} trades avg {res['each'].get('avg')} t {res['each'].get('t')} | "
          f"account: {len(taken)} trades ${sn.START:,.0f} -> ${eq:,.0f} max drawdown {dd * 100:.0f}% | "
          f"range ${frag['low']:,.0f} to ${frag['high']:,.0f}, {len(frag['edge_in'])} counted on the edge, {len(frag['edge_out'])} missed by a hair")
    return res


if __name__ == "__main__":
    run()
