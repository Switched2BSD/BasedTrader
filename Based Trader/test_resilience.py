import sys as _s; print("start", flush=True)
import os, sys, tempfile, shutil, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import basecore; print("basecore imported", flush=True)
basecore.REQ_INTERVAL = 0.01
basecore._throttle_state["interval"] = 0.01
TEST_DIR = tempfile.mkdtemp(prefix="base-resilience-")
basecore.CACHE_DIR = TEST_DIR
basecore.LEGACY_CACHE_DIRS = []
basecore.SUPPLY_HISTORY_FILE = os.path.join(TEST_DIR, "supply_history.json")
TODAY = int(time.time() // 86400)
def series_payload(cl, vl):
    base = TODAY - len(cl) + 1
    return {"prices": [[(base + i) * 86400000, c] for i, c in enumerate(cl)],
            "total_volumes": [[(base + i) * 86400000, v] for i, v in enumerate(vl)]}
closes, vols = basecore._mk_series("healthy_dip", 42)
listing = [
    {"id": "healthy-dip", "symbol": "sdip", "name": "Based Dip Protocol",
     "platforms": {"base": "0x5555555555555555555555555555555555555555", "ethereum": "0xbridge"}},
    {"id": "buidl-token", "symbol": "buidl", "name": "BlackRock USD Institutional Digital Liquidity Fund",
     "platforms": {"base": "0x6666666666666666666666666666666666666666"}},
    {"id": "pax-gold", "symbol": "paxg", "name": "PAX Gold", "platforms": {"base": "0x7777777777777777777777777777777777777777"}},
    {"id": "cbbtc-token", "symbol": "cbbtc", "name": "Coinbase Wrapped BTC",
     "platforms": {"base": "0x8888888888888888888888888888888888888888"}},
    {"id": "grinder-xyz", "symbol": "grnd", "name": "Slow Bleed Finance", "platforms": {"base": "0x9999999999999999999999999999999999999999"}},
]
def mrow(cid, sym, name, regime, mcap=2.0e9, nplat_extra=None):
    cl, vl = basecore._mk_series(regime, seed=hash(cid) % (2**31))
    plats = {"base": "0x%040x" % (abs(hash(cid)) % (16 ** 40))}
    if nplat_extra: plats.update(nplat_extra)
    return {"id": cid, "symbol": sym, "name": name, "current_price": cl[-1],
            "market_cap": mcap, "market_cap_rank": 10, "total_volume": 4.0e7,
            "circulating_supply": mcap/cl[-1]*0.95, "total_supply": mcap/cl[-1],
            "fully_diluted_valuation": mcap/0.95}
markets = [
    mrow("healthy-dip", "sdip", "Based Dip Protocol", "healthy_dip", 4.2e9, {"ethereum": "0xbridge"}),
    mrow("buidl-token", "buidl", "BlackRock USD Institutional Digital Liquidity Fund", "flat", 1.55e9),
    mrow("pax-gold", "paxg", "PAX Gold", "random", 1.58e8),
    mrow("cbbtc-token", "cbbtc", "Coinbase Wrapped BTC", "uptrend_no_dip", 8.0e9),
    mrow("grinder-xyz", "grnd", "Slow Bleed Finance", "grinder", 1.4e9),
]
FAIL_COUNT = {"n": 0}
def fh(url, params=None, use_cache=True, ttl=None, kind="generic", headers=None):
    print("CALL", url.split("?")[0][-40:], flush=True)
    if "/coins/list" in url: return listing, False
    if "/coins/markets" in url:
        return (markets if int(params.get("page", 1)) == 1 else []), False
    if "/coins/bitcoin" in url:
        cl, _ = basecore._mk_series("uptrend_no_dip", 999)
        return series_payload(cl, []), False
    if "/coins/healthy-dip/market_chart" in url:
        FAIL_COUNT["n"] += 1
        if FAIL_COUNT["n"] == 1:
            raise RuntimeError("HTTP 429 rate limited")
        return series_payload(closes, vols), False
    if "/coins/healthy-dip" in url: return {"id": "healthy-dip", "categories": []}, False
    for cid in ("buidl-token", "pax-gold", "grinder-xyz"):
        if "/coins/" + cid + "/market_chart" in url:
            cl, vl = basecore._mk_series("grinder", seed=hash(cid) % (2**31))
            return series_payload(cl, vl), False
        if "/coins/" + cid in url: return {"id": cid, "categories": []}, False
    raise RuntimeError(url)
basecore.http_get_json = fh; print("stub set", flush=True)
coins = basecore.run_scan(lambda m: print("PROG:", m, flush=True))
syms = [c.symbol for c in coins]
info = basecore.LAST_SCAN_INFO
print("pool:", info["pool"], "studied:", info["studied"], "skipped:", info["skipped"])
print("symbols:", syms)
assert "BUIDL" not in syms and "PAXG" not in syms and "CBBTC" not in syms
assert info["pool"] == 2 and info["studied"] == 2 and info["skipped"] == []
sd = [c for c in coins if c.symbol == "SDIP"][0]
assert any("bridged multi-chain" in f for f in sd.flags), sd.flags
assert basecore.db_health()["bad"] == []
print("ALL PASSED")
shutil.rmtree(TEST_DIR, ignore_errors=True)
