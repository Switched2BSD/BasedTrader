import io, json, os, time, urllib.error, urllib.request
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import basecore

basecore.LUNARCRUSH_API_KEY = ""    # social fetch has its own cache test
basecore.REQ_INTERVAL = 0.01
basecore._throttle_state["interval"] = 0.01
basecore.REQ_RETRIES = 2
basecore.REQ_RATE_LIMIT_RETRIES = 3   # bounded so permanently-429 stubs finish
basecore.SCAN_PASSES = 2              # keep the sweep loop short for the stub
basecore.REQ_RATE_LIMIT_MAX_INTERVAL = 0.01   # adaptive spacing would sleep for real
basecore._wait = lambda *a, **k: None
basecore.SUPPLY_HISTORY_FILE = "/nonexistent/x.json"
import shutil as _sh
TEST_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_cache")
_sh.rmtree(TEST_CACHE, ignore_errors=True)
basecore.CACHE_DIR = TEST_CACHE
basecore.LEGACY_CACHE_DIRS = []   # isolate from the user's real old cache

closes, vols = basecore._mk_series("healthy_dip", seed=11)
listing = [
    {"id": "fresh-coin", "symbol": "fresh", "name": "Fresh Fetch Inc",
     "platforms": {"base": "0x1111111111111111111111111111111111111111"}},
    {"id": "stale-coin", "symbol": "stale", "name": "Stale Cache Corp",
     "platforms": {"base": "0x2222222222222222222222222222222222222222"}},
    {"id": "dead-coin", "symbol": "dead", "name": "Dead Endpoint Ltd",
     "platforms": {"base": "0x3333333333333333333333333333333333333333"}},
]
def mrow(cid, sym, name):
    return {"id": cid, "symbol": sym, "name": name, "current_price": closes[-1],
            "market_cap": 2.0e9, "market_cap_rank": 10, "total_volume": 5.0e7,
            "circulating_supply": 2.0e9/closes[-1]*0.95,
            "total_supply": 2.0e9/closes[-1],
            "fully_diluted_valuation": 2.0e9/0.95}
markets = [mrow("fresh-coin", "fresh", "Fresh Fetch Inc"),
           mrow("stale-coin", "stale", "Stale Cache Corp"),
           mrow("dead-coin", "dead", "Dead Endpoint Ltd")]

TODAY = int(time.time() // 86400)
BASE = TODAY - len(closes) + 1
chart_data = {"prices": [[(BASE + i) * 86400000, c] for i, c in enumerate(closes)],
              "total_volumes": [[(BASE + i) * 86400000, v] for i, v in enumerate(vols)]}
# The stale-coin history ends yesterday, so a new day is genuinely missing.
stale_chart = {"prices": [[(BASE - 1 + i) * 86400000, c] for i, c in enumerate(closes)],
               "total_volumes": [[(BASE - 1 + i) * 86400000, v] for i, v in enumerate(vols)]}
# seed an OLD cache entry for the stale coin's chart (like a previous run did)
cg = basecore.COINGECKO_API
seed_url = cg + "/coins/stale-coin/market_chart?vs_currency=usd&days=365&interval=daily"
p = basecore._cache_path("chart", seed_url)
os.makedirs(os.path.dirname(p), exist_ok=True)
with open(p, "w") as f:
    json.dump({"_t": time.time() - 30 * 3600, "d": stale_chart}, f)

def respond(payload):
    buf = io.BytesIO(json.dumps(payload).encode())
    return io.BufferedReader(buf)

FAKE_URLOPEN = {"calls": []}
def fake_urlopen(req, timeout=None):
    url = req.full_url
    FAKE_URLOPEN["calls"].append(url)
    if "fresh-coin/market_chart" in url:
        return respond(chart_data)
    if "stale-coin/market_chart" in url:
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", None, None)
    if "dead-coin/market_chart" in url:
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", None, None)
    if "bitcoin" in url:
        cl, _ = basecore._mk_series("uptrend_no_dip", seed=999)
        bb = TODAY - len(cl) + 1
        return respond({"prices": [[(bb + i) * 86400000, c]
                                   for i, c in enumerate(cl)],
                        "total_volumes": []})
    if "fresh-coin" in url:
        return respond({"id": "fresh-coin", "categories": ["DeFi"],
                        "description": {"en": "Fresh Fetch is a test token that "
                                               "demonstrates description storage."}})
    if "stale-coin" in url:
        return respond({"id": "stale-coin", "categories": [],
                        "description": {"en": "Stale Cache is a test token used "
                                               "for the stale-data path."}})
    if "dead-coin" in url:
        return respond({"id": "dead-coin", "categories": [],
                        "description": {"en": "Dead Endpoint is a test token."}})
    if "/coins/list" in url: return respond(listing)
    if "/coins/markets" in url:
        page = 1 if "page=1" in url else 2
        return respond(markets if page == 1 else [])
    raise AssertionError("unstubbed url " + url)

real_urlopen = urllib.request.urlopen
urllib.request.urlopen = fake_urlopen
try:
    coins = basecore.run_scan(lambda m: None)
finally:
    urllib.request.urlopen = real_urlopen

info = basecore.LAST_SCAN_INFO
by = {c.symbol: c for c in coins}
print("pool:", info["pool"], "studied:", info["studied"],
      "verified:", info["verified"], "stale:", info["stale"],
      "skipped:", info["skipped"], "detail:", info["detail"])
assert by["FRESH"].contract == "0x1111111111111111111111111111111111111111"
assert by["FRESH"].metrics.get("data_stale") is False
assert "STALE" in by, "stale-cache rescue must still study the token"
assert by["STALE"].metrics.get("data_stale") is True
assert any("stale cache" in f for f in by["STALE"].flags)
assert info["studied"] == 2 and info["verified"] == 1
assert info["stale"] == ["STALE"]
assert any(d["symbol"] == "DEAD" and d["status"] == "skipped" for d in info["detail"])
assert any(d["symbol"] == "FRESH" and d["status"] == "ok" for d in info["detail"])
assert any(d["symbol"] == "STALE" and d["status"] == "stale" for d in info["detail"])
log = json.load(open(os.path.join(basecore.CACHE_DIR, "last_scan.json")))
assert log["detail"] == info["detail"] and log["ts"]
print("scan log written to:", os.path.join(basecore.CACHE_DIR, "last_scan.json"))

# --- persistent SQLite cache -------------------------------------------------
st = basecore.cache_stats()
assert st["exists"] and st["entries"] > 0, st
kinds = {k["kind"]: k for k in st["kinds"]}
assert "chart" in kinds and kinds["chart"]["entries"] >= 1, kinds
print("cache db:", st["db"], "| entries:", st["entries"],
      "| size:", st["size"], "bytes")

# the seeded legacy JSON file must have been imported as daily rows
stale_rows = basecore._daily_load("stale-coin")
assert stale_rows and len(stale_rows) >= 365, stale_rows
assert stale_rows[-1][0] == TODAY - 1, stale_rows[-1]
fresh_rows = basecore._daily_load("fresh-coin")
assert fresh_rows and fresh_rows[-1][0] == TODAY, fresh_rows[-1]
health = basecore.db_health()
assert health["integrity"] == "ok" and not health["bad"], health
print("daily history rows: fresh=%d stale=%d, integrity=%s"
      % (len(fresh_rows), len(stale_rows), health["integrity"]))

# descriptions are stored, and a provider change updates the same row
desc = basecore.description_get("fresh-coin")
assert desc and "description storage" in desc["text"], desc
first_updated = desc["updated_at"]
assert basecore.description_save("fresh-coin", desc["text"]) == "unchanged"
assert basecore.description_get("fresh-coin")["updated_at"] == first_updated
time.sleep(0.01)
_change = basecore.http_get_json
def changed_detail(url, params=None, use_cache=True, ttl=None,
                   kind="generic", headers=None):
    return ({"id": "fresh-coin", "categories": ["DeFi"],
             "description": {"en": "Fresh Fetch now has a new description."}},
            False)
c = basecore.Coin()
c.cg_id = "fresh-coin"
c.symbol = "FRESH"
c.name = "Fresh Fetch"
try:
    basecore.http_get_json = changed_detail
    basecore.fetch_coin_detail(c)
finally:
    basecore.http_get_json = _change
desc2 = basecore.description_get("fresh-coin")
assert desc2["text"] == "Fresh Fetch now has a new description.", desc2
assert desc2["updated_at"] > first_updated, (desc2, first_updated)
assert c.description == desc2["text"], c.description
assert basecore.cache_stats()["descriptions"] >= 1
print("stored descriptions:", basecore.cache_stats()["descriptions"])

# a second scan must serve cached days without downloading the history again
OFFLINE = {"calls": 0, "urls": []}
def offline_urlopen(req, timeout=None):
    OFFLINE["calls"] += 1
    OFFLINE["urls"].append(req.full_url)
    raise AssertionError("network used despite cache: " + req.full_url)

real_ttl = dict(basecore.CACHE_TTL)
for k in basecore.CACHE_TTL:
    basecore.CACHE_TTL[k] = 10 ** 9
urllib.request.urlopen = offline_urlopen
try:
    coins2 = basecore.run_scan(lambda m: None)
finally:
    urllib.request.urlopen = real_urlopen
    basecore.CACHE_TTL.update(real_ttl)

# FRESH has today stored, so its chart needs no request at all. Only STALE
# (one day genuinely missing) and DEAD (never fetched) may hit the network,
# and neither may ask for the whole 365-day history again.
missed = []
for u in OFFLINE["urls"]:
    if "dead-coin/market_chart" in u:
        continue
    if "stale-coin/market_chart" in u and "days=365" not in u:
        continue
    missed.append(u)
assert not missed, "cached endpoints were re-requested: %s" % missed[:5]
assert not any("days=365" in u and "dead-coin" not in u
               for u in OFFLINE["urls"]), OFFLINE["urls"]
assert [c.symbol for c in coins2] == [c.symbol for c in coins], \
    [c.symbol for c in coins2]
print("second scan fetched no full history; only missing-day retries: %d"
      % OFFLINE["calls"])
print("PERSISTENT-CACHE TEST PASSED")
print("PER-TOKEN VERIFICATION TEST PASSED")
_sh.rmtree(TEST_CACHE, ignore_errors=True)
