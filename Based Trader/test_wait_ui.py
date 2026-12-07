import json
import os, shutil, sys, tempfile
import urllib.error
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import basecore

basecore.CACHE_DIR = tempfile.mkdtemp(prefix="basedtrader-test-")
basecore._throttle_state["interval"] = 0.01

class FakeResp:
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return json.dumps({"ok": True}).encode()

calls = {"n": 0}
def fake_urlopen(req, timeout=None):
    calls["n"] += 1
    if calls["n"] == 1:
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", None, None)
    return FakeResp()

real_urlopen = basecore.urllib.request.urlopen
basecore.urllib.request.urlopen = fake_urlopen
waits = []
basecore.WAIT_CALLBACK = lambda msg, secs: waits.append((msg, secs))
try:
    data, stale = basecore.http_get_json("http://example.invalid/x", use_cache=False)
finally:
    basecore.urllib.request.urlopen = real_urlopen
    basecore.WAIT_CALLBACK = None

assert calls["n"] == 2, calls
assert data == {"ok": True} and stale is False
assert waits, "WAIT_CALLBACK never invoked"
first = waits[0][0]
assert "429" in first and "waiting" in first and "attempt 1/" in first, first
assert waits[-1][1] <= waits[0][1], "countdown must decrease"
print("wait messages:", waits[0][0], "... final:", waits[-1][0])
print("WAIT-COUNTDOWN TEST PASSED (%d callback draws)" % len(waits))

# Retry-After (seconds form) must override the exponential schedule
class _Err:
    headers = {"Retry-After": "2"}
assert basecore._retry_after(_Err()) == 2

# --- scenario 2: a sustained 429 burst longer than the old 5-attempt budget.
# Default is unlimited 429 retries, so this must succeed on the 8th attempt.
basecore._throttle_state["interval"] = 0.01
real_on_rate_limited = basecore._on_rate_limited
basecore._on_rate_limited = lambda: None      # keep the adaptive test fast
burst = {"n": 0}
def burst_urlopen(req, timeout=None):
    burst["n"] += 1
    if burst["n"] <= 7:
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests",
                                     {"Retry-After": "0.01"}, None)
    return FakeResp()

waits2 = []
basecore.WAIT_CALLBACK = lambda msg, secs: waits2.append((msg, secs))
basecore.urllib.request.urlopen = burst_urlopen
try:
    data, stale = basecore.http_get_json("http://example.invalid/y", use_cache=False)
finally:
    basecore.urllib.request.urlopen = real_urlopen
    basecore.WAIT_CALLBACK = None
    basecore._on_rate_limited = real_on_rate_limited

assert burst["n"] == 8, burst
assert data == {"ok": True} and stale is False
assert any("attempt 7/" in m for m, _ in waits2), waits2[-1]
print("persistent retry: succeeded on attempt", burst["n"], "after 7 rate limits")
print("PERSISTENT-429 TEST PASSED")
shutil.rmtree(basecore.CACHE_DIR, ignore_errors=True)
