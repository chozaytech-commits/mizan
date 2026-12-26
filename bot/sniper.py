#!/usr/bin/env python3
"""The sniper: a separate $10,000 paper account that trades rarely, with leverage, and gets out fast.

The rule was not invented. 6,938 combinations of 14 conditions were tried on real hourly
prices of BTC and ETH from January 2020 (SOL from mid-2021) to December 2026. The choice was
made on 2020-2023 only and then checked on 2024-2026, which it had never seen:

  WHEN   an hourly candle closes UP by more than 3 times the normal hourly move
         on more than 3 times the normal volume              (a shock with money behind it)
         and the price is above its 20-day average           (with the trend, not against it)
         and the market was calmer than usual before it      (news out of a quiet market)
         and it is Monday to Friday, UTC                     (weekend shocks faded in every test)
  DO     buy as soon as it is seen, hold 16 hours, then sell
  STOP   3 normal hourly moves below the entry
  SIZE   up to two trades at once on different coins, each 3.5 times the balance, and made
         smaller whenever the stop is so far away that hitting it would cost more than 12%
         of the balance (after a giant candle the "normal move" swells and the stop with it)

In the test: about 20 trades a year, +1.50% per trade after costs, 62% winners, positive in
each of the seven years; +1.78% on the years used to choose, +1.17% on the unseen years.
Dropping any one condition, or moving the thresholds, still left a profit in both periods.

A second round (12 Dec 2026) tried 18 more filters (RSI, VWAP, Bollinger width, efficiency
ratio, sessions, relative strength...), GARCH volatility, take-profits, trailing stops and
break-even stops: none improved both periods. Holding 16 hours instead of 8 did, and it
also did on six coins the rule had never seen (LTC, LINK, ADA, DOGE, AVAX, BCH). On those
coins the rule earned much less (+0.59% per trade, DOGE lost), so expect less than the
headline figure, and they were not added. "Calm before" did not raise returns on the new
coins but it keeps the stop tight: without it the worst trade was three times larger.
The first version (4x move, 3x volume, 4 hours, nothing else) looked good on 2023-2026 but
lost money in 2020 and 2022 when the test was extended, so it was replaced.

Whales, order book and the AI desk have no history to test against, so they do not
decide anything here: they are written down next to each trade to be studied later.

It runs almost without pause: the watcher between two bot runs calls it every 10 seconds
(prices, stop and the trigger), and the main run calls it once, so the only blind moments
are the minute or two while GitHub starts the next job. While a trade is open it also reads
new headlines every minute and asks the small AI model one question: is this bad enough to
get out now? A yes must be confirmed by the stronger model before anything is sold.
That guard (news_guard.py) can only close a trade early, never open one. It then
alerts the owner, and keeps following the closed trade on paper to record what staying in
would have made ("if_held"), because its effect on returns could not be tested on the past.

Keeps its own file (data/sniper.json).
"""
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mizan as mz  # noqa: E402
import news_guard as ng  # noqa: E402

COINS = ("BTC", "ETH", "SOL")
START = 10_000.0
MOVE_ATR, VOL_X = 3.0, 3.0            # the trigger
HOLD_H, STOP_ATR, LEV = 16, 3.0, 3.5  # the trade: LEV is per position, as a multiple of the balance
SLOTS, LOSS_CAP = 2, 0.12             # trades open at once / the most one stop may cost, as a share of the balance
TREND_H, CALM_H, NEED = 480, 720, 800 # 20-day average, 30-day look-back for "calm", history needed
COST = 0.00045 + 0.0002               # taker fee + slippage, each side, on the position size
EARLY = 3600                          # only closed candles are judged, exactly as in the test
TICK, NEWS_EVERY = 10, 60             # seconds between checks / between headline checks while in a trade
FRESH = 25 * 60                       # a closed candle older than this is too late to chase
PATH = os.path.join(mz.DATA_DIR, "sniper.json")
RESEARCH = {"from": "2020-01", "to": "2026-12", "trades": 141, "per_year": 20, "avg": 0.015, "t": 4.99, "win": 0.62,
            "train": {"n": 77, "avg": 0.0178}, "test": {"n": 64, "avg": 0.0117}, "worst": -0.0388, "tried": 6938,
            "years": {"2020": 0.0193, "2021": 0.0184, "2022": 0.0136, "2023": 0.0193, "2024": 0.0111, "2025": 0.0105, "2026": 0.0131},
            "lev5_maxdd": 0.31, "other_coins": {"n": 211, "avg": 0.0059, "t": 2.14}}
_hist = {}


def _get(sym, t0=None, t1=None):
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    q = f"&start={iso(t0)}&end={iso(t1)}" if t0 else ""
    d = mz.fetch_json(f"https://api.exchange.coinbase.com/products/{sym}-USD/candles?granularity=3600{q}", tries=2)
    return {int(r[0]): [int(r[0]), float(r[3]), float(r[2]), float(r[1]), float(r[4]), float(r[5])] for r in d}


def candles(sym):
    """Hourly candles, oldest first: [t, open, high, low, close, volume]. The last one is still forming.
    The newest 300 are read every time; the older ones (for the 20-day average) once per session."""
    new = _get(sym)
    have = _hist.setdefault(sym, {})
    if len(have) < NEED + 300:
        end = min(new) if new else int(time.time())
        for _ in range(4):
            try:
                have.update(_get(sym, end - 299 * 3600, end))
            except Exception:
                break
            end -= 300 * 3600
    have.update(new)
    for k in sorted(have)[:-1600]:
        del have[k]
    return [have[k] for k in sorted(have)]


def reading(rows, now):
    """How strong is the newest closed candle, and are the other conditions met? None when history is too short."""
    n = len(rows)
    if n < NEED:
        return None
    i = n - 1                                           # the forming candle
    if now - rows[i][0] < EARLY:                        # too young: look at the last closed one
        i -= 1
    atr, a, ema, k, line = [0.0] * n, 0.0, rows[0][4], 2 / (TREND_H + 1), []
    for j in range(1, i + 1):
        tr = max(rows[j][2] - rows[j][3], abs(rows[j][2] - rows[j - 1][4]), abs(rows[j][3] - rows[j - 1][4])) / rows[j - 1][4]
        a = (a * (j - 1) + tr) / j if j < 25 else a + (tr - a) / 24
        atr[j] = a
        ema = rows[j][4] * k + ema * (1 - k)
        if j > i - 168:                                 # the last 7 days, for the picture on the page
            line.append((rows[j][4], ema))
    vol = sum(r[5] for r in rows[i - 48:i]) / 48
    if atr[i - 1] <= 0 or vol <= 0:
        return None
    past = sorted(atr[j] for j in range(i - CALM_H, i, 12))
    c = rows[i]
    return {"t": c[0], "move": (c[4] / rows[i - 1][4] - 1) / atr[i - 1], "vol": c[5] / vol, "atr": atr[i], "px": rows[-1][4],
            "age": now - (c[0] + 3600), "up": c[4] > ema, "calm": atr[i - 1] < past[len(past) // 2],
            "wd": time.gmtime(c[0]).tm_wday < 5, "ema": ema, "line": line}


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


def open_positions(st):
    """Every open trade. Files written before two trades were allowed kept a single one under "pos"."""
    if st.get("pos"):
        st.setdefault("poss", []).append(st["pos"])
    st["pos"] = None
    return st.setdefault("poss", [])


def bad_news(st, now, cfg, ask, headlines=None):
    """While a trade is open: have headlines appeared since entry that justify leaving now? Returns the verdict or None.
    A headline counts as read only after the AI has answered, so a failed call is asked again a minute later."""
    poss = open_positions(st)
    if not poss or now - st.get("news_t", 0) < NEWS_EVERY:
        return None
    st["news_t"] = now
    heads = headlines if headlines is not None else mz.fetch_headlines(cfg.get("news_feeds", {}), per_feed=30)
    seen, known, new = st.setdefault("news_seen", []), st.setdefault("news_src", []), []
    for src in dict.fromkeys(h[0] for h in heads):           # the first look at each site only memorises what was already out
        if src not in known:
            known.append(src)
            seen.extend(h[1] for h in heads if h[0] == src)
    for h in heads:
        if h[1] not in seen and h[1] not in new:
            new.append(h[1])
    new = new[:ng.BATCH]
    if not new:
        return None
    v, usd = ng.judge(ask, sorted({p["coin"] for p in poss}), new, seen)
    st["news_usd"] = round(st.get("news_usd", 0) + usd, 5)
    st["news_checks"] = st.get("news_checks", 0) + 1
    st["news_bad"] = 0 if v else st.get("news_bad", 0) + 1
    if v is None and st["news_bad"] < 5:                      # unreadable answer: ask again, but not for ever
        return None
    st["news_bad"] = 0
    st["news_seen"] = (seen + new)[-600:]
    return v if v and v["exit"] else None


def ended(rows, pos, now):
    """Has the stop or the time limit been reached? Returns (price, "stop" / "time" / None)."""
    px = rows[-1][4]
    for r in rows:                                   # was the stop touched in a candle that began after entry?
        if r[0] >= pos["t"] and r[3] <= pos["stop"]:
            return min(pos["stop"], r[1]), "stop"
    if px <= pos["stop"]:                            # or is the price below it right now?
        return px, "stop"
    return px, "time" if now >= pos["exit_t"] else None


def pct(x):
    return f"{x * 100:+.2f}%"


def follow(st, data, now, live):
    """Trades sold on news are followed on paper to their normal end, to learn whether leaving early helped."""
    did = []
    for s in list(st.get("shadow", [])):
        if s["coin"] not in data:
            continue
        px, why = ended(data[s["coin"]], s, now)
        if not why:
            continue
        ret = px * (1 - COST) / s["entry"] - 1 - (funding_paid(s["coin"], s["t"], now) if live else 0.0)
        saved = round(s["size"] * (s["ret"] - ret), 2)
        st["shadow"].remove(s)
        for tr in st["trades"]:
            if tr["id"] == s["id"] and tr["t_in"] == s["t"]:
                tr["if_held"], tr["held_why"], tr["news_saved"] = round(ret, 5), why, saved
        st.setdefault("alerts", []).append({"id": s["id"], "kind": "held", "title": f"القنّاص: نتيجة {s['coin']} لو كمّلنا", "body":
            f"لو كمّلنا صفقة {s['coin']} كانت بتطلع **{pct(ret)}** بدل **{pct(s['ret'])}** (على حجم الصفقة).\n\n"
            + (f"الخروج بسبب الخبر **وفّر {saved:,.0f}$**." if saved >= 0 else f"الخروج بسبب الخبر **ضيّع {-saved:,.0f}$**.")})
        did.append(("held", {"id": s["id"], "coin": s["coin"], "t_out": now, "ret": s["ret"], "if_held": round(ret, 5), "why": why, "saved": saved,
                             "title": s.get("title", "")}))
    return did


def news_exit(st, tr, pos, leave):
    """Queue the alert for a trade that was just sold on news and start following it on paper."""
    st.setdefault("shadow", []).append({"id": tr["id"], "coin": pos["coin"], "t": pos["t"], "entry": pos["entry"], "stop": pos["stop"],
                                        "exit_t": pos["exit_t"], "size": pos["size"], "ret": tr["ret"], "title": leave.get("title", "")})
    why, title = ng.clean(leave.get("ar") or leave.get("why")), ng.clean(leave.get("title"))
    st.setdefault("alerts", []).append({"id": tr["id"], "kind": "exit", "title": f"القنّاص قفل {pos['coin']} بسبب خبر", "body":
        f"**السبب:** {why}\n\n**الخبر:** {title or '-'}\n\n**نتيجة الصفقة:** {pct(tr['ret'])} على حجمها، يعني {tr['pnl']:+,.0f}$ "
        f"(الرصيد الحين {st['equity']:,.0f}$)\n\nبعد نهاية وقتها الأصلي أكتب هنا كم كانت بتطلع لو كمّلنا.\n\nحساب تجريبي بفلوس وهمية."})

def step(st, data, now, ctx=None, leave=None):
    """One pass. data: {coin: hourly rows}. Returns the list of things that happened."""
    did = follow(st, data, now, ctx is None)
    poss = open_positions(st)
    for pos in list(poss):
        if pos["coin"] not in data:
            continue
        px, why = ended(data[pos["coin"]], pos, now)
        if not why and leave:
            why = "news"
        if why:
            fund = funding_paid(pos["coin"], pos["t"], now) if ctx is None else 0.0
            ret = px * (1 - COST) / pos["entry"] - 1 - fund      # entry already includes its cost
            pnl = pos["size"] * ret
            st["equity"] = max(0.0, st["equity"] + pnl)
            tr = {"id": len(st["trades"]) + 1, "coin": pos["coin"], "t_in": pos["t"], "t_out": now, "entry": pos["entry"],
                  "exit": px, "size": round(pos["size"]), "lev": pos.get("lev", LEV), "ret": round(ret, 5), "pnl": round(pnl, 2), "why": why,
                  "move": pos["move"], "vol": pos["vol"], "equity": round(st["equity"], 2), "ctx": pos.get("ctx", {}),
                  "note": leave["why"] if why == "news" else ""}
            st["trades"].append(tr)
            poss.remove(pos)
            st["curve"].append([now, round(st["equity"], 2)])
            did.append(("exit", tr))
            if why == "news":
                news_exit(st, tr, pos, leave)
    if not poss:
        for k in ("news_seen", "news_src", "news_bad"):
            st.pop(k, None)
    radar, cands = {}, []
    for c in COINS:
        if c not in data:
            continue
        r = reading(data[c], now)
        if not r:
            continue
        dist = STOP_ATR * r["atr"]
        radar[c] = {"move": round(r["move"], 2), "vol": round(r["vol"], 2), "t": r["t"], "px": r["px"],
                    "up": r["up"], "calm": r["calm"], "wd": r["wd"], "ema": float(f"{r['ema']:.6g}"),
                    "gap": round(r["px"] / r["ema"] - 1, 4), "stop": round(dist, 4),
                    "lev": round(min(LEV, LOSS_CAP / dist) if dist > 0 else LEV, 2)}
        st.setdefault("chart", {})[c] = {"t": r["t"], "px": [float(f"{x[0]:.5g}") for x in r["line"]],
                                         "ema": [float(f"{x[1]:.5g}") for x in r["line"]]}
        sig = r["move"] > MOVE_ATR and r["vol"] > VOL_X and r["up"] and r["calm"] and r["wd"]
        radar[c]["sig"] = sig
        if sig and r["age"] <= FRESH and st.get("last", {}).get(c) != r["t"]:
            cands.append((c, r))
    st["radar"], st["t"] = radar, now
    held = {p["coin"] for p in poss}
    for c, r in sorted(cands, key=lambda x: -x[1]["move"]):   # strongest first, one trade per coin, at most SLOTS open
        if len(poss) >= SLOTS or c in held or st["equity"] <= 100:
            continue
        dist = STOP_ATR * r["atr"]
        lev = min(LEV, LOSS_CAP / dist) if dist > 0 else LEV      # a far stop means a smaller trade
        pos = {"coin": c, "t": now, "entry": r["px"] * (1 + COST), "size": st["equity"] * lev, "lev": round(lev, 2),
               "stop": r["px"] * (1 - dist), "exit_t": now + HOLD_H * 3600, "move": round(r["move"], 2), "vol": round(r["vol"], 2),
               "late_min": round(max(0, r["age"]) / 60), "ctx": context() if ctx is None else ctx}
        poss.append(pos)
        held.add(c)
        did.append(("enter", pos))
    for c, r in radar.items():                           # a signal is used or skipped once, never chased later
        if r["sig"]:
            st.setdefault("last", {})[c] = r["t"]
    return did


def new_state(now):
    return {"version": 1, "started_at": now, "equity": START, "start": START, "pos": None, "trades": [], "curve": [[now, START]],
            "radar": {}, "last": {}, "rule": {"move": MOVE_ATR, "vol": VOL_X, "hold_h": HOLD_H, "stop": STOP_ATR, "lev": LEV, "slots": SLOTS, "loss_cap": LOSS_CAP},
            "research": RESEARCH}


def load(now):
    try:
        with open(PATH, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = new_state(now)
    st["research"], st["rule"] = RESEARCH, {"move": MOVE_ATR, "vol": VOL_X, "hold_h": HOLD_H, "stop": STOP_ATR, "lev": LEV, "slots": SLOTS, "loss_cap": LOSS_CAP, "tick": TICK}
    return st


def save(st):
    st["trades"] = st["trades"][-200:]
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    with open(PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, separators=(",", ":"))


def record(events):
    for kind, x in events:
        if kind == "exit":
            mz.append_csv("sniper_trades.csv", ["id", "coin", "time_in_utc", "time_out_utc", "entry", "exit", "position_usd", "return_on_position",
                                                "pnl_usd", "exit_reason", "move_x_normal", "volume_x_normal", "equity_after", "context", "note", "leverage"],
                          [[x["id"], x["coin"], mz.iso(x["t_in"]), mz.iso(x["t_out"]), round(x["entry"], 4), round(x["exit"], 4), x["size"], x["ret"],
                            x["pnl"], x["why"], x["move"], x["vol"], x["equity"], json.dumps(x["ctx"], separators=(",", ":")), x.get("note", ""), x.get("lev", "")]])
        if kind == "held":
            mz.append_csv("sniper_news.csv", ["id", "coin", "time_utc", "return_sold_on_news", "return_if_held", "end_if_held", "saved_usd", "headline"],
                          [[x["id"], x["coin"], mz.iso(x["t_out"]), x["ret"], x["if_held"], x["why"], x["saved"], x["title"]]])
        print(f"[sniper] {kind}: {json.dumps(x)[:300]}")


def publish(msg):
    """Commit the sniper's own files so the page sees a trade right away. Only on GitHub; failure is harmless."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    try:
        run_git = lambda *a: subprocess.run(["git", *a], cwd=mz.ROOT, capture_output=True, text=True, timeout=60)
        run_git("config", "user.name", "mizan-bot")
        run_git("config", "user.email", "mizan-bot@users.noreply.github.com")
        for f in ("data/sniper.json", "data/sniper_trades.csv", "data/sniper_news.csv"):     # one missing file must not block the other
            if os.path.exists(os.path.join(mz.ROOT, f)):
                run_git("add", f)
        if run_git("diff", "--cached", "--quiet").returncode == 0:
            return
        run_git("commit", "-m", msg)
        if run_git("push").returncode != 0:
            run_git("pull", "--rebase")
            run_git("push")
    except Exception as e:
        print("  warn: sniper publish:", str(e)[:120])


class Loop:
    """The fast loop, driven by the watcher: call tick() every TICK seconds, close() at the end."""

    def __init__(self, now):
        self.st, self.n, self.errs, self.t0, self.client, self.cfg = load(now), 0, 0, now, None, None

    def ask(self, system, user, strong=False):
        import team
        if self.cfg is None:
            with open(mz.CONFIG_PATH, encoding="utf-8") as f:
                self.cfg = json.load(f)
        if self.client is None or time.time() - self.client_t > 480:      # the sign-in lasts 10 minutes
            self.client, self.client_t = team.Claude(self.cfg["ai"]), time.time()
        if not self.client.ok:
            raise RuntimeError("no AI sign-in")
        return self.client.ask(self.cfg["ai"]["team_model" if strong else "scout_model"], system, user, ng.STRONG_TOKENS if strong else ng.MAX_TOKENS)

    def alert(self, now):
        """Send waiting alerts, one try a minute each. Trading never waits for this."""
        box = self.st.get("alerts") or []
        for a in [x for x in box if now - x.get("try_t", 0) >= 60]:
            a["try_t"], a["tries"] = now, a.get("tries", 0) + 1
            tr = next((x for x in self.st["trades"] if x["id"] == a["id"]), {})
            try:
                if a["kind"] == "held" and tr.get("issue"):
                    ng.add_note(tr["issue"], a["body"])
                else:
                    tr["issue"] = ng.open_alert(a["title"], a["body"])
                box.remove(a)
            except Exception as e:
                print("  warn: sniper alert:", str(e)[:120])
                if a["tries"] >= 30:
                    box.remove(a)
            save(self.st)

    def tick(self, now):
        self.n += 1
        try:
            data = {c: candles(c) for c in COINS}
            leave = None
            if open_positions(self.st):
                try:
                    if self.cfg is None:
                        with open(mz.CONFIG_PATH, encoding="utf-8") as f:
                            self.cfg = json.load(f)
                    leave = bad_news(self.st, now, self.cfg, self.ask)
                except Exception as e:
                    print("  warn: sniper news guard:", str(e)[:120])
            ev = step(self.st, data, now, leave=leave)
            if ev:
                record(ev)
                self.stamp(now)
                save(self.st)
                publish(f"sniper: {ev[-1][0]} {ev[-1][1]['coin']}")
            self.alert(now)
            return ev
        except Exception as e:
            self.errs += 1
            if self.errs <= 3:
                print("  warn: sniper tick:", str(e)[:120])
            return []

    def stamp(self, now):
        self.st["loop"] = {"t0": self.t0, "t1": now, "n": self.n, "errs": self.errs}

    def close(self, now):
        self.stamp(now)
        save(self.st)
        publish("sniper: watch")
        print(f"[sniper] {self.n} checks, {self.errs} failed, open {[p['coin'] for p in open_positions(self.st)] or 'none'}")


def run():
    now = int(time.time())
    st = load(now)
    data = {}
    for c in COINS:
        try:
            data[c] = candles(c)
        except Exception as e:
            print(f"  warn: sniper candles {c}: {str(e)[:100]}")
    record(step(st, data, now))
    save(st)
    print(f"[sniper] equity ${st['equity']:,.0f} | open {[p['coin'] for p in st.get('poss', [])] or 'none'} | "
          + " ".join(f"{c} move {r['move']:+.1f}x vol {r['vol']:.1f}x" for c, r in st["radar"].items()))


if __name__ == "__main__":
    run()
