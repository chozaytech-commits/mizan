"""Offline check: feeds the bot synthetic prices (no network) and verifies the accounting.
   python tests/simulate.py [days] [seed]  -> writes data/state.json for previewing the dashboard."""
import json, math, os, random, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bot"))
import mizan

days = int(sys.argv[1]) if len(sys.argv) > 1 else 60
seed = int(sys.argv[2]) if len(sys.argv) > 2 else 7
random.seed(seed)
cfg = json.load(open(mizan.CONFIG_PATH))
DAY = 86400
end = 1796500000 // DAY * DAY           # fixed "today" so runs are repeatable
t0 = end - days * DAY
hist = 200

def path(p0, drift, vol, n):
    out, p = [], p0
    for _ in range(n):
        p *= math.exp(random.gauss(drift, vol))
        out.append(p)
    return out

n_hours = (hist + days) * 24
hourly = {"BTC": path(60000, 0.00003, 0.006, n_hours),
          "ETH": path(1700, 0.00002, 0.008, n_hours),
          "SOL": path(75, 0.00000, 0.010, n_hours), "XRP": path(1.1, 0.0, 0.011, n_hours)}
start_h = t0 - hist * DAY

def market(now):
    h = min((now - start_h) // 3600, n_hours - 1)
    daily = {}
    for sym, px in hourly.items():
        rows = []
        for d in range(0, h // 24 + 1):
            last = min(d * 24 + 23, h)
            seg = px[d * 24:last + 1]
            rows.append((start_h + d * DAY, px[last], 1000.0 + d, seg[0], max(seg), min(seg)))
        daily[sym] = rows
    day = (now // DAY) * DAY
    r = hourly["BTC"]
    chg = r[h] / r[max(0, h - 24 * 14)] - 1
    fng = max(3, min(97, int(50 + chg * 250 + random.Random(day).gauss(0, 8))))
    news = [("TestWire", f"Sample headline for hour {h}", f"https://example.com/n/{h}")] if h % 6 == 0 else []
    return {"daily": daily, "fng": (fng, day), "errors": [], "news": news, "fng_hist": [fng] * 30,
            "global": {"mcap": 1.9e12, "volume": 9e10, "btc_dom": 58.5, "eth_dom": 9.1, "mcap_chg_24h": -1.2}}

import shutil, tempfile
mizan.DATA_DIR = os.path.join(mizan.ROOT, "data")
for f in ("history.csv", "trades.csv", "events.csv", "news.csv", "market.csv", "global.csv"):
    fp = os.path.join(mizan.DATA_DIR, f)
    if os.path.exists(fp): os.remove(fp)
state = mizan.new_state(cfg, t0)
caution_runs = 0
fee_rate = cfg["fee_pct"] / 100
for now in range(t0, end + 1, 900 * 4):          # one run per hour
    t_seq, e_seq = state["trade_seq"], state["event_seq"]
    mizan.step(state, cfg, market(now), now)
    mizan.write_logs(state, cfg, now, t_seq, e_seq, state.pop("_fresh_news", []))
    caution_runs += state["caution"]["active"]
    total = 0
    for sid, sl in state["sleeves"].items():
        assert sl["cash"] > -1e-6, (sid, sl["cash"])
        for sym, p in sl["pos"].items():
            assert p["qty"] > 0 and p["cost"] >= -1e-6, (sid, sym, p)
        eq = sl["cash"] + sum(p["qty"] * state["prices"][s] for s, p in sl["pos"].items())
        assert abs(eq - sl["equity"]) < 1e-6
        # equity = start + realized + unrealized
        unreal = sum(p["qty"] * state["prices"][s] - p["cost"] for s, p in sl["pos"].items())
        assert abs(sl["start"] + sl["realized"] + unreal - eq) < 1e-4, (sid, sl["start"] + sl["realized"] + unreal, eq)
        total += eq
    assert abs(total - state["equity"][-1][1]) < 0.01
fees = sum(t["fee"] for t in state["trades"])
assert abs(fees - sum(sl["fees"] for sl in state["sleeves"].values())) < 1e-6
assert state["last"]["dca_done"] == min(12, days // 7 + 1), state["last"]
import csv
rows = lambda f: list(csv.reader(open(os.path.join(mizan.DATA_DIR, f), encoding="utf-8")))
assert len(rows("history.csv")) == state["runs"] + 1
assert len(rows("trades.csv")) == state["trade_seq"] + 1 == len(state["trades"]) + 1
assert len(rows("events.csv")) == state["event_seq"] + 1
assert len(rows("market.csv")) == state["runs"] * 4 + 1 and len(rows("global.csv")) == state["runs"] + 1
assert set(state["market"]) == {"BTC", "ETH", "SOL", "XRP"} and state["traded"] == ["BTC", "ETH", "SOL"]
assert all(len(r) == len(rows("history.csv")[0]) for r in rows("history.csv")[:50])
assert len(rows("news.csv")) > 10 and len(state["news"]) <= 200
json.dumps(state)
print("   logs: history", len(rows("history.csv")) - 1, "| events", state["event_seq"], "| news", len(rows("news.csv")) - 1, "| caution runs", caution_runs)
mizan.save_state(state)
print("OK  runs", state["runs"], "| trades", len(state["trades"]), "| equity", round(state["equity"][-1][1], 2),
      "| bench", round(state["equity"][-1][2], 2), "| maxDD %.1f%%" % (state["risk"]["max_dd"] * 100),
      "| fees %.2f" % fees, "| points", len(state["equity"]))
for sid, sl in state["sleeves"].items():
    n = sum(1 for t in state["trades"] if t["sleeve"] == sid)
    print(f"  {sid:10s} start {sl['start']:8.2f} equity {sl['equity']:9.2f} trades {n}")
