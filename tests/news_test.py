"""Asks the real AI model about real headlines, exactly as the live guard does, and prints what it would have done.
Runs only on GitHub (Actions > News guard test). It opens no trade and changes no file."""
import collections, concurrent.futures as cf, csv, json, os, sys
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "bot"))
import news_guard as ng
import team

ai = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))["ai"]
client = team.Claude(ai)
if not client.ok:
    sys.exit("no AI sign-in: " + client.why)
ask = lambda s, u, strong=False: client.ask(ai["team_model" if strong else "scout_model"], s, u, ng.STRONG_TOKENS if strong else ng.MAX_TOKENS)
cases = json.load(open(os.path.join(ROOT, "tests", "news_cases.json"), encoding="utf-8"))
jobs = []                                                   # (group, label, titles)
by = collections.OrderedDict()
for r in csv.DictReader(open(os.path.join(ROOT, "data", "news.csv"), encoding="utf-8")):
    by.setdefault(r["first_seen_utc"], []).append(r["title"][:200])
old = []
for t, x in by.items():
    for k in range(0, len(x), ng.BATCH):
        jobs.append(("NORMAL", t, x[k:k + ng.BATCH], old[-150:]))
        old = old + x[k:k + ng.BATCH]
for c in cases["crash"]:
    jobs.append(("CRASH", c["t"], [c["title"][:200]], [z["title"][:200] for z in cases["crash"] if z["t"][:10] < c["t"][:10]][-150:]))       # one at a time: the exact order inside a day is unknown
for x in cases["shocks"]:
    jobs.append(("SHOCK", "should sell", [x]))
for x in cases["quiet"]:
    jobs.append(("QUIET", "should stay", [x]))
for x in cases["repeat"]:                                 # the same question several times: how steady is the answer?
    jobs += [("REPEAT", x[:60], [x])] * 5


def one(j):
    for _ in range(3):
        try:
            v, usd = ng.judge(ask, ["BTC", "ETH"], j[2], j[3] if len(j) > 3 else ())
            if v:
                return j, v, usd
        except Exception as e:
            v = str(e)[:100]
    return j, None, 0


with cf.ThreadPoolExecutor(16) as ex:
    out = list(ex.map(one, jobs))
print("cost usd", round(sum(x[2] for x in out), 4), "| unanswered", sum(1 for x in out if x[1] is None))
for g in ("SHOCK", "QUIET", "CRASH", "NORMAL"):
    rs = [x for x in out if x[0][0] == g and x[1]]
    hit = [x for x in rs if x[1]["exit"]]
    print(f"\n=== {g}: asked {len(rs)}, alarms {sum(1 for x in rs if x[1]['exit'] or 'first' in x[1])}, sell {len(hit)}")
    if g in ("CRASH", "NORMAL"):
        for j, v, _ in [x for x in rs if 'first' in x[1]]:
            print(f"held | {j[1]} | {v['title']} | {v['why']}")
    for j, v, _ in (rs if g in ("SHOCK", "QUIET") else hit):
        print(f"{'SELL' if v['exit'] else 'stay'} | {j[1]} | {v['title'] or j[2][0]} | {v['why']} | {v['ar'] if v['exit'] else ''}")

print("\n=== REPEAT: how often it said sell")
for x in cases["repeat"]:
    rs = [v for j, v, _ in out if j[0] == "REPEAT" and j[2][0] == x and v]
    print(f"{sum(v['exit'] for v in rs)} of {len(rs)} | {x}")

if os.environ.get("TEST_ALERT") == "true":
    n = ng.open_alert("القنّاص: تجربة تنبيه", "هذي تجربة بس، ما فيه صفقة. لو وصلك هذا على جوالك فالتنبيهات شغالة.\n\nلو قفل القنّاص صفقة بسبب خبر، بيوصلك تنبيه مثل هذا فيه السبب والخبر والنتيجة.")
    print("\ntest alert opened: issue", n)
