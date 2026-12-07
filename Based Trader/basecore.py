#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
basecore.py — BASED TRADER data layer + deep chart analysis engine.

Pure standard library. No third-party dependencies.

The engine studies the FULL daily chart history (365 days, the maximum the
free CoinGecko API serves) of every qualifying Base token and answers
three questions:

  1. Is this a real, deep, organic dip (not a dead flat, not a stablecoin,
     not a liquid-staking receipt, not an unlock-driven bleed)?
  2. What is the empirically-measured probability (from the token's OWN
     history) that within ~30 days the price rebounds >= +20%?
  3. How likely is a FURTHER substantial dip? (risk of catching the knife)

Everything is scored 0..100 and combined into a final verdict.
"""

from __future__ import annotations

import datetime
import hashlib
import html
import json
import math
import os
import random
import re
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

COINGECKO_API = "https://api.coingecko.com/api/v3"
# CoW Swap route: Base (chain 8453), sell WETH -> buy the selected token.
BASE_WETH = "0x4200000000000000000000000000000000000006"
COWSWAP_TOKEN_URL = ("https://swap.cow.fi/#/8453/swap/"
                     + BASE_WETH + "/{contract}")
BASE_PLATFORM = "base"
PAPRIKA_BASE_PLATFORM = "base-base"
BASEDTRADER_VERSION = "1.0"

MIN_MARKET_CAP = 2_000_000           # >= $2M: memecoins need room to appear
MIN_DAILY_VOL_MCAP_RATIO = 0.01       # healthy liquidity: 24h volume >= 1% of mcap
MAX_DAILY_VOL_MCAP_RATIO = 3.00       # absurd turnover => wash-trade suspicion
MIN_CIRC_TOTAL_RATIO = 0.55           # below this: unlock overhang too dangerous
FLAG_CIRC_TOTAL_RATIO = 0.80          # 55-80%: flagged, risk penalty
MIN_AGE_DAYS = 60                     # enough history for RSI/ATR/rebound stats
MATURE_AGE_DAYS = 120                 # older charts earn a small quality bonus
BASE_CATEGORY = "base-ecosystem"      # CoinGecko's full Base token taxonomy

# LunarCrush v4 public topic sentiment. The key is the same public key the
# reference terminal used; override it with LUNARCRUSH_API_KEY if it rotates.
LUNARCRUSH_API = "https://lunarcrush.com/api4/public/topic"
LUNARCRUSH_API_KEY = os.environ.get(
    "LUNARCRUSH_API_KEY", "tas3tao89t8dxn0cwltpbr2smmwpaj1vgbx7lxo")
SENTIMENT_LIMIT = 72

# Everything the app downloads lives inside the app's own folder, in a
# plainly visible "data" directory (never a hidden dot-directory), so the
# database can be inspected, backed up or copied with the app.
APP_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = (os.environ.get("BASEDTRADER_DATA_DIR")
             or os.path.join(APP_DIR, "data"))

# Deliberately no legacy cache directories: this app must never import
# another chain's payloads. It starts from an empty Base DB.
LEGACY_CACHE_DIRS = []
CACHE_TTL = {
    "markets": 300,        # 5 min
    "platforms": 86400,    # 1 day  (coins/list barely changes)
    "coin": 21600,         # 6 h    (categories / supply)
    "chart": 21600,        # 6 h    (365d daily chart)
    "ohlc": 900,           # 15 min (chart view)
    "btc": 21600,
    "sentiment": 3600,    # 1 h  (social chatter changes fast)
}


def _env_int(name, default):
    """Read an integer knob from the environment, ignoring junk values."""
    try:
        return int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default


# Politeness / rate limit (CoinGecko free tier) — adaptive on 429s
REQ_INTERVAL = 2.6          # base seconds between calls
REQ_RETRIES = _env_int("BASEDTRADER_RETRIES", 8)   # network / 5xx attempts
# 429 = the provider asking us to wait, so 0 means "never give up": keep
# backing off until the data arrives. Set BASEDTRADER_RATE_LIMIT_RETRIES to a
# positive number to cap it.
REQ_RATE_LIMIT_RETRIES = _env_int("BASEDTRADER_RATE_LIMIT_RETRIES", 0)
REQ_BACKOFF_MAX = 60        # cap for one exponential-backoff sleep (seconds)
# 429s get a short, fixed ceiling: keep the app responsive instead of sitting
# on a multi-minute provider backoff.
REQ_RATE_LIMIT_MAX_WAIT = 10.0
REQ_RATE_LIMIT_MAX_INTERVAL = 10.0   # cap for the adaptive global spacing
REQ_TIMEOUT = 25
SCAN_PASSES = _env_int("BASEDTRADER_SCAN_PASSES", 8)  # retry sweeps per scan
_throttle_state = {"interval": REQ_INTERVAL}

# Optional UI hook: WAIT_CALLBACK(message, seconds_left) is called ~2x/second
# while the data layer waits (rate-limit backoff, network retries) so the TUI
# can show a live countdown instead of looking frozen.
WAIT_CALLBACK = None


def _wait(seconds, message):
    """Sleep in small steps, informing the UI hook about remaining time."""
    end = time.time() + seconds
    while True:
        remaining = end - time.time()
        if remaining <= 0:
            break
        if WAIT_CALLBACK:
            try:
                WAIT_CALLBACK("%s — waiting %ds…" % (message, max(1, int(remaining))),
                              max(1, int(remaining)))
            except Exception:   # noqa: BLE001 — UI must never break the fetch
                pass
        time.sleep(min(0.5, max(0.05, remaining)))


def _on_rate_limited():
    """Back off globally when the provider signals 429."""
    _throttle_state["interval"] = min(
        REQ_RATE_LIMIT_MAX_INTERVAL, _throttle_state["interval"] * 1.5 + 0.5)


def _throttle():
    now = time.time()
    wait = _last_req_time[0] + _throttle_state["interval"] - now
    if wait > 0:
        time.sleep(wait)
    _last_req_time[0] = time.time()


def _backoff_delay(attempt, base=4.0, cap=None):
    """Exponential backoff for a 0-based attempt, with jitter, capped."""
    cap = REQ_BACKOFF_MAX if cap is None else cap
    delay = min(cap, base * (2 ** min(attempt, 10)))
    return delay + random.uniform(0.0, min(5.0, delay * 0.25))


def _retry_after(e):
    """Seconds requested by the provider's headers, or None if not present."""
    headers = getattr(e, "headers", None)

    def _header(name):
        try:
            return headers.get(name) if headers else None
        except Exception:   # noqa: BLE001 — header access must never break retry
            return None

    raw = _header("Retry-After")
    if raw:
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            pass
        try:                # HTTP-date form: "Wed, 21 Oct 2015 07:28:00 GMT"
            when = datetime.datetime.strptime(raw, "%a, %d %b %Y %H:%M:%S GMT")
            when = when.replace(tzinfo=datetime.timezone.utc)
            delta = when - datetime.datetime.now(datetime.timezone.utc)
            return max(0.0, delta.total_seconds())
        except (TypeError, ValueError):
            pass
    # CoinGecko also reports a unix-timestamp reset when Retry-After is absent.
    reset = _header("x-ratelimit-reset")
    if reset:
        try:
            return max(0.0, float(reset) - time.time())
        except (TypeError, ValueError):
            pass
    return None

# --------------------------------------------------------------------------
# Stablecoin / LST / unlock exclusion knowledge
# --------------------------------------------------------------------------

STABLE_SYMBOLS = {
    "usdt", "usdc", "usds", "usde", "dai", "fdusd", "pyusd", "tusd",
    "usdd", "frax", "lusd", "susd", "gusd", "busd", "usdp", "crvusd",
    "gho", "alusd", "musd", "eusd", "ageur", "eurc", "eure", "eurs",
    "cusd", "husd", "usdy", "usdx", "usd0", "usdstar", "usdb", "usd1",
    "rlusd", "usdg", "zchf", "xusd", "vai", "mim", "mimatic",
    "usdplus", "dola", "bold", "usdbc", "usdz", "usdf",
    "ousd", "usdo", "brz", "brlv", "chfau", "tgbp", "xsgd",
    "eursafo", "safo", "gbpsafo", "chfsafo", "mtbill",
}

STABLE_NAME_WORDS = ["stablecoin", "stable coin", "pegged to the us dollar",
                     "usd peg", "dollar peg", "algorithmic stable", "stable"]
# Category tags are broad.  CoinGecko also labels tokens that merely touch the
# stablecoin economy, e.g. Chainlink has "Stable Ecosystem" and Aave has
# "Stablecoin Issuer" because it issues GHO.  Only explicit stablecoin
# categories should exclude the token itself.
STABLE_CATEGORY_TERMS = ("stablecoin", "stablecoins", "stable coin", "stable coins")
STABLE_CATEGORY_NON_STABLE = ("issuer", "ecosystem", "index", "portfolio")

LST_SYMBOLS = {
    "wsteth", "steth", "reth", "cbeth", "meth", "ezeth", "weeth", "rseth",
    "lseth", "sfrxeth", "frxeth", "ankreth", "sweth", "oseth",
    "superoethb", "wsuperoethb", "wrseth",
}
LST_NAME_WORDS = ["liquid staking", "liquid-staking", "liquid restaking",
                  "liquid-restaking", "restaking", "lst", "lrt",
                  "staking receipt", "staked ether", "staked eth",
                  "wrapped staked"]

# Wrapped blue-chip assets are price trackers, not independent Base tokens.
WRAPPED_SYMBOLS = {"cbbtc", "wbtc", "tbtc", "lbtc", "weth", "eth"}
WRAPPED_NAME_WORDS = ("wrapped bitcoin", "wrapped btc", "wrapped ether",
                      "wrapped eth", "coinbase wrapped",
                      "lombard staked bitcoin", "tokenized bitcoin")

# No hard-coded unlock calendar: Base token vesting changes frequently and a
# stale schedule is worse than none. The engine still catches overhangs
# (circulating/total) and live supply jumps from its own snapshots.
UNLOCK_SYMBOLS = set()
UNLOCK_SCHEDULES = {}

# Live supply-jump detection thresholds (% circulating-supply growth between snapshots)
SUPPLY_JUMP_BLOCK = 5.0      # >= 5% growth between snapshots -> block
SUPPLY_JUMP_PENALTY = 1.5    # >= 1.5% growth -> flag & penalize (active unlock)
SUPPLY_JUMP_HIGH_CIRC = 0.90  # above this, a jump is a supply change to flag,
                              # not a hidden locked-overhang avalanche

SUPPLY_HISTORY_FILE = os.path.join(CACHE_DIR, "supply_history.json")


LAST_SCAN_INFO = {"pool": 0, "studied": 0, "skipped": []}


def _short_err(e):
    s = str(e)
    if "429" in s or (hasattr(e, "code") and getattr(e, "code", 0) == 429):
        return "rate limited"
    return (s[:60] or type(e).__name__)


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")

# --------------------------------------------------------------------------
# Small math helpers
# --------------------------------------------------------------------------

def clamp(x, lo=0.0, hi=1.0):
    return lo if x < lo else hi if x > hi else x


def sma_series(xs, n):
    out = [None] * len(xs)
    if len(xs) < n or n <= 0:
        return out
    s = sum(xs[:n])
    out[n - 1] = s / n
    for i in range(n, len(xs)):
        s += xs[i] - xs[i - n]
        out[i] = s / n
    return out


def sma(xs, n):
    if len(xs) < n or n <= 0:
        return None
    return sum(xs[-n:]) / n


def ema_series(xs, n):
    out = [None] * len(xs)
    if len(xs) < n or n <= 0:
        return out
    k = 2.0 / (n + 1)
    e = sum(xs[:n]) / n
    out[n - 1] = e
    for i in range(n, len(xs)):
        e = xs[i] * k + e * (1 - k)
        out[i] = e
    return out


def rsi_series(closes, n=14):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains, losses = 0.0, 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        if d >= 0:
            gains += d
        else:
            losses -= d
    ag, al = gains / n, losses / n
    out[n] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        g = d if d > 0 else 0.0
        l = -d if d < 0 else 0.0
        ag = (ag * (n - 1) + g) / n
        al = (al * (n - 1) + l) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def stdev(xs):
    if len(xs) < 2:
        return 0.0
    return statistics.pstdev(xs)


def linreg_slope(xs):
    """Normalized slope (% per day) of a series."""
    n = len(xs)
    if n < 3:
        return 0.0
    ybar = sum(xs) / n
    xbar = (n - 1) / 2.0
    num = sum((i - xbar) * (y - ybar) for i, y in enumerate(xs))
    den = sum((i - xbar) ** 2 for i in range(n))
    if den == 0 or ybar == 0:
        return 0.0
    return (num / den) / ybar * 100.0


def local_minima(xs, order=3):
    """Indices of local minima with 'order' neighbours on each side."""
    idx = []
    n = len(xs)
    for i in range(order, n - order):
        w = xs[i - order: i + order + 1]
        if xs[i] == min(w) and w.count(min(w)) == 1:
            idx.append(i)
    return idx


# --------------------------------------------------------------------------
# HTTP with cache + rate limit
# --------------------------------------------------------------------------

_last_req_time = [0.0]


def _cache_path(kind, key, base=None):
    """JSON-file location; used as a migration source and a fallback."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(key))
    return os.path.join(base or CACHE_DIR, kind, safe + ".json")


def _cache_bases():
    """Current data directory first, then the old ~/.cache location."""
    bases = [CACHE_DIR]
    for d in LEGACY_CACHE_DIRS:
        if os.path.abspath(d) != os.path.abspath(CACHE_DIR) and d not in bases:
            bases.append(d)
    return bases


# --------------------------------------------------------------------------
# Persistent cache database (SQLite, stdlib only)
#
# Every API payload — coin lists, market pages, per-coin details, full 365-day
# chart histories, contract lookups, CoinPaprika fallbacks — is stored in one
# SQLite database. Rows are never pruned: when the TTL expires the data is
# refreshed, and if the provider is unavailable the old payload is still
# there to fall back on. That way a later run never has to re-download
# history it already has.
# --------------------------------------------------------------------------

CACHE_DB_NAME = "basedtrader.db"
CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS cache (
    kind       TEXT NOT NULL,
    key        TEXT NOT NULL,
    payload    TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    last_used  REAL NOT NULL,
    reads      INTEGER NOT NULL DEFAULT 0,
    refreshes  INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (kind, key)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS cache_kind_fetched ON cache (kind, fetched_at);

-- One row per coin per UTC day. This is the long-term history: days are only
-- ever downloaded once, merged into these rows and reused on later launches.
CREATE TABLE IF NOT EXISTS daily (
    coin_id TEXT NOT NULL,
    day     INTEGER NOT NULL,          -- days since 1970-01-01 (UTC)
    price   REAL NOT NULL,
    volume  REAL NOT NULL DEFAULT 0,
    source  TEXT NOT NULL DEFAULT 'coingecko',
    PRIMARY KEY (coin_id, day)
) WITHOUT ROWID;

-- Per-coin bookkeeping used to verify that the stored history is intact.
CREATE TABLE IF NOT EXISTS daily_meta (
    coin_id    TEXT PRIMARY KEY,
    source     TEXT NOT NULL DEFAULT 'coingecko',
    first_day  INTEGER NOT NULL,
    last_day   INTEGER NOT NULL,
    points     INTEGER NOT NULL,
    updated_at REAL NOT NULL,
    checksum   TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS app_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;

-- Human-readable coin descriptions ("what is it / what is it for"). They are
-- stored separately from the API payload cache so the text survives cache
-- refreshes and can be compared against newer provider text.
CREATE TABLE IF NOT EXISTS descriptions (
    coin_id    TEXT PRIMARY KEY,
    text       TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'coingecko',
    fetched_at REAL NOT NULL,
    updated_at REAL NOT NULL
) WITHOUT ROWID;

-- Cached token artwork. Files live in data/logos; this table remembers where
-- each one came from so a later launch never has to guess or re-download it.
CREATE TABLE IF NOT EXISTS icons (
    asset_key  TEXT PRIMARY KEY,
    coin_id    TEXT NOT NULL DEFAULT '',
    url        TEXT NOT NULL DEFAULT '',
    path       TEXT NOT NULL,
    fetched_at REAL NOT NULL
) WITHOUT ROWID;

PRAGMA user_version = 4;
"""
_db_state = {"path": None, "checked": False, "warning": ""}
MIN_HISTORY_DAY = (datetime.date(2009, 1, 1)
                   - datetime.date(1970, 1, 1)).days
DAY_MS = 86400000
DAY_SECONDS = 86400
HISTORY_DAYS = 365


def _today_day():
    return int(time.time() // DAY_SECONDS)


def _day_of_ts(ts):
    return int(float(ts) // DAY_SECONDS)


def _db_path():
    return os.path.join(CACHE_DIR, CACHE_DB_NAME)


def _is_corrupt_error(e):
    msg = str(e).lower()
    return ("not a database" in msg or "malformed" in msg
            or "corrupt" in msg)


def _db_quick_check(con):
    try:
        row = con.execute("PRAGMA quick_check").fetchone()
        return bool(row) and row[0] == "ok"
    except sqlite3.DatabaseError as e:
        if _is_corrupt_error(e):
            return False
        raise


def _db_preserve_corrupt(path):
    """Never delete a damaged database: keep it beside the fresh one."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for suffix in ("", "-wal", "-shm"):
        src = path + suffix
        if os.path.exists(src):
            try:
                os.replace(src, "%s.corrupt-%s%s" % (path, stamp, suffix))
            except OSError:
                pass
    return "%s.corrupt-%s" % (path, stamp)


def _db_init(con):
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(CACHE_SCHEMA)


def _db_connect(path):
    con = sqlite3.connect(path, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def _db_recover(path):
    """Preserve a damaged database and start a clean one beside it."""
    kept = _db_preserve_corrupt(path)
    _db_state["warning"] = ("cache database was damaged; kept a copy at "
                            + kept)
    print("WARNING: " + _db_state["warning"], file=sys.stderr)
    con = _db_connect(path)
    _db_init(con)
    _db_state["checked"] = True
    return con


def _db_open():
    """Open the database, verify its structure once per process, and repair it.

    A corrupt file is preserved as basedtrader.db.corrupt-<timestamp> rather than
    being deleted, and a clean database is created so the app keeps working.
    """
    path = _db_path()
    os.makedirs(CACHE_DIR, exist_ok=True)
    try:
        con = _db_connect(path)
    except sqlite3.DatabaseError as e:
        if not _is_corrupt_error(e):
            raise
        con = _db_recover(path)
        _db_state["path"] = path
        return con
    if _db_state["path"] != path:
        try:
            _db_init(con)
        except sqlite3.DatabaseError as e:
            con.close()
            if not _is_corrupt_error(e):
                raise
            con = _db_recover(path)
            _db_state["path"] = path
            _db_state["checked"] = True
        else:
            _db_state["path"] = path
            _db_state["checked"] = False
            _db_state["warning"] = ""
    if not _db_state["checked"]:
        if not _db_quick_check(con):
            con.close()
            con = _db_recover(path)
    return con


def _db_store(kind, key, data, fetched_at=None):
    """Insert/refresh one payload. Returns True on success."""
    con = None
    try:
        now = time.time()
        fetched_at = now if fetched_at is None else fetched_at
        payload = json.dumps(data, separators=(",", ":"))
        con = _db_open()
        con.execute(
            "INSERT INTO cache (kind, key, payload, fetched_at, last_used,"
            "                   reads, refreshes)"
            " VALUES (?, ?, ?, ?, ?, 0, 1)"
            " ON CONFLICT(kind, key) DO UPDATE SET"
            "   payload = excluded.payload,"
            "   fetched_at = excluded.fetched_at,"
            "   last_used = excluded.last_used,"
            "   refreshes = cache.refreshes + 1",
            (str(kind), str(key), payload, fetched_at, now))
        con.commit()
        return True
    except Exception:   # noqa: BLE001 — a cache failure must never break a scan
        return False
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass


def _db_lookup(kind, key):
    """Return (data, fetched_at) from the database, or (None, 0.0)."""
    con = None
    try:
        con = _db_open()
        row = con.execute(
            "SELECT payload, fetched_at FROM cache WHERE kind = ? AND key = ?",
            (str(kind), str(key))).fetchone()
        if row is None:
            return None, 0.0
        try:
            data = json.loads(row[0])
        except (TypeError, ValueError):
            con.execute("DELETE FROM cache WHERE kind = ? AND key = ?",
                        (str(kind), str(key)))
            con.commit()
            return None, 0.0
        con.execute(
            "UPDATE cache SET last_used = ?, reads = reads + 1"
            " WHERE kind = ? AND key = ?",
            (time.time(), str(kind), str(key)))
        con.commit()
        return data, float(row[1])
    except Exception:   # noqa: BLE001 — fall back to the legacy JSON files
        return None, 0.0
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass


def cache_get(kind, key, ttl):
    """Return (data, stale). Prefers the database, imports legacy JSON files."""
    data, fetched_at = _db_lookup(kind, key)
    if data is not None:
        return data, (time.time() - fetched_at) > ttl
    # one-time migration of the old JSON-file cache (and a safety net if the
    # database is unavailable, e.g. read-only home directory)
    for base in _cache_bases():
        try:
            with open(_cache_path(kind, key, base), "r") as f:
                doc = json.load(f)
            data = doc.get("d")
            if data is not None:
                fetched_at = float(doc.get("_t") or time.time())
                _db_store(kind, key, data, fetched_at)
                return data, (time.time() - fetched_at) > ttl
        except Exception:   # noqa: BLE001
            continue
    return None, True


def cache_put(kind, key, data):
    """Store one API payload. Falls back to a JSON file if SQLite fails."""
    if _db_store(kind, key, data):
        return
    p = _cache_path(kind, key)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"_t": time.time(), "d": data}, f)
    os.replace(tmp, p)


def cache_stats():
    """Summarise the persistent cache: entries, bytes, reads and age per kind."""
    path = _db_path()
    out = {"db": path, "exists": os.path.exists(path), "size": 0,
           "entries": 0, "reads": 0, "bytes": 0, "descriptions": 0,
           "desc_updated": 0.0, "icons": 0, "logos": 0, "kinds": []}
    if not out["exists"]:
        return out
    out["size"] = os.path.getsize(path)
    con = None
    try:
        con = _db_open()
        rows = con.execute(
            "SELECT kind, COUNT(*), COALESCE(SUM(reads), 0),"
            "       COALESCE(SUM(LENGTH(payload)), 0),"
            "       MIN(fetched_at), MAX(fetched_at)"
            " FROM cache GROUP BY kind ORDER BY COUNT(*) DESC").fetchall()
        for kind, entries, reads, nbytes, oldest, newest in rows:
            out["kinds"].append({"kind": kind, "entries": entries,
                                 "reads": reads, "bytes": nbytes,
                                 "oldest": oldest, "newest": newest})
            out["entries"] += entries
            out["reads"] += reads
            out["bytes"] += nbytes
        row = con.execute(
            "SELECT COUNT(*), COALESCE(MAX(updated_at), 0)"
            " FROM descriptions").fetchone()
        out["descriptions"] = int(row[0] or 0)
        out["desc_updated"] = float(row[1] or 0.0)
        out["icons"] = int(con.execute("SELECT COUNT(*) FROM icons").fetchone()[0] or 0)
        logo_dir = os.path.join(CACHE_DIR, "logos")
        if os.path.isdir(logo_dir):
            out["logos"] = len([n for n in os.listdir(logo_dir)
                                if n.lower().endswith(".png")])
    except Exception:   # noqa: BLE001
        pass
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass
    return out


# --------------------------------------------------------------------------
# Token artwork cache (files in data/logos, metadata in SQLite)
# --------------------------------------------------------------------------

def icon_key(contract, coin_id=""):
    """Stable cache key: Base contract preferred, CoinGecko id as fallback."""
    return (str(contract or coin_id or "")).strip().lower()


def icon_path(contract, coin_id=""):
    key = icon_key(contract, coin_id) or "unknown"
    safe = re.sub(r"[^a-z0-9._-]+", "_", key)[:120]
    return os.path.join(CACHE_DIR, "logos", safe + ".png")


def icon_lookup(contract, coin_id=""):
    """Return cached artwork metadata for an asset, or None."""
    key = icon_key(contract, coin_id)
    if not key:
        return None
    con = None
    try:
        con = _db_open()
        row = con.execute(
            "SELECT coin_id, url, path, fetched_at FROM icons"
            " WHERE asset_key = ?", (key,)).fetchone()
        if row is None:
            return None
        stored = str(row[2] or "")
        path = stored
        if stored and not os.path.isabs(stored):
            path = os.path.join(CACHE_DIR, stored)
        return {"key": key, "coin_id": row[0], "url": row[1],
                "path": path, "stored_path": stored,
                "fetched_at": float(row[3])}
    except Exception:   # noqa: BLE001
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass


def icon_record(contract, coin_id, url, path):
    """Remember a successfully cached artwork file."""
    key = icon_key(contract, coin_id)
    if not key or not path:
        return False
    stored_path = str(path)
    try:
        rel = os.path.relpath(stored_path, CACHE_DIR)
        if not rel.startswith(".." + os.sep) and rel != "..":
            stored_path = rel
    except ValueError:
        pass
    con = None
    try:
        con = _db_open()
        con.execute(
            "INSERT INTO icons (asset_key, coin_id, url, path, fetched_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(asset_key) DO UPDATE SET"
            "   coin_id = excluded.coin_id, url = excluded.url,"
            "   path = excluded.path, fetched_at = excluded.fetched_at",
            (key, str(coin_id or ""), str(url or ""), stored_path, time.time()))
        con.commit()
        return True
    except Exception:   # noqa: BLE001
        return False
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass


def icon_stats():
    con = None
    try:
        con = _db_open()
        row = con.execute("SELECT COUNT(*) FROM icons").fetchone()
        return int(row[0] or 0)
    except Exception:   # noqa: BLE001
        return 0
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass


# --------------------------------------------------------------------------
# Coin descriptions (stored human-readable text)
# --------------------------------------------------------------------------

DESCRIPTION_MAX = 20000
_TAG_RE = re.compile(r"<[^>]*>")


def _clean_description(text):
    """Turn provider HTML/plain text into readable terminal paragraphs."""
    if not isinstance(text, str):
        return ""
    text = html.unescape(text)
    text = re.sub(r"(?is)<\s*br\s*/?\s*>", "\n", text)
    text = re.sub(r"(?is)</?\s*(p|div|li|ul|ol|h[1-6])\s*>", "\n\n", text)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"[ \t\f\v]+", " ", line).strip()
        if line:
            lines.append(line)
        elif lines and lines[-1] != "":
            lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    text = "\n".join(lines).strip()
    return text[:DESCRIPTION_MAX]


def description_get(coin_id):
    """Return the stored description row, or None."""
    con = None
    try:
        con = _db_open()
        row = con.execute(
            "SELECT text, source, fetched_at, updated_at"
            " FROM descriptions WHERE coin_id = ?", (str(coin_id),)).fetchone()
        if row is None:
            return None
        return {"text": row[0], "source": row[1],
                "fetched_at": float(row[2]), "updated_at": float(row[3])}
    except Exception:   # noqa: BLE001
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass


def description_save(coin_id, text, source="coingecko", fetched_at=None):
    """Insert or update a description. Returns new/updated/unchanged/None.

    The content timestamp (updated_at) only moves when the provider text
    actually changes, so "description updated" really means a new description.
    """
    text = _clean_description(text)
    if not text:
        return None
    now = time.time()
    fetched_at = now if fetched_at is None else float(fetched_at)
    con = None
    try:
        con = _db_open()
        row = con.execute(
            "SELECT text FROM descriptions WHERE coin_id = ?",
            (str(coin_id),)).fetchone()
        if row is None:
            con.execute(
                "INSERT INTO descriptions"
                " (coin_id, text, source, fetched_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (str(coin_id), text, str(source), fetched_at, now))
            con.commit()
            return "new"
        if row[0] == text:
            con.execute(
                "UPDATE descriptions SET source = ?, fetched_at = ?"
                " WHERE coin_id = ?",
                (str(source), fetched_at, str(coin_id)))
            con.commit()
            return "unchanged"
        con.execute(
            "UPDATE descriptions SET text = ?, source = ?, fetched_at = ?,"
            " updated_at = ? WHERE coin_id = ?",
            (text, str(source), fetched_at, now, str(coin_id)))
        con.commit()
        return "updated"
    except Exception:   # noqa: BLE001
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass


# --------------------------------------------------------------------------
# Daily history database
#
# Chart history is not stored as one opaque JSON blob per request. It is split
# into one row per coin per UTC day, so a launch only downloads the days that
# are missing. The series is checksummed and validated on every read; a damaged
# series is never silently used.
# --------------------------------------------------------------------------

def _day_of_ms(ms):
    try:
        return int(ms) // DAY_MS
    except (TypeError, ValueError):
        return None


def _ms_of_day(day):
    return int(day) * DAY_MS


def _series_checksum(rows):
    h = hashlib.sha256()
    for day, price, volume in rows:
        h.update(("%d:%.17g:%.17g\n"
                  % (int(day), float(price), float(volume))).encode("ascii"))
    return h.hexdigest()


def _daily_rows(coin_id):
    con = None
    try:
        con = _db_open()
        return con.execute(
            "SELECT day, price, volume FROM daily WHERE coin_id = ?"
            " ORDER BY day", (str(coin_id),)).fetchall()
    except Exception:   # noqa: BLE001
        return []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass


def _daily_meta(coin_id):
    con = None
    try:
        con = _db_open()
        row = con.execute(
            "SELECT source, first_day, last_day, points, updated_at, checksum"
            " FROM daily_meta WHERE coin_id = ?", (str(coin_id),)).fetchone()
        if row is None:
            return None
        return {"source": row[0], "first_day": int(row[1]),
                "last_day": int(row[2]), "points": int(row[3]),
                "updated_at": float(row[4]), "checksum": row[5]}
    except Exception:   # noqa: BLE001
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass


def _daily_valid(rows, window=HISTORY_DAYS):
    """Check the recent window: real dates, finite numbers, no missing days."""
    if len(rows) < 2:
        return False
    tail = rows[-window:]
    today = _today_day()
    prev = None
    for day, price, volume in tail:
        try:
            day = int(day)
            price = float(price)
            volume = float(volume)
        except (TypeError, ValueError):
            return False
        if day < MIN_HISTORY_DAY or day > today + 1:
            return False
        if not math.isfinite(price) or price <= 0:
            return False
        if not math.isfinite(volume) or volume < 0:
            return False
        if prev is not None and day != prev + 1:
            return False
        prev = day
    return True


def _daily_load(coin_id, min_points=30):
    """Return verified (day, price, volume) rows, or None if unusable."""
    rows = _daily_rows(coin_id)
    if len(rows) < min_points:
        return None
    if not _daily_valid(rows):
        return None
    meta = _daily_meta(coin_id)
    checksum = _series_checksum(rows)
    if meta is None:
        _daily_refresh_meta(coin_id)
    elif meta["checksum"] != checksum or meta["points"] != len(rows):
        warned = _db_state.setdefault("warned", set())
        if coin_id not in warned:
            warned.add(coin_id)
            print("WARNING: history metadata mismatch for %s — re-verified"
                  % coin_id, file=sys.stderr)
        _daily_refresh_meta(coin_id, updated_at=meta["updated_at"])
    return rows


def _daily_refresh_meta(coin_id, source="coingecko", updated_at=None):
    con = None
    try:
        con = _db_open()
        rows = con.execute(
            "SELECT day, price, volume FROM daily WHERE coin_id = ?"
            " ORDER BY day", (str(coin_id),)).fetchall()
        if not rows:
            con.execute("DELETE FROM daily_meta WHERE coin_id = ?",
                        (str(coin_id),))
            con.commit()
            return False
        con.execute(
            "INSERT INTO daily_meta (coin_id, source, first_day, last_day,"
            "                        points, updated_at, checksum)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(coin_id) DO UPDATE SET"
            "   source = excluded.source, first_day = excluded.first_day,"
            "   last_day = excluded.last_day, points = excluded.points,"
            "   updated_at = excluded.updated_at, checksum = excluded.checksum",
            (str(coin_id), str(source), int(rows[0][0]), int(rows[-1][0]),
             len(rows), time.time() if updated_at is None else float(updated_at),
             _series_checksum(rows)))
        con.commit()
        return True
    except Exception:   # noqa: BLE001
        return False
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass


def _daily_save(coin_id, source, points, updated_at=None, overwrite=True):
    """Merge daily points into the database. Returns the number written."""
    clean = {}
    today = _today_day()
    for day, price, volume in points:
        try:
            day = int(day)
            price = float(price)
            volume = float(volume)
        except (TypeError, ValueError):
            continue
        if day < MIN_HISTORY_DAY or day > today + 1:
            continue
        if not math.isfinite(price) or price <= 0:
            continue
        if not math.isfinite(volume) or volume < 0:
            volume = 0.0
        clean[day] = (day, price, volume)
    if not clean:
        return 0
    con = None
    try:
        con = _db_open()
        action = ("ON CONFLICT(coin_id, day) DO UPDATE SET"
                  " price = excluded.price, volume = excluded.volume,"
                  " source = excluded.source") if overwrite else \
                 "ON CONFLICT(coin_id, day) DO NOTHING"
        con.executemany(
            "INSERT INTO daily (coin_id, day, price, volume, source)"
            " VALUES (?, ?, ?, ?, ?) " + action,
            [(str(coin_id), d, p, v, str(source))
             for d, p, v in (clean[k] for k in sorted(clean))])
        con.commit()
    except Exception:   # noqa: BLE001
        return 0
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass
    _daily_refresh_meta(coin_id, source, updated_at)
    return len(clean)


def _daily_points(payload):
    """Collapse a CoinGecko market_chart payload into daily closes/volumes.

    For intraday responses (small day ranges) the last price of each UTC day
    wins and the 24h volume is carried forward to that timestamp.
    """
    price_pairs = []
    for p in (payload or {}).get("prices") or []:
        try:
            price_pairs.append((int(p[0]), float(p[1])))
        except (TypeError, ValueError, IndexError):
            continue
    vol_pairs = []
    for v in (payload or {}).get("total_volumes") or []:
        try:
            vol_pairs.append((int(v[0]), float(v[1])))
        except (TypeError, ValueError, IndexError):
            continue
    price_pairs.sort()
    vol_pairs.sort()
    out = {}
    vi = 0
    last_vol = 0.0
    for ts, price in price_pairs:
        if not math.isfinite(price) or price <= 0:
            continue
        while vi < len(vol_pairs) and vol_pairs[vi][0] <= ts:
            last_vol = vol_pairs[vi][1]
            vi += 1
        day = ts // DAY_MS
        if day < MIN_HISTORY_DAY:
            continue
        if not math.isfinite(last_vol) or last_vol < 0:
            last_vol = 0.0
        out[day] = (day, price, last_vol)
    return [out[d] for d in sorted(out)]


def _history_payload(coin_id):
    """Read an old 365-day chart JSON from the legacy cache, if present."""
    url = (COINGECKO_API + "/coins/" + str(coin_id)
           + "/market_chart?vs_currency=usd&days=365&interval=daily")
    for base in _cache_bases():
        try:
            with open(_cache_path("chart", url, base), "r") as f:
                doc = json.load(f)
            if doc.get("d"):
                return doc
        except Exception:   # noqa: BLE001
            continue
    return None


def _apply_history(coin, rows):
    rows = rows[-HISTORY_DAYS:]
    coin.times = [_ms_of_day(r[0]) for r in rows]
    coin.closes = [float(r[1]) for r in rows]
    coin.volumes = [float(r[2]) for r in rows]


def _daily_stats():
    out = {"coins": 0, "days": 0, "first_day": None, "last_day": None}
    con = None
    try:
        con = _db_open()
        row = con.execute(
            "SELECT COUNT(DISTINCT coin_id), COUNT(*), MIN(day), MAX(day)"
            " FROM daily").fetchone()
        if row:
            out.update(coins=int(row[0]), days=int(row[1]),
                       first_day=None if row[2] is None else int(row[2]),
                       last_day=None if row[3] is None else int(row[3]))
    except Exception:   # noqa: BLE001
        pass
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass
    return out


def db_health():
    """Verify database structure and every stored daily series."""
    path = _db_path()
    out = {"db": path, "exists": os.path.exists(path), "integrity": "missing",
           "coins": 0, "days": 0, "bad": []}
    if not out["exists"]:
        return out
    con = None
    try:
        con = _db_open()
        row = con.execute("PRAGMA quick_check").fetchone()
        out["integrity"] = "ok" if row and row[0] == "ok" else "damaged"
        ids = [r[0] for r in con.execute(
            "SELECT DISTINCT coin_id FROM daily ORDER BY coin_id").fetchall()]
        out["coins"] = len(ids)
        out["days"] = con.execute("SELECT COUNT(*) FROM daily").fetchone()[0]
        for coin_id in ids:
            rows = con.execute(
                "SELECT day, price, volume FROM daily WHERE coin_id = ?"
                " ORDER BY day", (coin_id,)).fetchall()
            meta = con.execute(
                "SELECT checksum, points FROM daily_meta WHERE coin_id = ?",
                (coin_id,)).fetchone()
            if (not _daily_valid(rows) or meta is None
                    or int(meta[1]) != len(rows)
                    or meta[0] != _series_checksum(rows)):
                out["bad"].append(coin_id)
    except Exception as e:   # noqa: BLE001
        out["integrity"] = "error: %s" % e
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001
                pass
    return out



def http_get_json(url, params=None, use_cache=True, ttl=None, kind="generic",
                  headers=None, rate_limit_retries=None):
    """Fetch JSON; returns (data, stale_flag). Falls back to stale cache.

    rate_limit_retries caps 429 retries for optional sources (sentiment); the
    default preserves the engine's patient retry-until-success behaviour.
    """
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    if ttl is None:
        ttl = CACHE_TTL.get(kind, 600)
    if use_cache:
        data, stale = cache_get(kind, url, ttl)
        if data is not None and not stale:
            return data, False
    hdrs = {"User-Agent": "base-dip-detection/1.0 (+terminal app)",
            "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    err = None
    attempt = 0          # network / 5xx failures (bounded by REQ_RETRIES)
    rate_attempt = 0     # 429 failures (unbounded unless configured)
    while True:
        _throttle()
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=REQ_TIMEOUT) as r:
                data = json.loads(r.read().decode("utf-8"))
            cache_put(kind, url, data)
            _throttle_state["interval"] = max(REQ_INTERVAL,
                                              _throttle_state["interval"] * 0.85)
            return data, False
        except urllib.error.HTTPError as e:
            err = e
            if e.code == 429:
                # The provider is explicitly telling us to slow down, not that
                # the request is impossible: keep waiting and retrying instead
                # of dropping the token. 0 = retry until it succeeds.
                rate_attempt += 1
                _on_rate_limited()
                cap = (REQ_RATE_LIMIT_RETRIES if rate_limit_retries is None
                       else rate_limit_retries)
                if 0 < cap <= rate_attempt:
                    break
                delay = _retry_after(e)
                if delay is None:
                    delay = _backoff_delay(rate_attempt - 1)
                delay = min(delay, REQ_RATE_LIMIT_MAX_WAIT)
                _wait(delay,
                      "Rate limited by the data source (429) — %s (attempt %d/%s)"
                      % (kind or "request", rate_attempt,
                         (REQ_RATE_LIMIT_RETRIES if rate_limit_retries is None
                          else rate_limit_retries) or "∞"))
                continue
            if e.code in (500, 502, 503, 504):
                attempt += 1
                if attempt >= REQ_RETRIES:
                    break
                retry_after = _retry_after(e)
                delay = retry_after if retry_after is not None else _backoff_delay(attempt - 1)
                _wait(min(delay, REQ_BACKOFF_MAX),
                      "Data source error (%d) — %s (attempt %d/%d)"
                      % (e.code, kind or "request", attempt, REQ_RETRIES))
                continue
            raise
        except Exception as e:          # noqa: BLE001
            err = e
            attempt += 1
            if attempt >= REQ_RETRIES:
                break
            _wait(min(_backoff_delay(attempt - 1), REQ_BACKOFF_MAX),
                  "Network problem (%s) while loading %s — retrying (attempt %d/%d)"
                  % (_short_err(e), kind or "request", attempt, REQ_RETRIES))
    # all retries failed — use stale cache if we have it
    if use_cache:
        data, _ = cache_get(kind, url, 10 ** 12)
        if data is not None:
            return data, True
    raise err if err else RuntimeError("request failed: " + url)


# --------------------------------------------------------------------------
# Universe selection
# --------------------------------------------------------------------------

def is_stablecoin(sym, name, categories=()):
    s = (sym or "").lower()
    n = (name or "").lower()
    if s in STABLE_SYMBOLS:
        return True
    if len(s) <= 6 and (s.startswith("usd") or s.endswith("usd")):
        return True
    for w in STABLE_NAME_WORDS:
        if w in n:
            return True
    for category in (categories or ()):
        c = str(category or "").strip().lower()
        if not any(term in c for term in STABLE_CATEGORY_TERMS):
            continue
        # "Stable Ecosystem" is a sector tag; "Stablecoin Issuer" describes a
        # governance token such as AAVE, not a pegged asset.
        if any(term in c for term in STABLE_CATEGORY_NON_STABLE):
            continue
        return True
    return False


def is_lst(sym, name, categories=()):
    s = (sym or "").lower()
    n = (name or "").lower()
    cats = " ".join(c.lower() for c in (categories or ()))
    if s in LST_SYMBOLS:
        return True
    for w in LST_NAME_WORDS:
        if w in n or w in cats:
            return True
    if "liquid staking" in cats or "liquid restaking" in cats:
        return True
    return False


def is_wrapped_major(sym, name, categories=()):
    """Wrapped BTC / wrapped ETH track another asset's price; skip them."""
    s = (sym or "").lower()
    n = (name or "").lower()
    cats = " ".join(c.lower() for c in (categories or ()))
    if s in WRAPPED_SYMBOLS:
        return True
    for w in WRAPPED_NAME_WORDS:
        if w in n or w in cats:
            return True
    if "wrapped-tokens" in cats or "wrapped tokens" in cats:
        return True
    return False


# Tokenized treasuries / money-market funds / yield-stables / tokenized gold.
# These trade like pegged cash — they are "stablecoins in a suit" and produce
# garbage dip metrics (RSI pinned at 100, 0% drawdowns). Excluded outright.
RWA_SYMBOLS = {
    "buidl",     # BlackRock USD Institutional Digital Liquidity Fund
    "usyc",      # Circle USYC (yield coin)
    "ustb",      # Invesco Short Term US Government Bond ETF
    "ousg",      # Ondo Short-Term US Government Treasuries
    "jaaa",      # Janus Henderson Anemoy AAA CLO Fund
    "jtrsy",     # Janus Henderson Anemoy Treasury Fund
    "benji",     # Benji (Franklin Templeton)
    "benjiusd",
    "paxg",      # Paxos Gold
    "xaut",      # Tether Gold
    "kau", "kag", "dgld", "pmgt",   # other tokenized metals
    "alfw",      # Alpha Bulgaria Warrants (tokenized warrants)
    "mglo",      # Midas Fasanara Global Open (tokenized credit)
}
RWA_NAME_TERMS = (
    "treasur", "money market", "tokenized gold", "tether gold", "pax gold",
    "institutional digital liquidity", "short dur", "short-term",
    "short term", "us government", "u.s. government", "government bond",
    "clo fund", "yield coin", "yield-bearing", "overnight swap",
    "cash & carry", "cash and carry", "warrant", "tokenised gbp",
    "tokenized gbp",
)


def is_rwa_or_gold(sym, name, categories=()):
    s = (sym or "").lower()
    n = (name or "").lower()
    cats = " ".join(c.lower() for c in (categories or ()))
    if s in RWA_SYMBOLS:
        return True
    for w in RWA_NAME_TERMS:
        if w in n or w in cats:
            return True
    if "tokenized treasury" in cats or "commodity" in cats:
        return True
    return False


def unlock_flag(sym, name, circ, total, categories=()):
    """Cheap legacy gate: (blocked, reason). Used as pre-filter only."""
    s = (sym or "").lower()
    if circ and total and total > 0:
        ratio = circ / total
        if ratio < MIN_CIRC_TOTAL_RATIO:
            return True, "unlock overhang: only %.0f%% circulating" % (ratio * 100)
    return False, ""


def load_supply_history():
    try:
        with open(SUPPLY_HISTORY_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def save_supply_history(hist):
    try:
        os.makedirs(os.path.dirname(SUPPLY_HISTORY_FILE), exist_ok=True)
        tmp = SUPPLY_HISTORY_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(hist, f)
        os.replace(tmp, SUPPLY_HISTORY_FILE)
    except Exception:
        pass


def compute_supply_jumps(coins, now=None):
    """
    Detect LIVE unlocks empirically: compare each coin's circulating supply
    with the snapshot taken <= 35 days ago (snapshots refreshed weekly so
    releases accumulate into measurable jumps). Sets coin.jump_pct.
    """
    now = now if now is not None else time.time()
    hist = load_supply_history()
    changed = False
    for c in coins:
        c.jump_pct = 0.0
        if not c.circ or c.circ <= 0:
            continue
        prev = hist.get(c.cg_id)
        if prev and prev.get("circ", 0) > 0 and c.circ > prev["circ"]:
            days = (now - prev.get("ts", now)) / 86400.0
            if 0.5 <= days <= 35:
                c.jump_pct = (c.circ - prev["circ"]) / prev["circ"] * 100.0
        if not prev or (now - prev.get("ts", 0)) > 7 * 86400:
            hist[c.cg_id] = {"circ": c.circ, "ts": now}
            changed = True
    if changed:
        save_supply_history(hist)


def assess_unlocks(cid, circ_ratio, jump_pct=0.0, today=None):
    """
    Full unlock-risk assessment. Returns
        (blocked_reason_or_None, penalty, warnings, llama_slug, badge)
    Layers: curated schedule table (dated cliffs + linear vesting),
            fallback blacklist, live supply-jump detection, locked overhang.
    """
    today = today if today is not None else datetime.date.today()
    warnings = []
    penalty = 0.0
    blocked = None
    slug = None
    badge = "OK"

    locked_pct = max(0.0, (1.0 - circ_ratio) * 100.0) if circ_ratio is not None else None

    if cid in UNLOCK_SCHEDULES:
        date_str, pct, note, slug = UNLOCK_SCHEDULES[cid]
        if date_str:
            try:
                days_to = (datetime.date.fromisoformat(date_str) - today).days
            except ValueError:
                days_to = None
            if days_to is not None and -2 <= days_to <= 30:
                if pct >= 2.0:
                    blocked = "scheduled cliff unlock in %dd: %s" % (days_to, note)
                    badge = "WARN %dd" % days_to if days_to >= 0 else "UNLOCKING"
                    warnings.append("IMMINENT UNLOCK (%s, in %dd): %s" % (date_str, days_to, note))
                    penalty += 18.0
                else:
                    badge = "CLIFF %dd" % days_to if days_to >= 0 else "CLIFF"
                    penalty += 5.0
                    warnings.append("Small cliff unlock in %dd: %s" % (days_to, note))
            elif days_to is not None and 30 < days_to <= 45 and pct >= 2.0:
                badge = "SOON %dd" % days_to
                penalty += 10.0
                warnings.append("UPCOMING UNLOCK (%s, in %dd): %s" % (date_str, days_to, note))
            elif days_to is not None and days_to > 45:
                warnings.append("Future cliff %s: %s" % (date_str, note))
                if pct >= 10.0:
                    penalty += 6.0
                    badge = "CLIFF %.0f%%" % pct
            else:
                penalty += 4.0
                warnings.append("Cliff recently released: %s" % note)
        else:
            if pct >= 4.0:
                blocked = "heavy continuous vesting (~%.1f%% of circ per month)" % pct
                badge = "VEST %.1f%%" % pct
                warnings.append("HEAVY VESTING: %s" % note)
                penalty += 20.0
            elif pct >= 3.0:
                badge = "LIN %.1f%%" % pct
                penalty += 10.0
                warnings.append("ACTIVE VESTING: %s" % note)
            elif pct >= 2.0:
                badge = "LIN %.1f%%" % pct
                penalty += 6.0
                warnings.append("Ongoing vesting: %s" % note)
            else:
                penalty += 3.0
                warnings.append("Low ongoing emissions: %s" % note)
    elif cid in UNLOCK_SYMBOLS:
        blocked = "known heavy unlock schedule"
        badge = "UNLOCK"
        slug = slug

    if jump_pct and jump_pct >= SUPPLY_JUMP_BLOCK:
        if circ_ratio is not None and circ_ratio >= SUPPLY_JUMP_HIGH_CIRC:
            # The token is already almost fully circulating.  A measured jump
            # here is usually a provider revision or new emissions, not a
            # hidden lock being dumped; blocking it for weeks would silently
            # hide liquid bluechips (CAKE is the canonical example).  Keep it
            # visible, flag it and penalise the score instead.
            badge = "!+%.1f%%SUP" % jump_pct
            penalty += 8.0
            warnings.append(
                "LIVE SUPPLY CHANGE: circulating supply rose +%.2f%% while "
                "%.0f%% is already circulating; flagged as a supply-data / "
                "emissions change, not a locked-token unlock."
                % (jump_pct, circ_ratio * 100.0))
        else:
            blocked = blocked or ("circulating supply jumped +%.1f%% recently (active unlock)" % jump_pct)
            badge = "!+%.1f%%SUP" % jump_pct
            warnings.append("LIVE SUPPLY JUMP: circulating supply rose +%.2f%% recently (active unlock)." % jump_pct)
            penalty += 12.0
    elif jump_pct and jump_pct >= SUPPLY_JUMP_PENALTY:
        badge = badge if badge != "OK" else "!+%.1f%%SUP" % jump_pct
        penalty += 12.0
        warnings.append("Live supply jump: circulating supply rose +%.2f%% recently (possible active unlock)." % jump_pct)

    if circ_ratio is not None:
        if circ_ratio < MIN_CIRC_TOTAL_RATIO:
            blocked = blocked or "unlock overhang: only %.0f%% circulating" % (circ_ratio * 100)
            badge = "LOCK %.0f%%" % locked_pct if locked_pct is not None else "LOCK"
            warnings.append("HIGH LOCKED OVERHANG: %.0f%% of total supply still locked." % locked_pct)
            penalty += 8.0
        elif circ_ratio < FLAG_CIRC_TOTAL_RATIO:
            if badge == "OK":
                badge = "LOCK %.0f%%" % locked_pct
            penalty += 8.0
            warnings.append("Moderate locked supply: %.0f%% of total still unvested." % locked_pct)

    if not warnings:
        warnings.append("Low unlock risk detected.")
    return blocked, penalty, warnings, slug, badge


# --------------------------------------------------------------------------
# Coin record assembly
# --------------------------------------------------------------------------

class Coin:
    __slots__ = ("cg_id", "symbol", "name", "price", "mcap", "rank",
                 "vol24h", "circ", "total", "contract", "categories", "fdv",
                 "closes", "volumes", "times", "source", "n_platforms",
                 "dip_score", "rebound_prob", "risk", "quality", "buy_score",
                 "verdict", "target_price", "metrics", "flags",
                 "llama_slug", "unlock_badge", "jump_pct",
                 "description", "image_url", "sentiment",
                 "chg24", "chg7", "chg30", "chg60")

    def __init__(self):
        self.categories = []
        self.description = ""
        self.image_url = ""
        self.closes = []
        self.volumes = []
        self.times = []
        self.metrics = {}
        self.flags = []
        self.verdict = ""
        self.target_price = 0.0
        self.fdv = 0.0
        self.llama_slug = ""
        self.unlock_badge = "OK"
        self.jump_pct = 0.0
        self.source = "cg"          # "cg" (CoinGecko) | "paprika" (fallback)
        self.n_platforms = 0
        self.contract = ""
        self.buy_score = 0.0
        self.sentiment = {}
        self.chg24 = 0.0
        self.chg7 = 0.0
        self.chg30 = 0.0
        self.chg60 = 0.0

    @property
    def vol_mcap(self):
        if self.mcap:
            return self.vol24h / self.mcap
        return 0.0

    @property
    def circ_ratio(self):
        if self.total and self.total > 0 and self.circ:
            return self.circ / self.total
        if self.fdv and self.fdv > 0 and self.mcap:
            return self.mcap / self.fdv          # FDV fallback when total is unpublished
        return None


def fetch_base_universe(progress=None):
    """Fetch top tokens that exist on the Base platform."""
    def pr(msg):
        if progress:
            progress(msg)

    # 1) id -> base contract map
    pr("Loading CoinGecko coin list (base platform)…")
    listing, _ = http_get_json(COINGECKO_API + "/coins/list",
                               params={"include_platform": "true"},
                               kind="platforms")
    base_contracts = {}
    base_plat_count = {}
    for c in listing:
        plat = c.get("platforms") or {}
        contract = plat.get("base")
        if contract:
            base_contracts[c["id"]] = contract
            # count non-empty platforms on OTHER chains -> bridged tokens
            others = [k for k, v in plat.items() if k != "base" and v]
            base_plat_count[c["id"]] = 1 + len(others)

    # 2) CoinGecko's Base ecosystem taxonomy (up to 1,000 Base tokens,
    #    including memecoins far below the global top-1,000), plus the global
    #    top pages so a newly listed Base major is not missed.
    markets = []
    seen_ids = set()
    jobs = ([(BASE_CATEGORY, p, 4) for p in (1, 2, 3, 4)]
            + [(None, p, 2) for p in (1, 2)])
    for category, page, total in jobs:
        label = ("Base ecosystem" if category else "global top")
        pr("Loading %s markets page %d/%d…" % (label.lower(), page, total))
        params = {"vs_currency": "usd", "order": "market_cap_desc",
                  "per_page": 250, "page": page,
                  "price_change_percentage": "24h,7d,30d,60d,1y"}
        if category:
            params["category"] = category
        try:
            chunk, _ = http_get_json(COINGECKO_API + "/coins/markets",
                                     params=params, kind="markets")
        except Exception as e:      # noqa: BLE001
            if not markets:
                raise
            pr("%s page %d unavailable (%s) — continuing"
               % (label, page, e))
            continue
        for m in chunk or []:
            cid = m.get("id")
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                markets.append(m)

    coins = []
    for m in markets:
        cg_id = m.get("id")
        if cg_id not in base_contracts:
            continue
        c = Coin()
        c.cg_id = cg_id
        c.symbol = (m.get("symbol") or "").upper()
        c.name = m.get("name") or c.symbol
        c.price = m.get("current_price") or 0.0
        c.mcap = m.get("market_cap") or 0.0
        c.rank = m.get("market_cap_rank") or 9999
        c.vol24h = m.get("total_volume") or 0.0
        c.circ = m.get("circulating_supply") or 0.0
        c.total = m.get("total_supply") or 0.0
        c.fdv = m.get("fully_diluted_valuation") or 0.0
        c.n_platforms = base_plat_count.get(cg_id, 1)
        c.contract = base_contracts[cg_id]
        c.image_url = m.get("image") or ""
        c.chg24 = _market_pct(m, "24h")
        c.chg7 = _market_pct(m, "7d")
        c.chg30 = _market_pct(m, "30d")
        c.chg60 = _market_pct(m, "60d")
        coins.append(c)
    return coins


def _market_pct(row, window):
    """CoinGecko percentage field, tolerant of nulls."""
    keys = ("price_change_percentage_%s_in_currency" % window,
            "price_change_percentage_%s" % window)
    for key in keys:
        try:
            value = row.get(key)
            if value is not None:
                return float(value)
        except (TypeError, ValueError):
            pass
    return 0.0


# ---------------------------------------------------------------------
# Alternative universe sources (redundancy so bluechips never vanish)
# ---------------------------------------------------------------------

PAPRIKA_API = "https://api.coinpaprika.com/v1"
COINRANKING_API = "https://api.coinranking.com/v2"


def _paprika_platform_id(detail):
    """CoinPaprika has returned both a string and a dict for platform."""
    p = detail.get("platform")
    if isinstance(p, dict):
        return (p.get("id") or "").strip()
    if isinstance(p, str):
        return p.strip()
    return ""


def fetch_base_universe_paprika(progress=None):
    """Keyless CoinPaprika fallback: Base tag -> tickers -> coin details.
    Charts come from Paprika's own historical endpoint (see source dispatch)."""
    if progress:
        progress("Fallback source: CoinPaprika — loading Base tag and tickers…")
    base_ids = set()
    try:
        tags, _ = http_get_json(PAPRIKA_API + "/tags",
                                params={"additional_fields": "coins"},
                                kind="paprika_tags", ttl=86400)
        for t in tags or []:
            if t.get("id") == "base-token":
                base_ids = set(t.get("coins") or [])
                break
    except Exception:
        base_ids = set()
    data, _ = http_get_json(PAPRIKA_API + "/tickers", kind="paprika_tickers")

    def mc(r):
        return ((r.get("quotes") or {}).get("USD") or {}).get("market_cap") or 0

    rows = sorted([r for r in (data or []) if mc(r)], key=mc, reverse=True)
    rows = [r for r in rows if mc(r) >= MIN_MARKET_CAP]
    if base_ids:
        rows = [r for r in rows if r.get("id") in base_ids]
    # Without a tag list, resolve a wider global slice until enough Base
    # tokens are found. With the tag list this is already a small set.
    rows = rows[:120] if base_ids else rows[:180]
    coins = []
    for i, r in enumerate(rows):
        if progress:
            progress("CoinPaprika: resolving Base asset %d/%d (%s…)"
                     % (i + 1, len(rows), r.get("symbol", "")))
        try:
            d, _ = http_get_json(PAPRIKA_API + "/coins/" + r["id"],
                                 kind="paprika_coin", ttl=86400)
        except Exception:
            continue
        contracts = d.get("contracts") or []
        base_items = [item for item in contracts
                      if isinstance(item, dict)
                      and item.get("platform") == PAPRIKA_BASE_PLATFORM]
        if (_paprika_platform_id(d) != PAPRIKA_BASE_PLATFORM
                and not base_items):
            continue
        contract = d.get("contract") or ""
        if base_items:
            contract = base_items[0].get("contract") or contract
        platforms = {item.get("platform") for item in contracts
                     if isinstance(item, dict) and item.get("platform")}
        q = ((r.get("quotes") or {}).get("USD") or {})
        c = Coin()
        c.source = "paprika"
        c.cg_id = r["id"]
        c.symbol = (r.get("symbol") or "").upper()
        c.name = r.get("name") or c.symbol
        c.price = q.get("price") or 0.0
        c.mcap = mc(r)
        c.rank = r.get("rank") or 9999
        c.vol24h = q.get("volume_24h") or 0.0
        c.circ = r.get("circulating_supply") or 0.0
        c.total = r.get("total_supply") or r.get("max_supply") or 0.0
        c.n_platforms = max(1, len(platforms))
        c.contract = contract
        c.image_url = d.get("logo") or d.get("image") or ""
        coins.append(c)
        if len(coins) >= 72:
            break
    if not coins:
        raise RuntimeError("CoinPaprika returned no Base tokens")
    return coins


def fetch_universe(progress=None):
    """Source cascade: CoinGecko primary, CoinPaprika fallback."""
    try:
        return fetch_base_universe(progress)
    except Exception as e:      # noqa: BLE001
        if progress:
            progress("CoinGecko universe failed (%s) — trying CoinPaprika…"
                     % _short_err(e))
        try:
            return fetch_base_universe_paprika(progress)
        except Exception as e2:  # noqa: BLE001
            raise RuntimeError("all universe sources failed: %s / %s"
                               % (_short_err(e), _short_err(e2)))


def resolve_contract(cg_id, progress=None):
    """Resolve a Base contract address from CoinGecko for a stored coin."""
    if not cg_id:
        return ""
    try:
        d, _ = http_get_json(
            COINGECKO_API + "/coins/" + cg_id,
            params={"localization": "false", "tickers": "false",
                    "market_data": "false", "community_data": "false",
                    "developer_data": "false", "sparkline": "false"},
            kind="coin")
        return ((d.get("platforms") or {}).get(BASE_PLATFORM) or "")
    except Exception:           # noqa: BLE001
        pass
    try:
        listing, _ = http_get_json(COINGECKO_API + "/coins/list",
                                   params={"include_platform": "true"},
                                   kind="platforms")
        for c in listing or []:
            if c.get("id") == cg_id:
                return ((c.get("platforms") or {}).get(BASE_PLATFORM) or "")
    except Exception:           # noqa: BLE001
        pass
    return ""


def coinranking_enrich(coins, progress=None):
    """Optional cross-check/enrichment from Coinranking (needs an API key in
    the COINRANKING_API_KEY environment variable). Fills missing mcap/volume.
    Silently skipped when no key is configured."""
    key = os.environ.get("COINRANKING_API_KEY")
    if not key or not coins:
        return 0
    try:
        if progress:
            progress("Coinranking: cross-checking top tokens…")
        data, _ = http_get_json(
            COINRANKING_API + "/coins",
            params={"limit": "100", "orderBy": "marketCap", "orderDir": "-1"},
            kind="coinranking_coins", ttl=600,
            headers={"x-access-token": key})
        rows = ((data or {}).get("data") or {}).get("coins") or []
        bysym = {}
        for r in rows:
            bysym[(r.get("symbol") or "").upper()] = r
        n = 0
        for c in coins:
            r = bysym.get((c.symbol or "").upper())
            if not r:
                continue
            if not c.mcap and r.get("marketCap"):
                c.mcap = float(r["marketCap"]); n += 1
            if not c.vol24h and r.get("24hVolume"):
                c.vol24h = float(r["24hVolume"]); n += 1
            if not c.price and r.get("price"):
                c.price = float(r["price"]); n += 1
        return n
    except Exception:           # noqa: BLE001
        return 0


def fetch_coin_detail(coin, progress=None):
    """Categories + human description, both persisted for later launches.

    The provider text is compared with the stored text: if it changed, the
    database row is updated and its content timestamp moves. If the provider
    is unreachable, the previously stored description is kept.
    """
    stored = description_get(coin.cg_id)
    coin.description = stored["text"] if stored else ""
    coin.categories = []
    if getattr(coin, "source", "cg") == "paprika":
        try:
            d, stale = http_get_json(PAPRIKA_API + "/coins/" + coin.cg_id,
                                     kind="paprika_coin", ttl=86400)
            coin.contract = d.get("contract") or getattr(coin, "contract", "")
            desc = d.get("description")
        except Exception:
            return
        source = "coinpaprika"
    else:
        try:
            d, stale = http_get_json(
                COINGECKO_API + "/coins/" + coin.cg_id,
                params={"localization": "false", "tickers": "false",
                        "market_data": "false", "community_data": "false",
                        "developer_data": "false", "sparkline": "false"},
                kind="coin")
            coin.categories = d.get("categories") or []
            coin.contract = ((d.get("platforms") or {}).get(BASE_PLATFORM)
                             or getattr(coin, "contract", ""))
            desc = (d.get("description") or {}).get("en")
        except Exception:
            return
        source = "coingecko"
    new_text = _clean_description(desc)
    # Never replace a stored description with stale fallback text. If nothing
    # is stored yet, stale text is still better than an empty screen.
    if new_text and (not stale or stored is None):
        coin.description = new_text
        description_save(coin.cg_id, new_text, source=source)


def _sentiment_from_payload(coin, payload, stale=False):
    """Normalise a LunarCrush topic payload into one honest 0..100 score.

    Only platform types that actually reported posts are counted. Missing
    social data stays neutral with confidence 0 instead of being invented.
    """
    data = (payload or {}).get("data") or {}
    counts = data.get("types_count") or {}
    details = data.get("types_sentiment_detail") or {}
    pos = neg = neu = 0.0
    used = []
    for kind, raw_count in counts.items():
        try:
            count = float(raw_count or 0)
        except (TypeError, ValueError):
            count = 0.0
        if count <= 0:
            continue
        detail = details.get(kind) or {}
        p = float(detail.get("positive") or 0)
        ng = float(detail.get("negative") or 0)
        nu = float(detail.get("neutral") or 0)
        if p + ng + nu <= 0:
            # Old payloads only carry a sentiment percentage.
            try:
                pct = float((data.get("types_sentiment") or {}).get(kind) or 0)
            except (TypeError, ValueError):
                pct = 0.0
            p = count * clamp(pct / 100.0)
            ng = count * clamp((100.0 - pct) / 100.0) * 0.25
            nu = max(0.0, count - p - ng)
        pos += p
        neg += ng
        neu += nu
        used.append(kind)
    posts = float(data.get("num_posts") or 0)
    contributors = float(data.get("num_contributors") or 0)
    interactions = float(data.get("interactions_24h") or 0)
    total_votes = pos + neg
    score = (100.0 * pos / total_votes) if total_votes else 50.0
    # Tiny samples are not evidence. Pull the score toward neutral instead of
    # letting two tweets print "100/100 bullish".
    score = 50.0 + (score - 50.0) * clamp(total_votes / 10.0, 0.15, 1.0)
    if total_votes and len(used) >= 2:
        # Cross-platform agreement is weak evidence; do not let one post
        # produce a 100/0 score.
        score = 50.0 + (score - 50.0) * 0.85
    confidence = clamp((min(posts, 500.0) / 500.0) * 0.55
                       + (min(contributors, 100.0) / 100.0) * 0.25
                       + (min(interactions, 20_000.0) / 20_000.0) * 0.20)
    if total_votes < 3:
        confidence *= 0.45
    score = clamp(score, 0.0, 100.0)
    if posts <= 0 and interactions <= 0:
        label = "NO CHATTER"
    elif score >= 62 and confidence >= 0.12:
        label = "BULLISH"
    elif score <= 38 and confidence >= 0.12:
        label = "BEARISH"
    else:
        label = "NEUTRAL"
    coin.sentiment = {
        "available": bool(posts or interactions),
        "score": round(score, 1),
        "confidence": round(confidence, 2),
        "label": label,
        "posts": int(posts),
        "contributors": int(contributors),
        "interactions": int(interactions),
        "trend": str(data.get("trend") or ""),
        "positive_pct": round(100.0 * pos / max(1.0, pos + neg + neu), 1),
        "negative_pct": round(100.0 * neg / max(1.0, pos + neg + neu), 1),
        "types": sorted(used),
        "stale": bool(stale),
        "source": "LunarCrush",
    }
    return coin.sentiment


def fetch_lunarcrush_sentiment(coin):
    """Fetch social sentiment for a token, trying its CoinGecko id first.

    This is deliberately optional and bounded: a missing topic or rate limit
    never blocks or fails a scan. Successful payloads are cached for an hour.
    """
    coin.sentiment = {}
    if not LUNARCRUSH_API_KEY or not getattr(coin, "cg_id", ""):
        return {}
    topics = []
    for raw in (coin.cg_id, (coin.symbol or "").lower()):
        topic = re.sub(r"[^a-z0-9-]", "", raw.lower().replace(" ", "-"))
        if topic and topic not in topics:
            topics.append(topic)
    for topic in topics:
        url = "%s/%s/v1" % (LUNARCRUSH_API, urllib.parse.quote(topic))
        try:
            payload, stale = http_get_json(
                url, kind="sentiment", ttl=CACHE_TTL["sentiment"],
                headers={"Authorization": "Bearer " + LUNARCRUSH_API_KEY,
                         "Accept": "application/json"},
                rate_limit_retries=1)
        except Exception:       # noqa: BLE001 — sentiment is optional
            continue
        data = (payload or {}).get("data") or {}
        if data.get("num_posts") or data.get("num_contributors"):
            return _sentiment_from_payload(coin, payload, stale)
    return {}


def sentiment_adjustment(coin):
    """Small, confidence-weighted nudge; never overtakes chart evidence."""
    s = getattr(coin, "sentiment", None) or {}
    if not s.get("available"):
        return 0.0
    conf = float(s.get("confidence") or 0)
    score = float(s.get("score") or 50)
    return clamp((score - 50.0) / 50.0 * 7.0, -7.0, 7.0) * max(0.35, conf)


def _iso_day(day_num):
    return (datetime.date(1970, 1, 1)
            + datetime.timedelta(days=int(day_num))).isoformat()


def fetch_chart_history(coin, progress=None):
    """Daily history from the local day database, downloading only new days.

    The stored series is checksummed and validated; if it is damaged or has
    holes a fresh 365-day window replaces it. Flags stale-cache data so a token
    is never silently studied with old data after rate-limit failures.
    """
    if getattr(coin, "source", "cg") == "paprika":
        _fetch_chart_history_paprika(coin)
        return
    _fetch_chart_history_cg(coin)


def _fetch_chart_history_cg(coin):
    today = _today_day()
    rows = _daily_load(coin.cg_id)
    if rows is None:
        # First run after the upgrade: reuse an old 365-day JSON payload
        # instead of downloading the same history again.
        doc = _history_payload(coin.cg_id)
        if doc:
            points = _daily_points(doc["d"])
            if points:
                _daily_save(coin.cg_id, "coingecko", points,
                            updated_at=float(doc.get("_t") or time.time()),
                            overwrite=False)
                rows = _daily_load(coin.cg_id)
    stale = False
    if rows is None or len(rows) < 30:
        # No usable local history: full 365-day bootstrap.
        params = {"vs_currency": "usd", "days": "365", "interval": "daily"}
    elif rows[-1][0] < today:
        # Normally start at the first missing day. Include the last stored day
        # only if it was captured while that day was still running (its close
        # would be a partial candle).
        last = rows[-1][0]
        meta = _daily_meta(coin.cg_id)
        fetched_day = _day_of_ts(meta["updated_at"]) if meta else last
        start = last if fetched_day <= last else last + 1
        span = min(HISTORY_DAYS, today - start + 1)
        params = {"vs_currency": "usd", "days": str(span)}
    else:
        params = None       # already have today — no request at all
    if params is not None:
        # Incremental URLs like "days=2" describe a different date window each
        # day, so they must not be served from the URL-keyed payload cache:
        # that could replay yesterday's window and hide the new day.
        incremental = params.get("days") != "365"
        try:
            payload, stale = http_get_json(
                COINGECKO_API + "/coins/" + coin.cg_id + "/market_chart",
                params=params, kind="chart", use_cache=not incremental)
        except Exception:
            if rows is None:
                raise
            payload, stale = None, True
        if payload:
            points = _daily_points(payload)
            if points:
                _daily_save(coin.cg_id, "coingecko", points)
    rows = _daily_load(coin.cg_id) or rows
    if not rows or len(rows) < 30:
        raise RuntimeError("no usable chart history for %s" % coin.symbol)
    _apply_history(coin, rows)
    coin.metrics["data_stale"] = bool(stale)


def _paprika_points(entries):
    out = {}
    for e in entries or []:
        ts = e.get("timestamp")
        try:
            day = (datetime.date.fromisoformat(str(ts)[:10])
                   - datetime.date(1970, 1, 1)).days
        except (TypeError, ValueError):
            continue
        try:
            price = float(e.get("price"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(price) or price <= 0:
            continue
        try:
            volume = float(e.get("volume_24h") or 0.0)
        except (TypeError, ValueError):
            volume = 0.0
        out[day] = (day, price, volume if math.isfinite(volume) else 0.0)
    return [out[d] for d in sorted(out)]


def _fetch_chart_history_paprika(coin):
    today = _today_day()
    rows = _daily_load(coin.cg_id)
    params = None
    if rows is None or len(rows) < 30:
        params = {"start": _iso_day(today - 370), "interval": "1d"}
    elif rows[-1][0] < today:
        last = rows[-1][0]
        meta = _daily_meta(coin.cg_id)
        fetched_day = _day_of_ts(meta["updated_at"]) if meta else last
        start = last if fetched_day <= last else last + 1
        params = {"start": _iso_day(max(today - 370, start)),
                  "interval": "1d"}
    stale = False
    if params is not None:
        try:
            data, stale = http_get_json(
                PAPRIKA_API + "/tickers/" + coin.cg_id + "/historical",
                params=params, kind="paprika_hist")
        except Exception:
            if rows is None:
                raise
            data, stale = None, True
        if data:
            points = _paprika_points(data)
            if points:
                _daily_save(coin.cg_id, "paprika", points)
    rows = _daily_load(coin.cg_id) or rows
    if not rows or len(rows) < 30:
        raise RuntimeError("insufficient Paprika history (%d points)"
                           % len(rows or []))
    _apply_history(coin, rows)
    coin.metrics["data_stale"] = bool(stale)


def fetch_btc_regime():
    """BTC 30d/200d trend — systemic risk overlay."""
    try:
        d, _ = http_get_json(
            COINGECKO_API + "/coins/bitcoin/market_chart",
            params={"vs_currency": "usd", "days": "365", "interval": "daily"},
            kind="btc")
        closes = [float(p[1]) for p in (d.get("prices") or [])]
        if len(closes) < 200:
            return {"bear": False}
        s200 = sma(closes, 200)
        s50 = sma(closes, 50)
        slope30 = linreg_slope(closes[-30:])
        return {"bear": bool(closes[-1] < s200 and slope30 < 0),
                "above200": closes[-1] >= s200,
                "s50": s50, "s200": s200}
    except Exception:
        return {"bear": False}


# --------------------------------------------------------------------------
# THE DEEP ANALYSIS ENGINE
# --------------------------------------------------------------------------

def _swing_lows(closes, window=90):
    seg = closes[-window:]
    off = len(closes) - len(seg)
    lo_idx = local_minima(seg, order=4)
    return [(off + i, seg[i]) for i in lo_idx]


def _support_distance(closes):
    """Distance to the nearest clustered support level below current price."""
    price = closes[-1]
    lows = _swing_lows(closes, window=180)
    if not lows:
        return None
    levels = []
    vals = sorted(v for _, v in lows)
    # cluster levels within 2% of each other
    cluster = []
    for v in vals:
        if cluster and v <= cluster[-1] * 1.02:
            cluster.append(v)
        else:
            if cluster:
                levels.append(sum(cluster) / len(cluster))
            cluster = [v]
    if cluster:
        levels.append(sum(cluster) / len(cluster))
    below = [l for l in levels if l <= price * 1.01]
    if not below:
        return None
    support = max(below)
    if support <= 0:
        return None
    return (price - support) / price, support


def _bucket_of(dd, rsi):
    db = 0 if dd < 0.15 else 1 if dd < 0.30 else 2 if dd < 0.50 else 3
    rb = 2
    if rsi is not None:
        rb = 0 if rsi < 30 else 1 if rsi < 40 else 2 if rsi < 55 else 3 if rsi < 70 else 4
    return (db, rb)


def _day_bucket_stats(closes, rsi_arr, target=0.20, horizon=30):
    """Collect bucket -> [hits, n] rebound statistics from one history."""
    n = len(closes)
    stats = {}
    marginal = [0, 0]
    if n < horizon + 60:
        return stats, marginal

    def dd90(i):
        lo = max(0, i - 89)
        hi = max(closes[lo:i + 1])
        return (hi - closes[i]) / hi if hi > 0 else 0.0

    for i in range(60, n - horizon):
        c = closes[i]
        b = _bucket_of(dd90(i), rsi_arr[i] if i < len(rsi_arr) else None)
        hit = any(closes[j] >= c * (1 + target) for j in range(i + 1, i + horizon + 1))
        stats.setdefault(b, [0, 0])
        stats[b][1] += 1
        if hit:
            stats[b][0] += 1
        marginal[1] += 1
        if hit:
            marginal[0] += 1
    return stats, marginal


def _current_bucket(closes, rsi_arr):
    n = len(closes)
    lo = max(0, n - 90)
    hi = max(closes[lo:])
    dd = (hi - closes[-1]) / hi if hi > 0 else 0.0
    rsi = rsi_arr[-1] if rsi_arr and rsi_arr[-1] is not None else None
    return _bucket_of(dd, rsi)


def _rebound_estimate(coin_stats, pool_stats, bucket, marginal):
    """
    Blend token-specific empirical stats with cross-sectional pooled stats
    (all coins of the scan) under a Beta prior. Token-specific data wins
    as it accumulates.
    """
    def p_from(hits, n, prior, w):
        return clamp((hits + w * prior) / (n + w), 0.02, 0.95)

    margP = marginal[0] / marginal[1] if marginal[1] >= 40 else 0.30
    h, n_ = coin_stats.get(bucket, (0, 0))
    coinP = p_from(h, n_, margP, 6)
    if pool_stats:
        ph, pn = pool_stats.get(bucket, (0, 0))
        poolP = p_from(ph, pn, margP, 6)
        w_pool = 0.55 if n_ < 15 else 0.30
        return clamp((1 - w_pool) * coinP + w_pool * poolP, 0.02, 0.95), n_
    return coinP, n_


def opportunity_score(coin):
    """Default ranking: the risk-guarded buy score.

    Old cached coins without a buy score fall back to the original formula.
    """
    def num(name):
        try:
            return float(getattr(coin, name, 0) or 0)
        except (TypeError, ValueError):
            return 0.0
    if num("buy_score") > 0:
        return num("buy_score")
    return (num("dip_score") * 0.5 + num("rebound_prob") * 0.5
            - num("risk") * 0.25)


def further_dip_forecast(closes, risk=50.0, horizon=14, depth=0.05):
    """
    Estimate the odds of a lower low inside the next *horizon* sessions.

    The estimate is empirical: every historical day is followed forward and
    classified by its 90-day drawdown / RSI bucket.  The current bucket is
    blended with the token's marginal base rate under a Beta prior.  The
    risk score is only a small calibration nudge; the historical paths do
    the real work.

    Returns percentages for:
      any  - at least one lower low at any point in the window
      deep - a low at least *depth* (default 5%) below today's price
    """
    vals = []
    for x in (closes or []):
        try:
            x = float(x)
        except (TypeError, ValueError):
            continue
        if x > 0 and math.isfinite(x):
            vals.append(x)
    risk = clamp(float(risk if risk is not None else 50.0), 0.0, 100.0)
    horizon = int(clamp(int(horizon), 5, 60))
    depth = clamp(float(depth), 0.01, 0.30)

    def fallback():
        # Not enough history for a real conditional sample.  Keep this
        # deliberately conservative and mark it unreliable in the payload.
        any_p = clamp(0.58 + (risk - 50.0) * 0.004, 0.30, 0.94)
        deep_p = clamp(0.22 + (risk - 50.0) * 0.004, 0.05, 0.72)
        return {
            "any": round(any_p * 100.0, 1),
            "deep": round(deep_p * 100.0, 1),
            "risk": round(risk, 1),
            "horizon": horizon,
            "depth": depth,
            "samples": 0,
            "reliable": False,
        }

    n = len(vals)
    if n < horizon + 60:
        return fallback()

    rsi_arr = rsi_series(vals, 14)

    def dd90(i):
        lo = max(0, i - 89)
        hi = max(vals[lo:i + 1])
        return (hi - vals[i]) / hi if hi > 0 else 0.0

    stats_any = {}
    stats_deep = {}
    marginal_any = [0, 0]
    marginal_deep = [0, 0]
    for i in range(60, n - horizon):
        c = vals[i]
        low = min(vals[i + 1:i + horizon + 1])
        b = _bucket_of(dd90(i), rsi_arr[i] if i < len(rsi_arr) else None)
        hit_any = low < c * 0.999
        hit_deep = low <= c * (1.0 - depth)
        for stats, marg, hit in ((stats_any, marginal_any, hit_any),
                                 (stats_deep, marginal_deep, hit_deep)):
            cell = stats.setdefault(b, [0, 0])
            cell[1] += 1
            marg[1] += 1
            if hit:
                cell[0] += 1
                marg[0] += 1

    bucket = _current_bucket(vals, rsi_arr)

    def blend(stats, marginal, prior):
        h, count = stats.get(bucket, (0, 0))
        total_h, total_n = marginal
        base = (total_h / total_n) if total_n >= 40 else prior
        bucket_p = (h + 6.0 * base) / (count + 6.0)
        marg_p = ((total_h + 6.0 * base) / (total_n + 6.0)
                  if total_n else base)
        if count >= 20:
            p = 0.75 * bucket_p + 0.25 * marg_p
        elif count >= 8:
            p = 0.50 * bucket_p + 0.50 * marg_p
        else:
            p = 0.25 * bucket_p + 0.75 * marg_p
        return p, count

    any_p, samples = blend(stats_any, marginal_any, 0.72)
    deep_p, _ = blend(stats_deep, marginal_deep, 0.28)

    # Modest calibration toward the composite risk valuation.  The
    # empirical conditional rate remains the primary input.
    any_p = clamp(any_p + (risk - 50.0) * 0.0015, 0.05, 0.98)
    deep_p = clamp(deep_p + (risk - 50.0) * 0.0015, 0.01, 0.90)
    any_p = max(any_p, deep_p)
    return {
        "any": round(any_p * 100.0, 1),
        "deep": round(deep_p * 100.0, 1),
        "risk": round(risk, 1),
        "horizon": horizon,
        "depth": depth,
        "samples": samples,
        "reliable": samples >= 8,
    }


def analyze_coin(coin, btc_regime=None, pool_stats=None):
    """
    Deep study of the token's full chart history.
    Fills coin.metrics, dip_score, rebound_prob, risk, quality, verdict,
    target_price, flags.
    """
    closes = coin.closes
    vols = coin.volumes
    n = len(closes)
    price = coin.price or (closes[-1] if closes else 0.0)
    M = coin.metrics

    # ---- global gates / quality ------------------------------------------
    flags = []
    if coin.metrics.get("data_stale"):
        flags.append("chart served from stale cache (older than TTL — "
                     "data may be a few hours old)")
    blocked = None
    if coin.mcap < MIN_MARKET_CAP:
        blocked = "market cap below $%.0fM" % (MIN_MARKET_CAP / 1e6)
    if is_stablecoin(coin.symbol, coin.name, coin.categories):
        blocked = "stablecoin"
    if is_lst(coin.symbol, coin.name, coin.categories):
        blocked = "liquid staking token"
    if is_rwa_or_gold(coin.symbol, coin.name, coin.categories):
        blocked = blocked or "tokenized RWA / pegged asset"
    if is_wrapped_major(coin.symbol, coin.name, coin.categories):
        blocked = blocked or "wrapped blue-chip asset"
    circ_ratio = coin.circ_ratio
    ub, upen, uwarnings, uslug, ubadge = assess_unlocks(
        coin.cg_id, circ_ratio, getattr(coin, "jump_pct", 0.0))
    coin.llama_slug = uslug or slugify(coin.name)
    coin.unlock_badge = ubadge
    if ub:
        blocked = blocked or ub

    quality = 50.0
    # Rank is a maturity hint, not a licence to ignore small Base memecoins.
    if coin.rank and coin.rank <= 50: quality += 12
    elif coin.rank and coin.rank <= 150: quality += 8
    elif coin.rank and coin.rank <= 300: quality += 4
    elif coin.rank and coin.rank <= 1000: quality += 0
    else: quality -= 2
    if 25e6 <= coin.mcap <= 500e6:
        quality += 5
    elif coin.mcap < 5e6:
        quality -= 8; flags.append("micro-cap")
    vmc = coin.vol_mcap
    if MIN_DAILY_VOL_MCAP_RATIO <= vmc <= 0.10: quality += 15
    elif 0.10 < vmc <= 0.35: quality += 8
    elif vmc < MIN_DAILY_VOL_MCAP_RATIO:
        quality -= 20; flags.append("thin volume")
    elif vmc > MAX_DAILY_VOL_MCAP_RATIO:
        quality -= 15; flags.append("abnormal turnover")
    if n >= 300: quality += 8
    elif n >= MATURE_AGE_DAYS: quality += 3
    elif n >= MIN_AGE_DAYS: quality += 0; flags.append("young chart")
    else:
        blocked = blocked or "insufficient chart history (%d days)" % n
    if getattr(coin, "n_platforms", 0) > 1:
        quality -= 8
        flags.append("bridged multi-chain token — Base liquidity is only "
                     "part of the reported volume/mcap")
    if upen >= 10:
        quality -= 10; flags.append("unlock pressure")
    quality = clamp(quality, 0, 100)

    if blocked:
        coin.verdict = "EXCLUDED"
        coin.flags = [blocked]
        coin.dip_score = coin.rebound_prob = coin.risk = coin.quality = 0.0
        coin.metrics = {"blocked": blocked}
        return coin

    # ---- core indicators ---------------------------------------------------
    rsi_arr = rsi_series(closes, 14)
    rsi = rsi_arr[-1] if rsi_arr[-1] is not None else 50.0
    s20 = sma(closes, 20)
    s50 = sma(closes, 50)
    s100 = sma(closes, 100)
    s200 = sma(closes, 200) if n >= 200 else None

    # drawdowns
    hi90 = max(closes[-90:]) if n >= 90 else max(closes)
    dd90 = (hi90 - price) / hi90
    hi_all = max(closes)
    dd_all = (hi_all - price) / hi_all

    # bollinger z-score (20, 2)
    mean20 = s20 if s20 else statistics.mean(closes[-20:])
    sd20 = stdev(closes[-20:])
    z20 = (price - mean20) / sd20 if sd20 > 0 else 0.0

    # trend structure
    slope60 = linreg_slope(closes[-60:])
    slope15 = linreg_slope(closes[-15:])
    ret7 = (price / closes[-8] - 1.0) if n >= 8 else 0.0
    ret30 = (price / closes[-31] - 1.0) if n >= 31 else 0.0
    ret60 = (price / closes[-61] - 1.0) if n >= 61 else ret30
    ret3 = (price / closes[-4] - 1.0) if n >= 4 else 0.0
    # Daily closes are our ground truth; market percentages fill short charts.
    coin.chg30 = ret30 * 100.0
    coin.chg60 = ret60 * 100.0

    # volume structure
    v30 = statistics.mean(vols[-30:]) if len(vols) >= 30 else (vols[-1] if vols else 0)
    v90max = max(vols[-90:]) if len(vols) >= 30 else max(vols or [0])
    v7 = statistics.mean(vols[-7:]) if len(vols) >= 7 else v30
    cap_ratio = (v90max / v30) if v30 > 0 else 0.0          # capitulation spike
    dryup = (v7 / v30) if v30 > 0 else 1.0                  # current vs baseline

    # stabilization evidence
    lows = _swing_lows(closes, window=60)
    days_since_low = n - 1 - lows[-1][0] if lows else 0
    # "higher lows" = the post-dip low is holding: after the lowest recent
    # point, no lower low has been made and price has lifted off it
    lows_recent = [v for i, v in lows if i >= n - 90]
    low_seg = closes[-60:]
    low_off = n - len(low_seg)
    li = low_seg.index(min(low_seg))
    dip_low = low_seg[li]
    after = closes[low_off + li + 1:]
    higher_lows = (len(after) >= 3 and min(after) >= dip_low * 0.999
                   and price > dip_low * 1.01)
    M["dip_low"] = dip_low

    # recent volatility compression
    rets = [closes[i] / closes[i - 1] - 1.0 for i in range(max(1, n - 60), n)]
    vol60 = stdev(rets) * 100
    rets10 = [closes[i] / closes[i - 1] - 1.0 for i in range(max(1, n - 10), n)]
    vol10 = stdev(rets10) * 100
    vol_compress = vol10 < vol60 * 0.75

    support = _support_distance(closes)

    M.update({
        "price": price, "rsi": rsi, "sma20": s20, "sma50": s50,
        "sma100": s100, "sma200": s200, "dd90": dd90, "dd_all": dd_all,
        "z20": z20, "slope60": slope60, "slope15": slope15,
        "ret7": ret7, "ret30": ret30, "ret60": ret60, "ret3": ret3,
        "cap_ratio": cap_ratio, "dryup": dryup,
        "days_since_low": days_since_low, "higher_lows": higher_lows,
        "vol60": vol60, "vol10": vol10, "vol_compress": vol_compress,
        "support_dist": support[0] if support else None,
        "support_level": support[1] if support else None,
        "circ_ratio": circ_ratio, "vol_mcap": vmc,
    })

    # ------------------------------------------------------------------
    # (A) DIP SCORE — how real/organic/attractive is this dip?
    # ------------------------------------------------------------------
    # recent oversold evidence: being deeply oversold within the last 10
    # sessions counts even if RSI has already curled up (bottoming behaviour)
    rsi_recent = [x for x in rsi_arr[-10:] if x is not None]
    rsi_min10 = min(rsi_recent) if rsi_recent else rsi
    z_recent = []
    for j in range(max(0, n - 10), n):
        lo, hi_i = j - 19, j
        if lo >= 0:
            w = closes[lo:hi_i + 1]
            m_, sd_ = statistics.mean(w), stdev(w)
            if sd_ > 0:
                z_recent.append((closes[j] - m_) / sd_)
    z_min10 = min(z_recent) if z_recent else z20
    M["rsi_min10"] = rsi_min10
    M["z_min10"] = z_min10

    depth = clamp((dd90 - 0.10) / 0.33)
    if dd90 > 0.65:                      # broken / capitulated too far
        depth *= 0.75
        flags.append("extreme drawdown")
    oversold = (1.0 if rsi_min10 < 28 else 0.85 if rsi_min10 < 33 else
                0.6 if rsi_min10 < 38 else 0.35 if rsi_min10 < 43 else 0.1)
    zscore = (1.0 if z_min10 <= -2.2 else 0.8 if z_min10 <= -1.8 else
              0.55 if z_min10 <= -1.4 else 0.3 if z_min10 <= -1.0 else 0.0)

    stabil = 0.0
    if days_since_low >= 4: stabil += 0.35
    if days_since_low >= 8: stabil += 0.15
    if higher_lows: stabil += 0.30
    if vol_compress: stabil += 0.20
    if ret3 > -0.03 and ret7 > -0.10: stabil += 0.10
    stabil = clamp(stabil)

    support_score = 0.0
    if support and support[0] is not None:
        d = support[0]
        support_score = 1.0 if d <= 0.04 else 0.8 if d <= 0.08 else 0.5 if d <= 0.15 else 0.2

    volcap = 0.0
    if cap_ratio >= 2.0 and dryup <= 1.1:
        volcap = 1.0                      # classic capitulation + dry-up
    elif cap_ratio >= 1.5:
        volcap = 0.6
    elif dryup < 0.7:
        volcap = 0.3                      # seller exhaustion

    dip_score = 100 * (0.30 * depth + 0.20 * oversold + 0.15 * zscore +
                       0.15 * stabil + 0.10 * support_score + 0.10 * volcap)

    # ------------------------------------------------------------------
    # (C) FURTHER-DIP RISK — chance of another substantial leg down
    # ------------------------------------------------------------------
    # Group correlated evidence into a few capped blocks instead of summing
    # every bearish flag.  The old raw sum saturated at 97 for almost every
    # token in a market-wide selloff, which destroyed ranking resolution.
    trend_risk = 0.0
    if s200:
        if price < s200:
            # 16 points for losing the 200DMA, up to 18 more for how far below.
            below = clamp((s200 / price - 1.0) / 0.50)
            trend_risk = 16.0 + 18.0 * below
    else:
        trend_risk = 6.0
    trend_risk += 10.0 * clamp(-slope60 / 0.80)       # 60d trend, %/day
    trend_risk += 8.0 * clamp((-ret30 - 0.08) / 0.32)  # speed of the fall
    trend_risk = min(42.0, trend_risk)

    panic_risk = 0.0
    panic_risk += 8.0 * clamp((-ret7 - 0.05) / 0.15)   # last-week capitulation
    if days_since_low <= 2:
        panic_risk += 6.0
    elif days_since_low <= 5:
        panic_risk += 3.0
    if not higher_lows and dd90 > 0.30:
        panic_risk += 5.0                              # still no floor
    if vol10 > vol60 * 1.20:
        panic_risk += 4.0                              # volatility expanding
    panic_risk = min(20.0, panic_risk)

    risk = 3.0 + trend_risk + panic_risk
    bear = bool(btc_regime and btc_regime.get("bear"))
    if bear:
        risk += 8.0
    if n >= 200 and s100 and price < s100 * 0.85:
        risk += 4.0
    if upen:
        risk += min(12.0, upen * 1.2)    # unlock pressure raises knife risk
    if slope60 < -0.60 and ret7 < -0.10 and not higher_lows:
        risk += 4.0                      # accelerating lower, not basing
    if dd_all > 0.85 and not higher_lows:
        risk += 3.0                      # broken long-term structure

    # Basing evidence earns relief, but only up to 24 points.  A real higher
    # low plus volatility compression can pull a token out of the knife zone;
    # one green day alone cannot.
    relief = 0.0
    if higher_lows:
        relief += 8.0
    if vol_compress:
        relief += 5.0
    if stabil >= 0.60:
        relief += 5.0
    if days_since_low >= 10 and higher_lows:
        relief += 3.0
    if slope60 >= -0.15:
        relief += 3.0
    risk -= min(24.0, relief)
    risk = clamp(risk, 2, 96)

    # ------------------------------------------------------------------
    # (B) REBOUND PROBABILITY — >= +20% within ~30 days
    # ------------------------------------------------------------------
    coin_stats, marginal = _day_bucket_stats(closes, rsi_arr, 0.20, 30)
    bucket = _current_bucket(closes, rsi_arr)
    histP, hist_n = _rebound_estimate(coin_stats, pool_stats, bucket, marginal)

    # upside room to natural targets
    t1 = (s50 / price - 1.0) if s50 else 0.0
    t2 = (hi90 / price - 1.0) * 0.80 if hi90 > 0 else 0.0   # recover 80% of the fall
    room = max(t1, t2, 0.0)
    room_norm = clamp(room / 0.30)
    if slope60 < 0:
        # mean-reversion room never materialises in a grinding downtrend
        room_norm *= (1 - 0.6 * clamp(-slope60 / 0.5, 0.0, 0.6))

    # if not even +20% of room exists, hard-limit the probability
    room_ok = room >= 0.20

    # calibrated expert/logit blend of the classic dip-buying factors
    base = 32.0
    depth_bonus = (20 * clamp((dd90 - 0.10) / 0.20)
                   * (1 - 0.5 * clamp((dd90 - 0.45) / 0.30)))
    if not higher_lows and slope60 < -0.20:
        # deep drawdown with the low NOT holding = falling knife, not a dip
        depth_bonus *= 0.45
    if rsi_min10 < 30:
        over_rec = 10 if slope15 > -0.05 else 4
    elif rsi_min10 < 38:
        over_rec = 6 if slope15 > -0.05 else 2
    elif rsi_min10 < 43:
        over_rec = 3
    else:
        over_rec = 0
    stab_bonus = 14 * stabil
    room_bonus = 10 * room_norm
    liq_bonus = 5 if 0.02 <= vmc <= 0.20 else (3 if vmc <= 0.35 else 0)
    struct_bonus = 5 if (s200 and price >= s200) else (-3 if s200 else 0)
    qual_bonus = 5 if quality >= 70 else 0
    emp = 0.25 * (histP - 0.30) * 60          # empirical evidence, shrunk
    raw = (base + depth_bonus + over_rec + stab_bonus + room_bonus
           + liq_bonus + struct_bonus + qual_bonus + emp)
    bear = bool(btc_regime and btc_regime.get("bear"))
    if bear:
        raw -= 8
    if upen:
        raw -= upen                 # unlock pressure directly lowers the rebound odds
    if not room_ok:
        raw *= 0.45
    rebound_prob = clamp(raw - 0.35 * risk, 2, 97)

    # unlock gate — hard block after computing (so we keep metrics)
    if ub:
        coin.verdict = "EXCLUDED"
        coin.flags = flags + ["UNLOCK DANGER: " + ub] + uwarnings
        coin.dip_score = dip_score
        coin.rebound_prob = rebound_prob
        coin.risk = 99.0
        coin.quality = 0.0
        return coin

    # ------------------------------------------------------------------
    # (D) VERDICT + target
    # ------------------------------------------------------------------
    target_price = max(price * 1.20, s50 if s50 else 0.0, hi90 * 0.80 if hi90 else 0.0)

    deep_enough = dd_all >= 0.15     # not trapped near the 1-year high
    # Publish the components before scoring: compute_buy_score reads them from
    # the coin.  Leaving them unset made the first pass score every token as
    # if its risk were 100, producing a wall of zero BUY scores until the
    # optional sentiment pass refreshed it.
    coin.dip_score = dip_score
    coin.rebound_prob = rebound_prob
    coin.risk = risk
    coin.quality = quality
    buy_score = compute_buy_score(coin)
    if (buy_score >= 68 and dip_score >= 52 and rebound_prob >= 47
            and risk <= 48 and quality >= 52 and room_ok and deep_enough
            and (slope60 > -0.25 or higher_lows)):
        verdict = "STRONG DIP BUY"
    elif (buy_score >= 53 and dip_score >= 40 and rebound_prob >= 38
            and risk <= 60 and deep_enough
            and (slope60 > -0.30 or higher_lows)):
        verdict = "WATCHLIST"
    elif (buy_score >= 40 and dip_score >= 30 and rebound_prob >= 32
            and risk <= 75 and dd_all >= 0.10):
        verdict = "SPECULATIVE"
    elif (risk >= 75 and not higher_lows) or risk >= 80:
        verdict = "FALLING KNIFE"
    else:
        verdict = "PASS"

    # gate analysis: exactly what is missing for the STRONG verdict
    near = []
    if verdict != "STRONG DIP BUY":
        if dip_score < 55:
            near.append("DIP %.0f (need 55+)" % dip_score)
        if rebound_prob < 50:
            near.append("REBOUND %.0f%% (need 50%%+)" % rebound_prob)
        if risk > 50:
            near.append("RISK %.0f (limit 50)" % risk)
        if quality < 55:
            near.append("QUALITY %.0f (need 55+)" % quality)
        if not room_ok:
            near.append("insufficient room for a +20% move")
        if not (slope60 > -0.25 or higher_lows):
            near.append("trend still falling (no basing confirmation)")
        if not deep_enough:
            near.append("only %.0f%% below 1-year high (buying near yearly ATH — trap risk)"
                        % (dd_all * 100))
        if buy_score < 68:
            near.append("BUY score %.0f (need 68+)" % buy_score)
    M["near_miss"] = near

    if hist_n < 15:
        flags.append("thin history for stats")

    coin.flags = flags + [w for w in uwarnings if w not in flags]
    coin.dip_score = round(dip_score, 1)
    coin.rebound_prob = round(rebound_prob, 1)
    coin.risk = round(risk, 1)
    coin.quality = round(quality, 1)
    coin.buy_score = round(buy_score, 1)
    coin.verdict = verdict
    coin.target_price = round(target_price, 6) if target_price else 0.0
    M["histP"] = histP
    M["hist_n"] = hist_n
    M["room"] = room
    M["room_ok"] = room_ok
    M["buy_score"] = coin.buy_score
    return coin


def compute_buy_score(coin):
    """Risk-guarded buy score (0..100) for the default ranking.

    This is the "do I actually want to bid this?" number: chart quality and
    +20% odds carry the score, while further-dip risk is subtracted twice and
    hard-caps knife candidates. Deep-but-stabilising pullbacks get a modest
    bonus; a token still making new lows or sitting at its yearly high does
    not. Social sentiment is a small confidence-weighted nudge.
    """
    q = float(getattr(coin, "quality", 0) or 0)
    reb = float(getattr(coin, "rebound_prob", 0) or 0)
    dip = float(getattr(coin, "dip_score", 0) or 0)
    risk = float(getattr(coin, "risk", 100) or 100)
    m = getattr(coin, "metrics", None) or {}
    chg30 = float(m.get("ret30", getattr(coin, "chg30", 0) / 100.0) or 0)
    chg60 = float(m.get("ret60", getattr(coin, "chg60", 0) / 100.0) or 0)
    ret7 = float(m.get("ret7", 0) or 0)
    dd_all = float(m.get("dd_all", 0) or 0)
    higher_lows = bool(m.get("higher_lows"))
    slope60 = float(m.get("slope60", 0) or 0)
    base = (0.34 * q + 0.30 * reb + 0.20 * dip + 0.16 * (100.0 - risk))

    # Prefer a washed-out but stabilising 1-2 month pullback; fade anything
    # that is still accelerating lower or has barely pulled back at all.
    if -0.55 <= chg30 <= -0.08:
        base += 7.0
    elif chg30 < -0.55:
        base -= 5.0
    if -0.65 <= chg60 <= -0.10:
        base += 4.0
    if chg30 > -0.06 and chg60 > -0.14:
        base -= 15.0
    if chg30 < -0.18 and ret7 < -0.10:
        base -= 5.0
    if not higher_lows and slope60 < -0.35:
        base -= 6.0

    # Further-dip risk dominates the tail: a high-risk setup must not be able
    # to look attractive just because its past rebound rate is high.
    if risk >= 55:
        base -= (risk - 55.0) * 0.95
    elif risk >= 40:
        base -= (risk - 40.0) * 0.45
    base += sentiment_adjustment(coin)
    score = clamp(base, 0.0, 100.0)
    if dd_all < 0.12:
        score = min(score, 45.0)
    if risk >= 80:
        score = 0.0                       # EXTREME: skip, no bid at any rank
    elif risk >= 75:
        # Keep a descending penalty instead of flattening every knife to 18,
        # so a 78-risk setup still ranks below a 75-risk one.
        score = min(score, max(0.0, 30.0 - (risk - 75.0) * 1.2))
    elif risk >= 65:
        score = min(score, 30.0)
    elif risk >= 55:
        score = min(score, 48.0)
    if q < 30:
        score = min(score, 55.0)
    return round(score, 1)


def refresh_buy_score(coin):
    """Recompute buy score after optional sentiment arrives."""
    coin.buy_score = compute_buy_score(coin)
    coin.metrics["buy_score"] = coin.buy_score
    return coin.buy_score


def _buy_round(p):
    """Round a limit price to a sane tick without collapsing tiny tokens."""
    p = float(p)
    if p >= 1000:
        return round(p, 2)
    if p >= 1:
        return round(p, 4)
    if p >= 0.01:
        return round(p, 6)
    if p >= 0.0001:
        return round(p, 8)
    return round(p, 10)


def _support_cluster(closes, metrics, price):
    """Nearest technical support shelf below spot (swings, MAs, Bollinger)."""
    cands = []
    for window in (8, 14, 30):
        try:
            for _, v in _swing_lows(closes, window)[-5:]:
                if price * 0.55 < v < price * 0.995:
                    cands.append(float(v))
        except Exception:
            pass
    for key in ("sma20", "sma50", "sma100"):
        v = metrics.get(key)
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = 0.0
        if price * 0.55 < v < price * 0.995:
            cands.append(v)
    try:
        mean20 = float(metrics.get("sma20") or statistics.mean(closes[-20:]))
        sd20 = stdev(closes[-20:])
        lower = mean20 - 2.0 * sd20
        if price * 0.55 < lower < price * 0.995:
            cands.append(lower)
    except Exception:
        pass
    try:
        hi = max(closes[-90:])
        lo = min(closes[-90:])
        for ratio in (0.236, 0.382, 0.5, 0.618):
            v = hi - (hi - lo) * ratio
            if price * 0.55 < v < price * 0.995:
                cands.append(v)
    except Exception:
        pass
    if not cands:
        return None
    cands.sort()
    pivot = cands[-1]
    group = [v for v in cands if abs(v - pivot) <= pivot * 0.02]
    return sum(group) / len(group)


def compute_buy_plan(coin):
    """Build a risk-aware limit-buy ladder from support, ATR and quality.

    Returns a plain dict so the TUI, GUI and tests can share one model.
    The primary recommendation is the balanced limit; fast and patient are
    higher/lower fills for splitting an order.
    """
    closes = [float(x) for x in (getattr(coin, "closes", []) or [])
              if isinstance(x, (int, float)) and x > 0]
    price = float(getattr(coin, "price", 0) or (closes[-1] if closes else 0))
    if len(closes) < 30 or price <= 0:
        return None
    metrics = getattr(coin, "metrics", {}) or {}
    quality = clamp(float(getattr(coin, "quality", 50) or 0), 0, 100)
    risk = clamp(float(getattr(coin, "risk", 50) or 0), 0, 100)
    rebound = clamp(float(getattr(coin, "rebound_prob", 35) or 0), 0, 100)
    rsi = float(metrics.get("rsi", 50) or 50)
    slope = float(metrics.get("slope60", 0) or 0)
    higher_lows = bool(metrics.get("higher_lows"))

    # Daily absolute-return ATR proxy: robust on close-only history.
    rets = []
    for i in range(max(1, len(closes) - 15), len(closes)):
        if closes[i - 1] > 0:
            rets.append(abs(closes[i] / closes[i - 1] - 1.0))
    atr_pct = statistics.mean(rets) if rets else 0.025
    atr_pct = clamp(atr_pct, 0.006, 0.20)
    atr = price * atr_pct

    support = _support_cluster(closes, metrics, price)
    support_dist = ((price - support) / price) if support else None

    discount = 0.012 + 0.50 * atr_pct
    if rsi < 30:
        discount -= 0.005          # already oversold; do not demand a huge gap
    elif rsi > 60:
        discount += 0.012          # still extended; wait for a deeper flush
    if slope < -0.002:
        discount += 0.006          # falling trend needs more cushion
    elif slope > 0.002:
        discount -= 0.004          # healthy uptrend: shallow pullback is enough
    discount += max(0.0, risk - 50.0) / 100.0 * 0.05
    discount -= max(0.0, quality - 60.0) / 100.0 * 0.01
    discount = clamp(discount, 0.012, 0.16)

    raw = price * (1.0 - discount)
    if support and support >= price * 0.86:
        raw = min(raw, support * 0.997)
    raw = clamp(raw, price * 0.84, price * 0.988)

    # The reference terminal's risk-based fast fill: 2.5-10.5% below spot,
    # widened on a fresh dump or a green day that may mean-revert. It cannot
    # sit below the balanced tranche or the ladder would be inverted.
    chg24 = float(getattr(coin, "chg24", 0) or 0)
    if not chg24 and len(closes) >= 2 and closes[-2]:
        chg24 = (price / closes[-2] - 1.0) * 100.0
    quick_pct = 2.5 + risk * 0.065
    if chg24 > 5.0 or chg24 < -6.0:
        quick_pct += 1.5
    quick_pct = clamp(quick_pct, 2.5, 10.5) / 100.0
    quick = price * (1.0 - quick_pct)
    fast = clamp(quick, raw * 1.002, price * 0.995)
    patient = max(raw - atr * 0.90, price * 0.80)
    patient = min(patient, raw * 0.985)

    recent_low = min(closes[-20:])
    # The stop sits below the deepest planned tranche, not at it; otherwise a
    # patient fill would be stopped out on the same candle.
    stop = min(recent_low * 0.985, patient - atr * 0.45)
    stop = max(0.0, min(stop, raw * 0.94))

    # Keep the tactical target attainable.  A 1-year-high target can make a
    # 4% stop look like a fantasy 20R trade, which is useless for sizing.
    tactical = raw + 3.0 * atr
    prior_target = float(getattr(coin, "target_price", 0) or 0)
    if prior_target > raw * 1.06:
        target = min(prior_target, tactical)
    else:
        target = tactical
    target = max(target, raw * 1.06)
    reward = target - raw
    risk_amt = raw - stop
    rr = (reward / risk_amt) if risk_amt > 0 else 0.0

    distance = (price - raw) / price
    fill_days = int(clamp(round((distance / max(atr_pct, 0.005)) * 3.0), 1, 60))

    confidence = 48.0 + 0.30 * quality + 0.18 * rebound - 0.28 * risk
    if support_dist is not None and 0.02 <= support_dist <= 0.10:
        confidence += 8.0
    elif support_dist is not None and support_dist > 0.14:
        confidence -= 8.0
    if rsi < 35:
        confidence += 4.0
    elif rsi > 60:
        confidence -= 4.0
    if higher_lows:
        confidence += 4.0
    if getattr(coin, "unlock_badge", "OK") not in ("OK", ""):
        confidence -= 10.0
    if getattr(coin, "n_platforms", 1) > 1:
        confidence -= 4.0
    confidence -= max(0.0, distance - 0.08) * 100.0 * 0.8
    confidence = clamp(confidence, 5.0, 95.0)

    warnings = []
    if risk >= 60:
        warnings.append("High falling-knife risk: split the order and keep size small.")
    if support_dist is not None and support_dist > 0.12:
        warnings.append("Nearest support is far below spot; the patient tranche may not fill soon.")
    if quality < 55:
        warnings.append("Quality score is below 55; this is not a blue-chip setup.")
    if getattr(coin, "unlock_badge", "OK") not in ("OK", ""):
        warnings.append("Unlock pressure is active: a limit fill can still bleed.")
    if getattr(coin, "n_platforms", 1) > 1:
        warnings.append("Bridged token: Base liquidity is only part of global volume.")
    if not higher_lows:
        warnings.append("No confirmed higher-low yet; the stop is the invalidation line.")

    if support:
        support_txt = "Nearest support cluster: $%s (%.1f%% below spot)." % (
            ("%.8g" % support), (support_dist or 0) * 100)
    else:
        support_txt = "No clean support shelf; the limit uses the ATR buffer."
    thesis = (
        "Limit %s is %.1f%% below spot. %s "
        "ATR is %.1f%%/day; stop %s, target %s gives %.1fR."
        % (("%.8g" % raw), distance * 100, support_txt, atr_pct * 100,
           ("%.8g" % stop), ("%.8g" % target), rr))

    return {
        "limit": _buy_round(raw),
        "fast": _buy_round(fast),
        "patient": _buy_round(patient),
        "stop": _buy_round(stop),
        "target": _buy_round(target),
        "rr": round(rr, 2),
        "confidence": round(confidence, 1),
        "fill_days": fill_days,
        "atr_pct": round(atr_pct * 100, 2),
        "support": _buy_round(support) if support else None,
        "support_dist": round(support_dist * 100, 2) if support_dist is not None else None,
        "distance_pct": round(distance * 100, 2),
        "quick_pct": round(quick_pct * 100, 2),
        "target_20": _buy_round(price * 1.20),
        "thesis": thesis,
        "warnings": warnings,
    }


# tiny helper attached dynamically to keep Coin slim
def _price_decimals(self):
    p = self.price or 1
    if p >= 1000: return 2
    if p >= 1: return 4
    if p >= 0.01: return 6
    return 8


Coin._price_decimals = _price_decimals


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------

def _universe_gate_reason(c):
    """Human-readable reason a token never reached the study queue."""
    if c.mcap < MIN_MARKET_CAP:
        return "market cap $%.1fM is below the $%.0fM minimum" % (
            c.mcap / 1e6, MIN_MARKET_CAP / 1e6)
    if is_stablecoin(c.symbol, c.name):
        return "stablecoin / pegged cash"
    if is_lst(c.symbol, c.name):
        return "liquid-staking or restaking receipt"
    if is_rwa_or_gold(c.symbol, c.name):
        return "tokenized treasury, gold or RWA"
    if is_wrapped_major(c.symbol, c.name):
        return "wrapped BTC / ETH major"
    ub, _, _, _, _ = assess_unlocks(c.cg_id, c.circ_ratio,
                                    getattr(c, "jump_pct", 0.0))
    if ub:
        return ub
    return ""


def _prescan_priority(c):
    """Cheap market-only ranking used to spend the study budget on dips.

    The old code took the largest market caps first, which pushed every small
    Base meme out before its chart was ever opened. This queue score keeps a
    broad mix and prefers tokens that have already pulled back.
    """
    chg30 = (getattr(c, "chg30", 0.0) or 0.0) / 100.0
    chg7 = (getattr(c, "chg7", 0.0) or 0.0) / 100.0
    vmc = c.vol_mcap if c.mcap else 0.0
    score = 0.0
    if -0.55 <= chg30 <= -0.08:
        score += 32.0
    elif -0.68 <= chg30 < -0.55:
        score += 16.0
    elif chg30 < -0.68:
        score -= 10.0
    elif chg30 > 0.05:
        score -= 18.0
    if -0.25 <= chg7 <= -0.04:
        score += 9.0
    elif chg7 < -0.25:
        score -= 3.0
    if 0.01 <= vmc <= 0.35:
        score += 12.0
    elif vmc < 0.005:
        score -= 12.0
    if c.mcap >= 10e6:
        score += 8.0
    elif c.mcap < 3e6:
        score -= 6.0
    if c.rank and c.rank <= 300:
        score += 4.0
    return score


def _select_candidate_mix(ranked, max_candidates):
    """Pick a tiered study queue so small Base memes are not crowded out.

    Pure market-cap order studies only blue chips; pure dip order studies only
    micro-caps. One third of the budget comes from each size band, then the
    remaining slots go to the best overall prescan scores.
    """
    if len(ranked) <= max_candidates:
        return list(ranked)
    tiers = (
        [c for c in ranked if c.mcap >= 500e6],
        [c for c in ranked if 50e6 <= c.mcap < 500e6],
        [c for c in ranked if c.mcap < 50e6],
    )
    per_tier = max(4, max_candidates // 3)
    chosen = []
    chosen_ids = set()
    for tier in tiers:
        for c in tier[:per_tier]:
            if id(c) not in chosen_ids:
                chosen.append(c)
                chosen_ids.add(id(c))
    for c in ranked:
        if len(chosen) >= max_candidates:
            break
        if id(c) not in chosen_ids:
            chosen.append(c)
            chosen_ids.add(id(c))
    return chosen[:max_candidates]


def run_scan(progress=None, max_candidates=60, include_excluded=False):
    """
    Full pipeline: universe -> gates -> deep chart study -> ranked list.
    Includes a retry pass for rate-limited fetches and skip transparency
    (see LAST_SCAN_INFO after the call).
    """
    coins = fetch_universe(progress)
    coinranking_enrich(coins, progress)   # optional, only with COINRANKING_API_KEY
    compute_supply_jumps(coins)     # live unlock detection via supply snapshots
    # cheap gates first (no API cost); keep the reason for every dropped token
    pool = []
    gated = []
    for c in coins:
        reason = _universe_gate_reason(c)
        if reason:
            gated.append({"symbol": c.symbol, "status": "filtered",
                          "reason": reason})
            continue
        pool.append(c)
    eligible_n = len(pool)
    pool.sort(key=lambda c: (_prescan_priority(c), c.mcap), reverse=True)
    selected = _select_candidate_mix(pool, max_candidates)
    selected_ids = {id(c) for c in selected}
    candidate_cut = [c for c in pool if id(c) not in selected_ids]
    pool = selected

    btc_regime = fetch_btc_regime()

    def _study_one(c):
        """Fetch detail + chart for one coin; return a category-gate reason
        if it should be dropped, otherwise an empty string.  Raises on fetch
        failure."""
        fetch_coin_detail(c, progress)
        if is_stablecoin(c.symbol, c.name, c.categories):
            return "stablecoin category"
        if is_lst(c.symbol, c.name, c.categories):
            return "liquid-staking/restaking category"
        if is_rwa_or_gold(c.symbol, c.name, c.categories):
            return "RWA/gold category"
        if is_wrapped_major(c.symbol, c.name, c.categories):
            return "wrapped-major category"
        fetch_chart_history(c, progress)
        return ""

    results, skipped, category_skips = [], {}, {}
    max_passes = max(1, SCAN_PASSES)   # sweeps after the first, for skipped tokens
    for pass_no in range(1, max_passes + 1):
        retry_syms = set(skipped)
        if pass_no > 1:
            if not retry_syms:
                break
            if progress:
                progress("Retry pass %d/%d for %d token(s): %s…"
                         % (pass_no, max_passes, len(retry_syms),
                            ", ".join(sorted(retry_syms))))
            # let the rate limiter cool down before hammering it again
            _wait(REQ_RATE_LIMIT_MAX_WAIT,
                  "Cooling down rate limits before retry pass %d/%d"
                  % (pass_no, max_passes))
        skipped = {}
        for i, c in enumerate(pool):
            if pass_no > 1 and c.symbol not in retry_syms:
                continue
            if progress:
                progress("Studying %s (pass %d, %d/%d)…"
                         % (c.symbol, pass_no, i + 1, len(pool)))
            try:
                category_gate = _study_one(c)
                if category_gate:
                    category_skips[c.symbol] = category_gate
                    continue
                results.append(c)
            except Exception as e:      # noqa: BLE001
                skipped[c.symbol] = _short_err(e)

    LAST_SCAN_INFO.update({"pool": len(pool), "studied": len(results),
                           "universe": len(coins), "eligible": eligible_n,
                           "gated": len(gated),
                           "skipped": sorted(skipped.items())})

    # pass 2: pooled cross-sectional rebound statistics (all histories)
    pool_stats = {}
    marginal_acc = [0, 0]
    for c in results:
        try:
            st, mg = _day_bucket_stats(c.closes, rsi_series(c.closes, 14))
            for b, (h, n_) in st.items():
                cell = pool_stats.setdefault(b, [0, 0])
                cell[0] += h
                cell[1] += n_
            marginal_acc[0] += mg[0]
            marginal_acc[1] += mg[1]
        except Exception:
            pass

    # pass 3: deep analysis with pooled stats
    for i, c in enumerate(results):
        if progress:
            progress("Scoring %s (%d/%d)…" % (c.symbol, i + 1, len(results)))
        analyze_coin(c, btc_regime, pool_stats)

    # pass 4: optional social sentiment, strongest chart candidates first.
    # It is a small nudge, never a substitute for the tape, and a missing
    # topic/rate limit is skipped instead of failing the scan.
    sentiment_n = 0
    if os.environ.get("BASEDTRADER_SENTIMENT", "1") != "0":
        social = sorted(results, key=lambda c: c.buy_score, reverse=True)
        social = social[:SENTIMENT_LIMIT]
        for i, c in enumerate(social):
            if progress:
                progress("Social sentiment %s (%d/%d)…"
                         % (c.symbol, i + 1, len(social)))
            try:
                if fetch_lunarcrush_sentiment(c):
                    refresh_buy_score(c)
                    sentiment_n += 1
            except Exception:       # noqa: BLE001 — optional signal
                pass

    # per-token verification: every pool coin gets an explicit status so we
    # can always answer "was this fetch really successful?"
    stale_syms = [c.symbol for c in results if c.metrics.get("data_stale")]
    detail = list(gated)
    for c in pool:
        if c in results:
            detail.append({"symbol": c.symbol,
                           "status": "stale" if c.metrics.get("data_stale")
                                    else "ok"})
        elif c.symbol in skipped:
            detail.append({"symbol": c.symbol, "status": "skipped",
                           "reason": skipped[c.symbol]})
        else:
            detail.append({"symbol": c.symbol, "status": "filtered",
                           "reason": category_skips.get(
                               c.symbol,
                               "excluded by gates (stable/RWA/unlock/…)")})
    for c in candidate_cut:
        detail.append({
            "symbol": c.symbol, "status": "filtered",
            "reason": "not studied: candidate cap is %d (raise --max-candidates "
                      "to include it)" % max_candidates})
    LAST_SCAN_INFO.update({
        "verified": len(results) - len(stale_syms),
        "stale": stale_syms,
        "detail": detail,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "coingecko" if all(getattr(c, "source", "cg") == "cg"
                                      for c in results) else "mixed/paprika",
        "sentiment": sentiment_n,
    })
    # persistent log so the answer survives after the app closes
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(os.path.join(CACHE_DIR, "last_scan.json"), "w") as f:
            json.dump(LAST_SCAN_INFO, f, indent=1)
    except Exception:   # noqa: BLE001
        pass

    results = [c for c in results if include_excluded or c.verdict != "EXCLUDED"]
    results.sort(key=opportunity_score, reverse=True)
    return results


# --------------------------------------------------------------------------
# Offline simulator — lets the whole engine be tested without network
# --------------------------------------------------------------------------

def _mk_series(regime, days=365, seed=None):
    """Generate realistic daily closes for a given regime."""
    import random
    rng = random.Random(seed if seed is not None else hash(regime) % (2 ** 31))
    closes = [100.0]
    vols = [1.0e6]
    phase = regime

    def step(drift, vol):
        r = rng.gauss(drift, vol)
        return max(0.2, closes[-1] * (1 + r))

    if phase == "healthy_dip":        # cycles: uptrend -> dip -> recovery -> dip -> basing now
        closes, vols = [100.0], [1.0e6]
        for i in range(150):          # uptrend
            closes.append(step(0.0011, 0.018)); vols.append(1.0e6)
        for i in range(18):           # dip #1 (-30%)
            closes.append(step(-0.020, 0.025)); vols.append(3.0e6 if i < 8 else 1.2e6)
        for i in range(30):           # fast recovery (+27%)
            closes.append(step(0.0080, 0.02)); vols.append(1.6e6)
        for i in range(132):          # gentle up
            closes.append(step(0.0004, 0.012)); vols.append(1.0e6)
        for i in range(23):           # dip #2 (-25%)
            closes.append(step(-0.013, 0.02)); vols.append(3.5e6 if i < 8 else 1.3e6)
        for i in range(12):           # basing now, ends ~12d after the low
            closes.append(step(0.0030, 0.005)); vols.append(0.9e6)
        return closes, vols
    if phase == "freefall":           # sustained collapse, still falling
        for i in range(200):
            closes.append(step(0.0008, 0.02))
        for i in range(165):
            closes.append(step(-0.011, 0.035))
            vols.append(2.5e6)
        return closes, vols
    if phase == "grinder":            # long slow bleed, no capitulation
        for i in range(365):
            closes.append(step(-0.0035, 0.013))
            vols.append(0.8e6)
        return closes, vols
    if phase == "range_top":          # grinding near the 1-year high, shallow dip
        import math as _m
        for i in range(300):          # low oscillation well below the eventual peak
            closes.append(max(0.2, 105 + 5 * _m.sin(i / 15.0)
                              + rng.gauss(0, 0.005) * 105))
            vols.append(1.2e6)
        for i in range(53):           # grind up to the yearly high (recent!)
            closes.append(closes[-1] * (1 + 0.0018 + rng.gauss(0, 0.004)))
            vols.append(1.2e6)
        for i in range(12):           # shallow ~12% dip from that top
            closes.append(closes[-1] * (1 - 0.010 + rng.gauss(0, 0.004)))
            vols.append(1.0e6)
        return closes, vols
    if phase == "flat":               # stablecoin-like
        for i in range(365):
            closes.append(1.0 + rng.gauss(0, 0.0008))
            vols.append(5.0e5)
        return closes, vols
    if phase == "uptrend_no_dip":     # strong uptrend, never dipped
        for i in range(365):
            closes.append(step(0.0025, 0.018))
            vols.append(2.0e6)
        return closes, vols
    if phase == "unlock_bleed":       # pump then chronic sell pressure
        for i in range(90):
            closes.append(step(0.004, 0.02))
        for i in range(275):
            closes.append(step(-0.004, 0.02))
            vols.append(1.4e6)
        return closes, vols
    # default: random walk
    for i in range(days):
        closes.append(step(0.0, 0.025))
        vols.append(1.0e6)
    return closes, vols


def build_demo_universe(pool_analyze=True):
    """Offline universe for demo/self-test (no network)."""
    demo_desc = {
        "healthy_dip": "BASEDIP is a fictional Base lending and yield-routing "
                       "protocol used to demonstrate a healthy, organic dip. "
                       "Users supply assets to shared liquidity pools and can "
                       "borrow against them across Base DeFi.",
        "freefall": "FREEFALL is a fictional Base derivatives venue used to "
                    "demonstrate a falling-knife chart. It offers perpetual "
                    "futures, but liquidity is thin and the token has been in "
                    "a sustained downtrend.",
        "grinder": "GRINDER is a fictional automated market maker used to "
                   "demonstrate a slow bleed. It provides concentrated "
                   "liquidity pools for Base tokens and routes swaps through "
                   "a permissionless pool network.",
        "flat": "USDFKE is a fictional stablecoin used to demonstrate a flat "
                "price series. It is designed to track one US dollar and is "
                "excluded from dip analysis.",
        "uptrend_no_dip": "MOONSHOT is a fictional Base infrastructure token "
                          "used to demonstrate a chart that never dipped. It "
                          "powers a decentralized compute marketplace.",
        "unlock_bleed": "UNLOCKER is a fictional Base gaming token used to "
                        "demonstrate unlock-driven selling. A large share of "
                        "supply is still vesting and unlocks on a schedule.",
        "range_top": "RANGETOP is a fictional Base NFT marketplace token "
                     "used to demonstrate a chart trading near its yearly "
                     "high. It settles marketplace fees in the token.",
        "random": "CHOPPY is a fictional Base social token used to "
                  "demonstrate a noisy, range-bound chart with no clear trend.",
    }
    specs = [
        ("healthy_dip", "BASEDIP", "Based Dip Protocol", 4.2e9, 9.5e8, 0.04, 0.95),
        ("freefall", "FREEFALL", "Falling Knife Corp", 3.1e9, 7.0e8, 0.05, 0.90),
        ("grinder", "GRINDER", "Slow Bleed Finance", 1.4e9, 3.2e8, 0.02, 0.97),
        ("flat", "USDFKE", "Fake Stable USD", 1.2e9, 2.9e8, 0.30, 1.00),
        ("uptrend_no_dip", "MOONSHOT", "Never Dipped Inc", 2.2e9, 5.1e8, 0.03, 0.92),
        ("unlock_bleed", "UNLOCKER", "Unlock Overhang Ltd", 1.8e9, 4.4e8, 0.035, 0.42),
        ("range_top", "RANGETOP", "Range Top Trader", 1.5e9, 3.4e8, 0.03, 0.93),
        ("random", "CHOPPY", "Choppy Markets", 1.1e9, 2.5e8, 0.025, 0.88),
    ]
    coins = []
    for i, (regime, sym, name, mcap, vol24, vmc_fake, circ_ratio) in enumerate(specs):
        closes, vols = _mk_series(regime, seed=42 + i)
        c = Coin()
        c.cg_id = "demo-" + sym.lower()
        c.symbol = sym
        c.name = name
        c.mcap = mcap
        c.vol24h = vol24
        c.rank = 20 + i * 10
        c.price = closes[-1]
        c.circ = mcap / closes[-1] * circ_ratio
        c.total = mcap / closes[-1]
        c.contract = "0x%040x" % (0xBA5E0000 + i)
        c.categories = []
        c.description = demo_desc.get(regime, "")
        c.fdv = c.total * closes[-1]
        c.n_platforms = 1
        c.closes = closes
        c.volumes = vols
        c.times = list(range(len(closes)))
        analyze_coin(c)
        coins.append(c)
    if pool_analyze:
        # second pass with pooled cross-sectional stats, like the live scan
        pool_stats = {}
        for c in coins:
            st, _ = _day_bucket_stats(c.closes, rsi_series(c.closes, 14))
            for b, (h, n_) in st.items():
                cell = pool_stats.setdefault(b, [0, 0])
                cell[0] += h
                cell[1] += n_
        for c in coins:
            analyze_coin(c, None, pool_stats)
    coins.sort(key=opportunity_score, reverse=True)
    LAST_SCAN_INFO.update({"pool": len(coins), "studied": len(coins),
                           "skipped": []})
    return coins


# --------------------------------------------------------------------------
# Self-test
# --------------------------------------------------------------------------

def selftest(verbose=True):
    """Offline verification of the analysis engine. Returns #failures."""
    fails = 0

    def check(name, cond, detail=""):
        nonlocal fails
        if cond:
            if verbose:
                print("  [OK]   %s" % name)
        else:
            fails += 1
            if verbose:
                print("  [FAIL] %s  %s" % (name, detail))

    if verbose:
        print("== indicator math ==")
    closes = [10, 10.5, 11, 10.8, 11.5, 12, 11.8, 12.5, 13, 12.7,
              13.2, 13.8, 14, 13.6, 14.2, 14.8]
    r = rsi_series(closes, 14)
    check("rsi in 0..100", r[-1] is not None and 0 <= r[-1] <= 100, str(r[-1]))
    up = [float(i) for i in range(1, 60)]
    ru = rsi_series(up, 14)
    check("rsi(all-up) = 100", ru[-1] == 100.0, str(ru[-1]))
    dn = [float(100 - i) for i in range(60)]
    rd = rsi_series(dn, 14)
    check("rsi(all-down) = 0", rd[-1] == 0.0, str(rd[-1]))
    s = sma_series([1.0] * 30, 20)
    check("sma flat = 1", s[-1] == 1.0, str(s[-1]))
    e = ema_series([float(i) for i in range(1, 100)], 10)
    check("ema lags price", e[-1] < 99 and e[-1] > 90, str(e[-1]))
    check("linreg slope up > 0", linreg_slope([1, 2, 3, 4, 5]) > 0)
    check("linreg slope down < 0", linreg_slope([5, 4, 3, 2, 1]) < 0)
    lm = local_minima([5, 4, 3, 4, 5, 4, 3, 4, 5], order=2)
    check("local minima found", lm == [2, 6], str(lm))

    if verbose:
        print("== exclusion knowledge ==")
    check("USDC excluded", is_stablecoin("USDC", "USD Coin"))
    check("USDT excluded", is_stablecoin("USDT", "Tether"))
    check("USDS excluded", is_stablecoin("USDS", "Stablecoin USD"))
    check("explicit stablecoin category excluded",
          is_stablecoin("XYZ", "Some Dollar", ("Stablecoins",)))
    check("LINK not stable from 'Stable Ecosystem' category",
          not is_stablecoin("LINK", "Chainlink", ("Stable Ecosystem",)))
    check("AAVE not stable from 'Stablecoin Issuer' category",
          not is_stablecoin("AAVE", "Aave", ("Stablecoin Issuer",)))
    check("BUIDL excluded (tokenized treasury)", is_rwa_or_gold("BUIDL",
          "BlackRock USD Institutional Digital Liquidity Fund"))
    check("USYC excluded (yield coin)", is_rwa_or_gold("USYC", "Circle USYC"))
    check("USTB excluded (T-bill ETF)", is_rwa_or_gold("USTB",
          "Invesco Short Term US Government Bond ETF Token"))
    check("OUSG excluded (treasuries)", is_rwa_or_gold("OUSG",
          "Ondo Short-Term US Government Treasuries"))
    check("JAAA excluded (CLO fund)", is_rwa_or_gold("JAAA",
          "Janus Henderson Anemoy AAA CLO Fund"))
    check("PAXG excluded (tokenized gold)", is_rwa_or_gold("PAXG", "PAX Gold"))
    check("XAUT excluded (tether gold)", is_rwa_or_gold("XAUT", "Tether Gold"))
    check("real token not RWA", not is_rwa_or_gold("AERO", "Aerodrome Finance"))
    check("AERO not mis-flagged RWA", not is_rwa_or_gold("AERO", "Aerodrome Finance"))
    check("wstETH excluded (LST)", is_lst("WSTETH", "Wrapped liquid staked Ether"))
    check("cbETH excluded (LST)", is_lst("CBETH", "Coinbase Wrapped Staked ETH"))
    check("cbBTC excluded (wrapped BTC)", is_wrapped_major("CBBTC", "Coinbase Wrapped BTC"))
    check("WETH excluded (wrapped ETH)", is_wrapped_major("WETH", "Wrapped Ether"))
    check("random token not stable", not is_stablecoin("BRETT", "Brett"))
    check("BRETT not LST", not is_lst("BRETT", "Brett"))
    check("BRETT not wrapped", not is_wrapped_major("BRETT", "Brett"))

    if verbose:
        print("== unlock schedule engine ==")
    t = datetime.date.today()
    blocked0 = assess_unlocks("t-locked", 0.50, 0.0)[0]
    check("50% locked -> overhang block", bool(blocked0), str(blocked0))
    check("95% circulating ok", not assess_unlocks("t-ok", 0.95, 0.0)[0])

    UNLOCK_SCHEDULES["t-cliff"] = ((t + datetime.timedelta(days=10)).isoformat(), 5.0, "test cliff", "t")
    UNLOCK_SCHEDULES["t-soon"] = ((t + datetime.timedelta(days=40)).isoformat(), 4.0, "soonish", "t")
    UNLOCK_SCHEDULES["t-far"] = ((t + datetime.timedelta(days=200)).isoformat(), 26.0, "far", "t")
    UNLOCK_SCHEDULES["t-lin"] = (None, 3.5, "linear", "t")
    UNLOCK_SCHEDULES["t-heavy"] = (None, 5.0, "heavy", "t")
    try:
        check("imminent cliff blocks",
              bool(assess_unlocks("t-cliff", 0.95, 0.0)[0]))
        b_soon, p_soon = assess_unlocks("t-soon", 0.95, 0.0)[:2]
        check("45d cliff penalized not blocked", not b_soon and p_soon >= 10)
        b_far, p_far = assess_unlocks("t-far", 0.95, 0.0)[:2]
        check("far cliff noted not blocked", not b_far)
        b_lin, p_lin = assess_unlocks("t-lin", 0.95, 0.0)[:2]
        check("linear vesting penalized not blocked", not b_lin and p_lin >= 10)
        check("heavy vesting blocks", bool(assess_unlocks("t-heavy", 0.95, 0.0)[0]))
        check("live supply jump blocks while locked supply remains",
              bool(assess_unlocks("t-jump", 0.50, 6.0)[0]))
        b_hc, p_hc, w_hc = assess_unlocks("t-jump-hc", 0.95, 6.0)[:3]
        check("high-circulating supply jump flagged, not hard-blocked",
              not b_hc and p_hc >= 8 and any("supply-data" in w for w in w_hc),
              "%s %s %s" % (b_hc, p_hc, w_hc))
        b_j2, p_j2 = assess_unlocks("t-jump2", 0.95, 2.0)[:2]
        check("small supply jump penalized", not b_j2 and p_j2 >= 12)
    finally:
        for k in ("t-cliff", "t-soon", "t-far", "t-lin", "t-heavy"):
            UNLOCK_SCHEDULES.pop(k, None)

    if verbose:
        print("== regime classification (synthetic charts) ==")
    demo = build_demo_universe()
    by = {c.symbol: c for c in demo}

    hd = by["BASEDIP"]
    check("healthy dip: high dip score", hd.dip_score >= 50,
          "dip=%.1f" % hd.dip_score)
    check("healthy dip: decent rebound prob", hd.rebound_prob >= 45,
          "reb=%.1f" % hd.rebound_prob)
    check("healthy dip: not excluded", hd.verdict != "EXCLUDED", hd.verdict)
    check("healthy dip: risk moderate", hd.risk <= 65, "risk=%.1f" % hd.risk)
    check("healthy dip: usable buy score on first pass", hd.buy_score >= 40,
          "buy=%.1f" % hd.buy_score)

    ff = by["FREEFALL"]
    check("freefall: high risk", ff.risk >= 55, "risk=%.1f" % ff.risk)
    check("freefall: buy score capped below watchlist", ff.buy_score <= 52,
          "buy=%.1f risk=%.1f" % (ff.buy_score, ff.risk))
    check("freefall risk clearly above healthy dip",
          ff.risk > hd.risk + 15, "freefall=%.1f healthy=%.1f"
          % (ff.risk, hd.risk))
    check("freefall: not STRONG BUY", ff.verdict != "STRONG DIP BUY", ff.verdict)

    gr = by["GRINDER"]
    check("grinder: low rebound or high risk",
          gr.rebound_prob < 55 or gr.risk >= 55,
          "reb=%.1f risk=%.1f" % (gr.rebound_prob, gr.risk))
    check("grinder: not STRONG BUY", gr.verdict != "STRONG DIP BUY", gr.verdict)

    st = by["USDFKE"]
    check("stable excluded", st.verdict == "EXCLUDED", st.verdict)

    ms = by["MOONSHOT"]
    check("no-dip uptrend: low dip score", ms.dip_score < 50,
          "dip=%.1f" % ms.dip_score)
    check("no-dip uptrend: not STRONG BUY", ms.verdict != "STRONG DIP BUY",
          ms.verdict)

    rt = by.get("RANGETOP")
    if rt:
        check("near-yearly-ATH dip: not STRONG", rt.verdict != "STRONG DIP BUY",
              "%s dd_all=%.2f" % (rt.verdict, rt.metrics.get("dd_all", 0)))
        check("near-yearly-ATH dip: not WATCHLIST", rt.verdict != "WATCHLIST",
              rt.verdict)
        check("near-yearly-ATH: gate explains itself",
              any("yearly" in n for n in rt.metrics.get("near_miss", [])),
              str(rt.metrics.get("near_miss")))

    ul = by["UNLOCKER"]
    check("unlock bleed excluded/blocked", ul.risk >= 99 or ul.verdict == "EXCLUDED",
          "risk=%.1f verdict=%s" % (ul.risk, ul.verdict))

    ch = by["CHOPPY"]
    check("choppy gets scored", 0 <= ch.dip_score <= 100)
    check("rebound prob in range", 0 <= ch.rebound_prob <= 100)

    if verbose:
        print("== further-dip valuation ==")
    f_hd = further_dip_forecast(hd.closes, hd.risk)
    f_ff = further_dip_forecast(ff.closes, ff.risk)
    check("dip odds in range",
          0 <= f_hd["deep"] <= f_hd["any"] <= 100, str(f_hd))
    check("freefall has more deep-dip odds than healthy dip",
          f_ff["deep"] > f_hd["deep"], "%s vs %s" % (f_ff, f_hd))
    check("forecast uses the requested horizon", f_hd["horizon"] == 14)
    check("forecast reports sample count", f_hd["samples"] >= 0)
    check("risk score stays 0..100", 0 <= hd.risk <= 100 and 0 <= ff.risk <= 100)

    if verbose:
        print("== pipeline ordering ==")
    check("terminal rank formula",
          abs(opportunity_score(hd) - hd.buy_score) < 1e-9)
    check("falling knife is capped",
          ff.buy_score <= 52 or ff.risk < 55,
          "risk %.0f buy %.0f" % (ff.risk, ff.buy_score))
    order = [c.symbol for c in demo]
    ranked_order = [c.symbol for c in sorted(
        demo, key=opportunity_score, reverse=True)]
    check("demo is sorted by risk-guarded buy rank",
          order == ranked_order, "%s vs %s" % (order, ranked_order))

    if verbose:
        print()
        if fails == 0:
            print("SELFTEST PASSED — all checks OK.")
        else:
            print("SELFTEST FAILED — %d check(s) failed." % fails)
    return fails


def _print_cache_stats(verify=False):
    st = cache_stats()
    if not st["exists"]:
        print("No database yet at %s" % st["db"])
        print("Run a scan (python3 basedtrader.py) and it will be created.")
        return True
    print("Database: %s" % st["db"])
    print("  size: %s   payload entries: %d   total reads: %d   payload: %s"
          % (_fmt_bytes(st["size"]), st["entries"], st["reads"],
             _fmt_bytes(st["bytes"])))
    daily = _daily_stats()
    health = db_health()
    print("  integrity: %s   history: %d coin(s), %d day(s)"
          % (health["integrity"], daily["coins"], daily["days"]))
    if daily["first_day"] is not None:
        print("  history coverage: %s -> %s"
              % (_iso_day(daily["first_day"]), _iso_day(daily["last_day"])))
    desc_line = "  descriptions: %d coin(s)" % st["descriptions"]
    if st["desc_updated"]:
        desc_line += "   newest content update: %s" % time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(st["desc_updated"]))
    print(desc_line)
    print("  token logos: %d cached file(s), %d metadata row(s)"
          % (st.get("logos", 0), st.get("icons", 0)))
    if _db_state.get("warning"):
        print("  note: %s" % _db_state["warning"])
    if health["bad"]:
        print("  damaged history series: %s" % ", ".join(health["bad"]))
    elif verify and daily["coins"]:
        print("  all stored history series verified OK")
    if st["kinds"]:
        print("  %-18s %8s %8s %10s  %s" % ("kind", "entries", "reads",
                                            "stored", "newest"))
        for k in st["kinds"]:
            print("  %-18s %8d %8d %10s  %s"
                  % (k["kind"], k["entries"], k["reads"],
                     _fmt_bytes(k["bytes"]),
                     time.strftime("%Y-%m-%d %H:%M",
                                   time.localtime(k["newest"]))))
    else:
        print("  (no payload entries yet)")
    return (health["integrity"] == "ok" and not health["bad"])


def _fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f GB" % n


if __name__ == "__main__":
    if "--cache-stats" in sys.argv[1:]:
        ok = _print_cache_stats()
        sys.exit(0 if ok else 1)
    if "--verify" in sys.argv[1:]:
        ok = _print_cache_stats(verify=True)
        sys.exit(0 if ok else 1)
    sys.exit(0 if selftest() == 0 else 1)
