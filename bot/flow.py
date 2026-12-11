#!/usr/bin/env python3
"""What the big leveraged players are doing, from public data only.

Hyperliquid is an on-chain exchange: every account's open positions, leverage and
liquidation price are public. Once a day the biggest accounts are surveyed and the
ones holding the largest BTC / ETH / SOL positions become the watch-list; every run
(and the watcher between runs) reads their positions and reports what changed.

Nothing here trades. It produces a briefing for the flow analyst on the AI desk.
"""
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HL = "https://api.hyperliquid.xyz/info"
LEADERBOARD = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
COINS = ("BTC", "ETH", "SOL")
SURVEY, WATCH = 400, 40            # accounts surveyed daily / accounts followed
MIN_EVENT_USD = 2_000_000          # smaller position changes are not reported
ORDER_ACCOUNTS = 25                # accounts (largest positions first) whose waiting orders are read
MAKER_ORDERS = 60                  # an account with more waiting orders than this is quoting both sides, not betting
OKX_CT = {"BTC": 0.01, "ETH": 0.1, "SOL": 1.0}     # contract sizes on OKX swaps
UA = {"User-Agent": "mizan-paper-bot/1.0", "Content-Type": "application/json"}


def hl(body, timeout=15, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(HL, data=json.dumps(body).encode(), headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:      # rate limit or hiccup: back off and retry
            last = e
            time.sleep(1.5 * (i + 1))
    raise last


def get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA["User-Agent"], "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def positions(addr):
    """Open BTC/ETH/SOL positions of one account: {coin: {...}} with usd signed (+ long, - short)."""
    st = hl({"type": "clearinghouseState", "user": addr}, timeout=8, tries=2)
    out = {}
    for ap in st.get("assetPositions", []):
        p = ap.get("position", {})
        if p.get("coin") not in COINS:
            continue
        szi = float(p.get("szi") or 0)
        usd = float(p.get("positionValue") or 0) * (1 if szi > 0 else -1)
        if not usd:
            continue
        num = lambda k: float(p[k]) if p.get(k) not in (None, "") else None
        out[p["coin"]] = {"usd": round(usd), "lev": (p.get("leverage") or {}).get("value"),
                          "entry": num("entryPx"), "liq": num("liquidationPx"),
                          "upnl": round(num("unrealizedPnl") or 0)}
    return out


def open_orders(addr):
    """Waiting BTC/ETH/SOL orders of one account, stops and take-profits included (they are public on Hyperliquid)."""
    out = []
    for o in hl({"type": "frontendOpenOrders", "user": addr}, timeout=8, tries=2):
        if o.get("coin") not in COINS:
            continue
        trig = bool(o.get("isTrigger"))
        px = float((o.get("triggerPx") if trig else o.get("limitPx")) or 0)
        sz = float(o.get("sz") or 0) or float(o.get("origSz") or 0)
        if px <= 0:
            continue
        kind = ("stop" if "Stop" in str(o.get("orderType")) else "tp") if trig else "limit"
        out.append({"coin": o["coin"], "buy": o.get("side") == "B", "px": px, "usd": px * sz,
                    "kind": kind, "reduce": bool(o.get("reduceOnly"))})
    return out


def many_orders(addrs, workers=5, budget=40):
    deadline = time.time() + budget

    def one(a):
        try:
            return a, open_orders(a) if time.time() < deadline else None
        except Exception:
            return a, None
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return dict(ex.map(one, addrs))


def order_summary(got, prices, now):
    """Fold the accounts' waiting orders into: buy vs sell money within 10% of the price, the biggest single
    orders, and visible stops. Market makers (hundreds of orders on both sides) are counted apart."""
    ok = {a: o for a, o in got.items() if o is not None}
    if not ok:
        return None
    res = {"t": now, "n": len(ok), "mm": 0, "coins": {}, "big": [], "trig": []}
    for a, orders in ok.items():
        maker = len(orders) > MAKER_ORDERS
        res["mm"] += maker
        tag = a[:6] + "…" + a[-4:]
        for o in orders:
            px = prices.get(o["coin"])
            if not px or abs(o["px"] / px - 1) > 0.10:
                continue
            if o["kind"] != "limit":
                res["trig"].append({"a": tag, "coin": o["coin"], "buy": o["buy"], "px": o["px"], "usd": round(o["usd"]), "kind": o["kind"]})
                continue
            if maker:
                continue
            g = res["coins"].setdefault(o["coin"], {"buy": 0, "sell": 0, "n_buy": 0, "n_sell": 0})
            side = "buy" if o["buy"] else "sell"
            g[side] += round(o["usd"])
            g["n_" + side] += 1
            res["big"].append({"a": tag, "coin": o["coin"], "buy": o["buy"], "px": o["px"], "usd": round(o["usd"]), "reduce": o["reduce"]})
    res["big"] = sorted(res["big"], key=lambda r: -r["usd"])[:10]
    res["trig"] = sorted(res["trig"], key=lambda r: -r["usd"])[:10]
    return res


def many(addrs, workers=6, budget=75):
    """Read many accounts in parallel. Never takes much longer than `budget` seconds: late ones count as unread."""
    deadline = time.time() + budget

    def one(a):
        try:
            return a, positions(a) if time.time() < deadline else None
        except Exception:
            return a, None
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return dict(ex.map(one, addrs))


def survey():
    """The biggest accounts by equity, ranked by how much BTC/ETH/SOL exposure they carry."""
    rows = get_json(LEADERBOARD, timeout=120)["leaderboardRows"]
    top = sorted(rows, key=lambda r: -float(r.get("accountValue") or 0))[:SURVEY]
    got = many([r["ethAddress"] for r in top])
    score = {a: sum(abs(v["usd"]) for v in p.values()) for a, p in got.items() if p}
    return [a for a, s in sorted(score.items(), key=lambda kv: -kv[1]) if s > 0][:WATCH]


def diff(prev, cur, now, floor=MIN_EVENT_USD):
    """Position changes between two snapshots {addr|coin: usd}. Biggest first."""
    ev = []
    for key in set(prev) | set(cur):
        a, b = prev.get(key, 0), cur.get(key, {}).get("usd", 0) if isinstance(cur.get(key), dict) else cur.get(key, 0)
        if abs(b - a) < floor:
            continue
        kind = ("open" if not a else "close" if not b else "flip" if (a > 0) != (b > 0)
                else "add" if abs(b) > abs(a) else "cut")
        if kind in ("add", "cut") and abs(b - a) < 0.3 * abs(a):
            continue
        addr, coin = key.split("|")
        d = cur.get(key) if isinstance(cur.get(key), dict) else {}
        ev.append({"t": now, "a": addr[:6] + "…" + addr[-4:], "coin": coin, "kind": kind, "usd": b, "prev": a,
                   "lev": d.get("lev"), "entry": d.get("entry"), "liq": d.get("liq")})
    return sorted(ev, key=lambda e: -abs(e["usd"] - e["prev"]))


def okx_liquidations(now):
    """Forced closures on OKX in the last hour, USD: {coin: [longs_liquidated, shorts_liquidated]}."""
    out = {}
    for coin, ct in OKX_CT.items():
        try:
            j = get_json(f"https://www.okx.com/api/v5/public/liquidation-orders?instType=SWAP&uly={coin}-USDT&state=filled&limit=100")
            lo = sh = 0.0
            for grp in j.get("data", []):
                for d in grp.get("details", []):
                    if now - int(d["ts"]) / 1000 > 3600:
                        continue
                    v = float(d["sz"]) * ct * float(d["bkPx"])
                    if d.get("posSide") == "long":
                        lo += v
                    else:
                        sh += v
            out[coin] = [round(lo), round(sh)]
        except Exception:
            pass
    return out


def snapshot(flow, prices, now, got=None, liq=None, orders=None):
    """Refresh flow (kept in the bot's state) and return the new events. `got`/`liq` are for tests."""
    flow = flow if isinstance(flow, dict) else {}
    if got is None:
        if not flow.get("watch") or now - flow.get("watch_t", 0) > 86400:
            try:
                w = survey()
                if w:
                    flow["watch"], flow["watch_t"] = w, now
            except Exception as e:
                print("  warn: whale survey:", str(e)[:120])
        got = many(flow.get("watch") or [])
    ok = {a: p for a, p in got.items() if p is not None}
    if not ok:
        flow["stale"] = True
        return flow, []
    flow["stale"] = False
    cur = {f"{a}|{c}": d for a, p in ok.items() for c, d in p.items()}
    prev, seen, watch = flow.get("pos"), set(flow.get("seen") or []), set(flow.get("watch") or got)
    if prev is not None:                          # accounts that failed to load keep their last known position
        for k, v in prev.items():
            a = k.split("|")[0]
            if a not in ok and a in watch and k not in cur:
                cur[k] = {"usd": v}
    # only accounts read both last time and now can have "changed": a refreshed watch-list is not a trade
    both = lambda k: k.split("|")[0] in seen and k.split("|")[0] in ok
    events = diff({k: v for k, v in (prev or {}).items() if both(k)}, {k: v for k, v in cur.items() if both(k)}, now)
    flow["pos"] = {k: d["usd"] for k, d in cur.items()}
    flow["seen"] = sorted(seen & watch | set(ok))
    agg, top, liqs = {}, [], []
    for k, d in cur.items():
        addr, coin = k.split("|")
        g = agg.setdefault(coin, {"long": 0, "short": 0, "n_long": 0, "n_short": 0})
        side = "long" if d["usd"] > 0 else "short"
        g[side] += abs(d["usd"])
        g["n_" + side] += 1
        row = dict(d, a=addr[:6] + "…" + addr[-4:], coin=coin)
        top.append(row)
        px = prices.get(coin)
        if d.get("liq") and px and abs(d["liq"] / px - 1) <= 0.25:
            liqs.append({"coin": coin, "px": d["liq"], "usd": abs(d["usd"]), "side": side})
    flow["agg"] = agg
    flow["top"] = sorted(top, key=lambda r: -abs(r["usd"]))[:12]
    flow["liq"] = sorted(liqs, key=lambda r: -r["usd"])[:18]
    flow["events"] = (events[:10] + flow.get("events", []))[:30]
    flow["hist"] = (flow.get("hist", []) + [[now] + [agg.get(c, {}).get("long", 0) - agg.get(c, {}).get("short", 0) for c in COINS]])[-300:]
    flow["okx_liq"] = okx_liquidations(now) if liq is None else liq
    flow["t"], flow["n"] = now, len(ok)
    try:                                          # waiting orders of the accounts carrying the largest positions
        if orders is None and liq is None:
            size = {}
            for k, d in cur.items():
                size[k.split("|")[0]] = size.get(k.split("|")[0], 0) + abs(d["usd"])
            orders = many_orders([a for a in sorted(ok, key=lambda a: -size.get(a, 0))][:ORDER_ACCOUNTS])
        summ = order_summary(orders or {}, prices, now)
        if summ:
            flow["ord"] = summ
    except Exception as e:
        print("  warn: whale orders:", str(e)[:120])
    return flow, events


def alert(events, flow):
    """Is this worth calling the desk together right now? Returns a short reason or None."""
    gross = sum(g["long"] + g["short"] for g in flow.get("agg", {}).values()) or 1
    moved = sum(abs(e["usd"] - e["prev"]) for e in events)
    big = [e for e in events if abs(e["usd"] - e["prev"]) >= 15_000_000]
    if big or moved >= 0.12 * gross:
        return "; ".join(describe(e) for e in (big or events)[:3])
    return None


def describe(e):
    m = lambda v: f"${abs(v) / 1e6:.1f}M"
    side = "long" if (e["usd"] or e["prev"]) > 0 else "short"
    lev = f" at {e['lev']}x" if e.get("lev") else ""
    return {"open": f"{e['a']} opened a {m(e['usd'])} {e['coin']} {side}{lev}",
            "close": f"{e['a']} closed a {m(e['prev'])} {e['coin']} {side}",
            "flip": f"{e['a']} flipped {e['coin']} from {'long' if e['prev'] > 0 else 'short'} to {m(e['usd'])} {side}{lev}",
            "add": f"{e['a']} raised {e['coin']} {side} from {m(e['prev'])} to {m(e['usd'])}{lev}",
            "cut": f"{e['a']} cut {e['coin']} {side} from {m(e['prev'])} to {m(e['usd'])}"}[e["kind"]]


def brief(flow, books, prices, now):
    """The flow analyst's briefing, as plain text."""
    m = lambda v: f"${v / 1e6:.1f}M"
    out = [f"BIG LEVERAGED ACCOUNTS on Hyperliquid ({flow.get('n', 0)} of the largest accounts with BTC/ETH/SOL positions, read "
           f"{int((now - flow.get('t', now)) / 60)} min ago):"]
    for c in COINS:
        g = flow.get("agg", {}).get(c)
        if g:
            tot = g["long"] + g["short"] or 1
            out.append(f"{c}: longs {m(g['long'])} ({g['n_long']} accounts) vs shorts {m(g['short'])} ({g['n_short']} accounts) "
                       f"= {g['long'] / tot * 100:.0f}% long")
    h = flow.get("hist", [])
    if len(h) > 1:
        old = next((r for r in h if now - r[0] <= 86400), h[0])
        out.append("Net position change over the last " + f"{(now - old[0]) / 3600:.0f}h: "
                   + ", ".join(f"{c} {'+' if h[-1][i + 1] - old[i + 1] >= 0 else '-'}{m(abs(h[-1][i + 1] - old[i + 1]))}" for i, c in enumerate(COINS)))
    out.append("Largest positions: " + "; ".join(
        f"{r['coin']} {'long' if r['usd'] > 0 else 'short'} {m(abs(r['usd']))} {r.get('lev') or '?'}x entry {r.get('entry')} "
        f"liq {r.get('liq') or 'n/a'} pnl {r.get('upnl', 0):+,}" for r in flow.get("top", [])[:6]))
    ev = [e for e in flow.get("events", []) if now - e["t"] <= 6 * 3600][:6]
    out.append("Moves in the last 6h: " + ("; ".join(f"{describe(e)} ({int((now - e['t']) / 60)} min ago)" for e in ev) or "none above $2M"))
    for c in COINS:
        px, near = prices.get(c), []
        for r in flow.get("liq", []):
            if r["coin"] == c and px and abs(r["px"] / px - 1) <= 0.10:
                near.append(f"{r['side']} {m(r['usd'])} liquidates at {r['px']:g} ({(r['px'] / px - 1) * 100:+.1f}%)")
        if near:
            out.append(f"{c} forced-exit levels within 10%: " + "; ".join(near[:4]))
    ol = flow.get("okx_liq") or {}
    if ol:
        out.append("Liquidated on OKX in the last hour: " + ", ".join(f"{c} longs {m(v[0])} / shorts {m(v[1])}" for c, v in ol.items()))
    od = flow.get("ord")
    if od and now - od.get("t", 0) <= 3 * 3600:
        out.append(f"\nWAITING ORDERS OF THESE ACCOUNTS (within 10% of the price, {od['n']} accounts read, "
                   f"{od['mm']} market makers left out, {int((now - od['t']) / 60)} min ago):")
        for c in COINS:
            g = od["coins"].get(c)
            if g:
                tot = g["buy"] + g["sell"] or 1
                out.append(f"{c}: buy orders {m(g['buy'])} ({g['n_buy']}) vs sell orders {m(g['sell'])} ({g['n_sell']}) = {g['buy'] / tot * 100:.0f}% buy")
        if od["big"]:
            out.append("Biggest waiting orders: " + "; ".join(
                f"{r['a']} {'buy' if r['buy'] else 'sell'} {r['coin']} {m(r['usd'])} at {r['px']:g}" + (" (closes a position)" if r.get("reduce") else "")
                for r in od["big"][:6]))
        out.append("Visible stops / take-profits: " + ("; ".join(
            f"{r['a']} {'stop' if r['kind'] == 'stop' else 'take-profit'} {'buy' if r['buy'] else 'sell'} {r['coin']} {m(r['usd'])} at {r['px']:g}"
            for r in od["trig"][:6]) or "none placed by these accounts"))
        out.append("These are a few dozen accounts on one exchange and orders can be cancelled in a second: a hint, not a forecast.")
    out.append("\nRESTING LIMIT ORDERS (spot order book; stop orders are never visible):")
    for c, b in (books or {}).items():
        n = int(round(0.02 / b["step"]))
        b2, a2 = sum(b["bids"][:n]), sum(b["asks"][:n])
        wb, wa = b.get("wall_bid"), b.get("wall_ask")
        out.append(f"{c} at {b['mid']:g}: within 2% buy orders {m(b2)} vs sell orders {m(a2)}"
                   + (f"; biggest buy wall {wb[0]:g} ({m(wb[1])})" if wb else "") + (f"; biggest sell wall {wa[0]:g} ({m(wa[1])})" if wa else "")
                   + (f"; open interest {m(b['oi_usd'])}" if b.get("oi_usd") else ""))
    return "\n".join(out)
