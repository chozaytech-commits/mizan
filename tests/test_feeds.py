"""Checks the parsers against the documented response shapes (no network)."""
import os, sys, json, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bot"))
import mizan
now = int(time.time()); d0 = now // 86400 * 86400
kr = {"error": [], "result": {"XXBTZUSD": [[d0 - 86400 * i, "1", "2", "0.5", str(100 + i), "1", "9", 5] for i in range(150, -1, -1)], "last": d0}}
cb = [[d0 - 86400 * i, 0.5, 2, 1, 200 + i, 9] for i in range(0, 150)]      # newest first
orig = mizan.fetch_json
mizan.fetch_json = lambda url, **k: kr if "kraken" in url else cb
a = mizan.daily_from_kraken("XBTUSD"); b = mizan.daily_from_coinbase("BTC-USD")
assert a[-1] == (d0, 100.0, 9.0, 1.0, 2.0, 0.5) and a[0][0] < a[-1][0] and len(a) == 151
assert b[-1] == (d0, 200.0, 9.0, 1.0, 2.0, 0.5) and b[0][0] < b[-1][0]
def boom(url, **k):
    if "kraken" in url: raise RuntimeError("down")
    if "coinbase" in url: return cb
    if "coingecko" in url: raise RuntimeError("429")
    return {"data": [{"value": "22", "timestamp": str(d0)}]}
mizan.fetch_json = boom
mizan.fetch_headlines = lambda feeds: [("X", "Title <b>", "https://e.com/1")]
cfg = json.load(open(mizan.CONFIG_PATH))
m = mizan.fetch_market(cfg)
assert set(m["daily"]) == {"BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "LINK", "AVAX", "LTC"} and m["fng"] == (22, d0) and not m["errors"]
# full run_once path into a temp data dir
import tempfile
tmp = tempfile.mkdtemp(); mizan.DATA_DIR = tmp; mizan.STATE_PATH = os.path.join(tmp, "state.json")
mizan.run_once(); mizan.run_once()
st = json.load(open(mizan.STATE_PATH))
assert st["runs"] == 2 and len(st["trades"]) >= 5 and "_fresh_news" not in st
assert {"history.csv", "news.csv", "state.json", "trades.csv"} <= set(os.listdir(tmp)), os.listdir(tmp)
assert any(t["sleeve"] == "sentiment" for t in st["trades"])      # F&G 22 -> fear buy
# RSS parsing
import io, urllib.request
xml = b"<rss><channel><item><title>Hello</title><link>https://a.b/c</link></item><item><title>Bad</title><link>javascript:x</link></item></channel></rss>"
class R(io.BytesIO):
    def __enter__(s): return s
    def __exit__(s, *a): pass
import importlib; importlib.reload(mizan)
urllib.request.urlopen = lambda req, timeout=0: R(xml)
assert mizan.fetch_headlines({"S": "https://x"}) == [("S", "Hello", "https://a.b/c")]
print("feeds OK")
