import datetime, os, shutil, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import basecore
basecore.REQ_INTERVAL = 0.01
basecore._throttle_state["interval"] = 0.01
TEST_DIR = tempfile.mkdtemp(prefix="base-sources-")
basecore.CACHE_DIR = TEST_DIR
basecore.LEGACY_CACHE_DIRS = []
basecore.SUPPLY_HISTORY_FILE = os.path.join(TEST_DIR, "supply_history.json")

closes, vols = basecore._mk_series("healthy_dip", seed=7)
pap_tickers = [
    {"id": "sdip-base", "symbol": "SDIP", "name": "Based Dip Protocol", "rank": 15,
     "quotes": {"USD": {"price": closes[-1], "market_cap": 4.2e9, "volume_24h": 3.0e8}},
     "circulating_supply": 4.2e9/closes[-1]*0.95, "total_supply": 4.2e9/closes[-1]},
    {"id": "eth-thing", "symbol": "ETHX", "name": "Ethereum Thing", "rank": 16,
     "quotes": {"USD": {"price": 2.0, "market_cap": 3.0e9, "volume_24h": 1.0e8}},
     "circulating_supply": 1.5e9, "total_supply": 1.5e9},
]
pap_coins = {
    "sdip-base": {"id": "sdip-base", "platform": "base-base",
                    "contract": "0x4444444444444444444444444444444444444444",
                    "contracts": [{"contract": "0x4444444444444444444444444444444444444444",
                                   "platform": "base-base", "type": "Other"}],
                    "description": "SDIP is a test Base lending token. "
                                   "It routes deposits into shared liquidity "
                                   "pools used across Base DeFi."},
    "eth-thing": {"id": "eth-thing", "platform": {"id": "eth-ethereum", "symbol": "ETH"},
                  "description": "Not on Base."},
}
base_tag = [{"id": "defi", "coins": []},
            {"id": "base-token", "coins": ["sdip-base"]}]

calls = []
def fh(url, params=None, use_cache=True, ttl=None, kind="generic", headers=None):
    calls.append(url)
    print("CALL", url.split("?")[0][-52:], flush=True)
    if "coingecko" in url:
        raise RuntimeError("HTTP 500 coingecko down")   # force primary failure
    if url.startswith(basecore.PAPRIKA_API + "/tags"):
        return base_tag, False
    if url.startswith(basecore.PAPRIKA_API + "/tickers") and "/historical" not in url:
        return pap_tickers, False
    if "/coins/eth-thing" in url: return pap_coins["eth-thing"], False
    if "/coins/sdip-base" in url: return pap_coins["sdip-base"], False
    if "/tickers/sdip-base/historical" in url:
        base = datetime.date.today() - datetime.timedelta(days=len(closes) - 1)
        return [{"timestamp": (base + datetime.timedelta(days=i)).isoformat()
                 + "T00:00:00Z",
                 "price": c, "volume_24h": v}
                for i, (c, v) in enumerate(zip(closes, vols))], False
    raise RuntimeError(url)

basecore.http_get_json = fh
coins = basecore.run_scan(lambda m: print("PROG:", m, flush=True))
assert coins, "paprika fallback must produce tokens"
sd = coins[0]
assert sd.source == "paprika", sd.source
assert sd.symbol == "SDIP"
assert len(sd.closes) > 30, "paprika historical chart must load: %d" % len(sd.closes)
assert sd.verdict in ("STRONG DIP BUY", "WATCHLIST", "SPECULATIVE", "PASS",
                       "FALLING KNIFE")
desc = basecore.description_get("sdip-base")
assert desc and "lending" in desc["text"], desc
assert sd.description == desc["text"], sd.description
info = basecore.LAST_SCAN_INFO
print("studied:", info["studied"], "skipped:", info["skipped"])
assert info["studied"] == 1 and info["skipped"] == []
# the Paprika detail supplied the Base contract
assert sd.contract == "0x4444444444444444444444444444444444444444", sd.contract
# lazy contract resolution via CoinGecko, for a coin without one
real_fetch = basecore.http_get_json
def contract_source(url, params=None, use_cache=True, ttl=None,
                    kind="generic", headers=None):
    if "/coins/sdip-base" in url:
        return ({"id": "sdip-base",
                 "platforms": {"base": "0x4444444444444444444444444444444444444444"}},
                False)
    raise RuntimeError(url)
try:
    basecore.http_get_json = contract_source
    contract = basecore.resolve_contract("sdip-base")
finally:
    basecore.http_get_json = real_fetch
assert contract == "0x4444444444444444444444444444444444444444", contract
print("resolved contract:", contract)
assert basecore.db_health()["bad"] == []
print("PAPRIKA FALLBACK CASCADE TEST PASSED")
shutil.rmtree(TEST_DIR, ignore_errors=True)
