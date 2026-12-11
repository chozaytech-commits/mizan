#!/usr/bin/env python3
"""The watcher: fills the gap between two bot runs.

Instead of sleeping, it re-reads prices every 20 seconds and the biggest watched
accounts every 60 seconds. If something large happens it stops early and gives a
one-line reason, so the next run (and a desk meeting) starts right away.
Every 10 seconds it also runs the sniper (its own account and its own file).
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flow as fl  # noqa: E402

MAX_SECONDS = 690          # then hand over to the normal run
QUIET_SECONDS = 90         # never fire in the first moments
PRICE_MOVE = 0.015         # 1.5% since the last run
WHALE_USD = 15_000_000     # one account changing a position by this much
TOP = 15                   # accounts re-read every minute


def check_prices(base, mids):
    for c in fl.COINS:
        if base.get(c) and mids.get(c):
            mv = float(mids[c]) / base[c] - 1
            if abs(mv) >= PRICE_MOVE:
                return f"{c} moved {mv * 100:+.1f}% in minutes (now {float(mids[c]):g})"
    return None


def check_whales(prev, got, now):
    cur = {f"{a}|{c}": d for a, p in got.items() if p is not None for c, d in p.items()}
    seen = {a for a, p in got.items() if p is not None}
    old = {k: v for k, v in prev.items() if k.split("|")[0] in seen}
    ev = [e for e in fl.diff(old, cur, now, floor=WHALE_USD)]
    return "; ".join(fl.describe(e) for e in ev[:3]) if ev else None


def main(state_path="data/state.json", sleep=time.sleep, clock=time.time, sniper=True):
    t0 = clock()
    try:
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
        base = {c: st["shared"]["prices"].get(c) for c in fl.COINS}
        fw = st["shared"].get("flow") or {}
        prev, watch = fw.get("pos") or {}, (fw.get("watch") or [])[:TOP]
        # follow the accounts with the largest positions first
        size = {}
        for k, v in prev.items():
            size[k.split("|")[0]] = size.get(k.split("|")[0], 0) + abs(v)
        watch = sorted(set(watch) | set(size), key=lambda a: -size.get(a, 0))[:TOP]
    except Exception as e:
        print("watcher: no state to compare with:", str(e)[:120])
        base, prev, watch = {}, {}, []
    reason, n, k, loop = None, 0, 0, None
    if sniper:
        try:
            import sniper as sn
            loop = sn.Loop(int(clock()))
        except Exception as e:
            print("watcher: sniper not started:", str(e)[:120])
    while clock() - t0 < MAX_SECONDS:
        sleep(10)
        k += 1
        if loop:
            loop.tick(int(clock()))
        if k % 2:
            continue
        n += 1
        quiet = clock() - t0 < QUIET_SECONDS
        try:
            r = check_prices(base, fl.hl({"type": "allMids"}, tries=1))
            if not r and watch and prev and n % 3 == 0:
                r = check_whales(prev, fl.many(watch), int(clock()))
            if r and not quiet:
                reason = r
                break
        except Exception as e:
            print("watcher: skipped a check:", str(e)[:100])
    if loop:
        try:
            loop.close(int(clock()))
        except Exception as e:
            print("watcher: sniper close:", str(e)[:120])
    print(f"watcher: {n} checks in {int(clock() - t0)}s ->", reason or "nothing unusual")
    out = os.environ.get("GITHUB_OUTPUT")
    if out and reason:
        with open(out, "a", encoding="utf-8") as f:
            f.write("reason=" + reason.replace("\n", " ")[:300] + "\n")
    return reason


if __name__ == "__main__":
    main()
