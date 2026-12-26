"""Offline checks of the sniper's news guard: no network, no AI, no real files.   python tests/test_guard.py"""
import json, os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bot"))
import mizan as mz
import news_guard as ng
import sniper as sn

tmp = tempfile.mkdtemp()
mz.DATA_DIR, sn.PATH = tmp, os.path.join(tmp, "sniper.json")
sn.funding_paid = lambda *a: 0.0
T = 1796500800                                     # a full hour
YES = '{"exit": true, "n": 1, "why": "exchange hacked", "ar": "اختراق منصة"}'
NO = '{"exit": false, "n": 0, "why": "nothing", "ar": "لا شيء"}'
done = []


def ok(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    done.append(bool(cond))


def rows(px, low=None, start=T, n=1):
    """A flat history, then n candles from `start` at price px."""
    out = [[start - 3600 * k, 100.0, 100.5, 99.5, 100.0, 10.0] for k in range(850, 0, -1)]
    return out + [[start + 3600 * k, px, max(px, 100.5), low if low is not None else min(px, 99.9), px, 10.0] for k in range(n)]


def state(*coins):
    st = sn.new_state(T - 86400)
    st["poss"] = [{"coin": c, "t": T, "entry": 100 * (1 + sn.COST), "size": 35000.0, "lev": 3.5, "stop": 97.0, "exit_t": T + 16 * 3600,
                   "move": 3.5, "vol": 4.0, "late_min": 0, "ctx": {}} for c in coins]
    return st


class Ask:
    def __init__(self, *answers, second='{"sell": true, "n": 1, "why": "confirmed", "ar": "مؤكد"}'):
        self.a, self.asked, self.second, self.confirmed = list(answers), [], second, []

    def __call__(self, system, user, strong=False):
        if strong:
            self.confirmed.append(user)
            if isinstance(self.second, Exception):
                raise self.second
            return self.second, 0.01
        self.asked.append(user)
        x = self.a.pop(0) if len(self.a) > 1 else self.a[0]
        if isinstance(x, Exception):
            raise x
        return x, 0.0001


H = lambda src, *t: [(src, x, "https://x") for x in t]

# --- which headlines are judged
st, ask = state("BTC"), Ask(NO)
ok("first look only memorises", sn.bad_news(st, T, {}, ask, H("A", "old 1", "old 2")) is None and not ask.asked)
ok("nothing new, nothing asked", sn.bad_news(st, T + 60, {}, ask, H("A", "old 1", "old 2")) is None and not ask.asked)
ok("a site that was down at first is memorised, not judged", sn.bad_news(st, T + 120, {}, ask, H("A", "old 1") + H("B", "old story")) is None and not ask.asked)
sn.bad_news(st, T + 180, {}, ask, H("A", "new", "old 1") + H("B", "old story"))
ok("only the new one is judged", ask.asked == ["1. new"])
sn.bad_news(st, T + 240, {}, ask, H("A", "new", "old 1"))
ok("a judged one is not asked twice", len(ask.asked) == 1)
ok("not more than once a minute", sn.bad_news(st, T + 250, {}, ask, H("A", "newer")) is None and len(ask.asked) == 1)

# --- a failed call must not lose the news
st, ask = state("BTC"), Ask(RuntimeError("down"), "garbage", YES)
sn.bad_news(st, T, {}, ask, H("A", "old"))
try:
    sn.bad_news(st, T + 60, {}, ask, H("A", "hack", "old"))
    ok("error is raised to the caller", False)
except RuntimeError:
    ok("error is raised to the caller", True)
ok("unreadable answer: asked again", sn.bad_news(st, T + 120, {}, ask, H("A", "hack", "old")) is None)
v = sn.bad_news(st, T + 180, {}, ask, H("A", "hack", "old"))
ok("same headline still triggers after two failures", v and v["title"] == "hack" and len(ask.asked) == 3)
st, ask = state("BTC"), Ask("garbage")
sn.bad_news(st, T, {}, ask, H("A", "old"))
for k in range(1, 9):
    sn.bad_news(st, T + 60 * k, {}, ask, H("A", "odd", "old"))
ok("gives up on an unreadable one after 5", len(ask.asked) == 5)
st, ask = state("BTC"), Ask(NO)
sn.bad_news(st, T, {}, ask, H("A", "old"))
many = [f"n{k}" for k in range(33)]
sn.bad_news(st, T + 60, {}, ask, H("A", *many)); sn.bad_news(st, T + 120, {}, ask, H("A", *many))
ok("more than 20 are judged in two rounds", [len(x.split("\n")) for x in ask.asked] == [20, 13])
ok("no trade, no question", sn.bad_news(sn.new_state(T), T, {}, Ask(YES), H("A", "hack")) is None)

# --- the second opinion
for name, second, want in (("a refused alarm does not sell", '{"sell": false, "n": 0, "why": "old story"}', False),
                           ("second model down: the first answer stands", RuntimeError("down"), True),
                           ("second answer unreadable: the first answer stands", "???", True)):
    st, ask = state("BTC"), Ask(YES, second=second)
    sn.bad_news(st, T, {}, ask, H("A", "earlier story"))
    v = sn.bad_news(st, T + 60, {}, ask, H("A", "hack", "earlier story"))
    ok(name, bool(v) == want and "hack" in st["news_seen"])
ok("it is shown the earlier headlines", "- earlier story" in ask.confirmed[0] and "1. hack" in ask.confirmed[0])
ask = Ask(NO)
ng.judge(ask, ["BTC"], ["x"])
ok("no alarm, no second question", not ask.confirmed)

# --- reading the answer
ok("exit as text is refused", ng.judge(Ask('{"exit": "true"}'), ["BTC"], ["x"])[0] is None)
ok("odd headline number is harmless", ng.judge(Ask('{"exit": true, "n": 99}', second='{"sell": true, "n": 77}'), ["BTC"], ["x"])[0]["title"] == "")
ok("the second opinion can name the headline", ng.judge(Ask('{"exit": true, "n": 99}', second='{"sell": true, "n": 2}'), ["BTC"], ["x", "y"])[0]["title"] == "y")
ok("mentions and markup are removed", "@" not in ng.clean("@bob `x` [a](http://b)") and "://" not in ng.clean("http://b"))

# --- selling, following on paper, alerting
leave = {"exit": True, "why": "exchange hacked", "ar": "اختراق منصة", "title": "Big exchange hacked"}
st = state("BTC", "ETH")
ev = sn.step(st, {"BTC": rows(99.0), "ETH": rows(101.0)}, T + 600, ctx={}, leave=leave)
ok("both trades sold on news", [x["why"] for k, x in ev if k == "exit"] == ["news", "news"] and not st["poss"])
ok("two alerts and two followed trades", len(st["alerts"]) == 2 and len(st["shadow"]) == 2)
eq = st["equity"]
sn.step(st, {"BTC": rows(99.0), "ETH": rows(101.0)}, T + 1200, ctx={})
ok("still followed before the time limit", len(st["shadow"]) == 2)
ev = sn.step(st, {"BTC": rows(98.0, low=96.0, n=3), "ETH": rows(103.0, n=16)}, T + 16 * 3600, ctx={})
b, e = st["trades"][0], st["trades"][1]
ok("BTC would have hit the stop", b["held_why"] == "stop" and abs(b["if_held"] - (97 * (1 - sn.COST) / (100 * (1 + sn.COST)) - 1)) < 2e-5)
ok("leaving saved money on BTC", abs(b["news_saved"] - 35000 * (b["ret"] - b["if_held"])) < 1)
ok("ETH would have run to the time limit", e["held_why"] == "time" and e["news_saved"] < 0)
ok("following never touches the balance", st["equity"] == eq and not st["shadow"])
sn.record(ev)
ok("results file written", len(open(os.path.join(tmp, "sniper_news.csv"), encoding="utf-8").read().strip().split("\n")) == 3)

# --- stop and time still come first, exactly as before
st = state("BTC"); ev = sn.step(st, {"BTC": rows(96.0)}, T + 600, ctx={}, leave=leave)
ok("a stop stays a stop even with bad news", ev[0][1]["why"] == "stop" and not st.get("shadow") and not st.get("alerts"))
st = state("BTC"); ev = sn.step(st, {"BTC": rows(101.0, n=16)}, T + 16 * 3600, ctx={})
ok("normal time exit", ev[0][1]["why"] == "time" and not st.get("alerts"))
st = state("BTC"); ok("no news, nothing happens", sn.step(st, {"BTC": rows(101.0)}, T + 600, ctx={}) == [] and len(st["poss"]) == 1)

# --- alerts: retried, then joined to the same issue; never stop the loop
sent = []
st = state("BTC")
sn.step(st, {"BTC": rows(99.0)}, T + 600, ctx={}, leave=leave)
sn.save(st)
lp = sn.Loop(T + 700)


def down(*a):
    raise RuntimeError("no internet")


ng.open_alert = down
lp.alert(T + 700); lp.alert(T + 710)
ok("failed alert waits and is tried once a minute", len(lp.st["alerts"]) == 1 and lp.st["alerts"][0]["tries"] == 1)
ng.open_alert = lambda t, b: sent.append(("open", t, b)) or 7
ng.add_note = lambda n, b: sent.append(("note", n, b))
lp.alert(T + 770)
ok("then sent once", len(sent) == 1 and not lp.st["alerts"] and lp.st["trades"][0]["issue"] == 7 and "Big exchange hacked" in sent[0][2])
sn.step(lp.st, {"BTC": rows(103.0, n=16)}, T + 16 * 3600, ctx={}); lp.alert(T + 16 * 3600)
ok("the later result goes to the same issue", sent[-1][:2] == ("note", 7))
ok("saved file can be read back", json.load(open(sn.PATH, encoding="utf-8"))["trades"][0]["issue"] == 7)

# --- the whole loop, with a broken AI: the stop must still work
sn.candles = lambda c: rows(96.0)
mz.fetch_headlines = lambda *a, **k: H("A", "x")
sn.publish = lambda m: None
sn.save(state("BTC"))
lp = sn.Loop(T + 60)
lp.cfg, lp.ask = {"news_feeds": {}}, down
ev = lp.tick(T + 700)
ok("AI down: the stop still sells", ev and ev[0][1]["why"] == "stop")

print(f"{sum(done)} of {len(done)} passed")
if not all(done):
    sys.exit(1)
