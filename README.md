# BASED TRADER ! by Chris T.

~~~text
 ____    _    ____  _____ ____    _____ ____      _    ____  _____ ____
| __ )  / \  / ___|| ____|  _ \  |_   _|  _ \    / \  |  _ \| ____|  _ \
|  _ \ / _ \ \___ \|  _| | | | |   | | | |_) |  / _ \ | | | |  _| | |_) |
| |_) / ___ \ ___) | |___| |_| |   | | |  _ <  / ___ \| |_| | |___|  _ <
|____/_/   \_\____/|_____|____/    |_| |_| \_\/_/   \_\____/|_____|_| \_\

                    !   by   Chris   T.
~~~

A Base-chain dip detector with two front ends: a fast terminal cockpit and a
Qt 6 desktop app. Both study the full daily chart history of qualifying Base
tokens and rank the ones with the best odds of a **+20% rebound within ~30
days**, while penalising knife-catches and unlock overhang.

The terminal app is Python 3 standard library only. The desktop app needs
PyQt6 / Qt 6; see DEPENDENCIES.md for Debian, Devuan, Fedora, openSUSE and
RHEL package lists.

## Run it

~~~bash
cd "/home/chris/Apps/Based Trader"

./run_gui.sh                       # desktop app (PyQt6)
./install_desktop.sh               # optional menu entry
python3 basedtrader_gui.py --demo  # offline desktop demo
python3 basedtrader.py             # live terminal scan
python3 basedtrader.py --demo      # offline terminal demo
python3 basedtrader.py --selftest  # offline engine checks
~~~

The terminal and desktop apps share data/basedtrader.db. That database is
already populated with real Base history in this delivery, so the next scan
can use the cache; delete it only if you intentionally want a clean rebuild.
Both apps write only inside this application folder.

## Desktop GUI

The desktop app is designed for a wide screen and for one-hand scanning:

- **Double-click a token row** to open that token in CoW Swap on Base.
  **Enter** opens the selected row as well.
- **Middle-click a token row** (or middle-click the chart) to copy its Base
  contract to the clipboard. Ctrl+C does the same on the selected row.
- The token table uses larger rows and cached logos, with price, market cap,
  risk-guarded **BUY** score, historical **+20% chance**, dip quality,
  further-dip risk, quality and verdict. The default order is **Best buy**,
  which cannot promote a falling knife just because it has fallen the most:
  high further-dip risk is subtracted twice and hard-caps the score. The sort
  menu also exposes best dip, rebound, low risk, quality, social sentiment,
  market cap and 24h move.
- Every selected token gets a **SOCIAL SENTIMENT** line from LunarCrush's
  public Base topics. Only platforms that actually reported posts are
  counted; tiny samples are pulled toward neutral and missing chatter is
  labelled as such. Sentiment is a small confidence-weighted input to BUY,
  never a substitute for price structure. Override the public key with
  LUNARCRUSH_API_KEY; set BASEDTRADER_SENTIMENT=0 to skip the optional
  social pass entirely.
- The scan studies up to 60 candidates, drawn in thirds from large, mid and
  small Base caps so the queue is not all blue chips. Everything beyond the
  budget is listed in data/last_scan.json with the reason; use
  --max-candidates on the terminal to raise or lower it.
- Every selected token gets a further-dip valuation: a 0-100 risk score
  (LOW / MODERATE / HIGH / EXTREME) plus empirical odds of a lower low and of
  a >5% deeper dip over the next 14 sessions. Trend, panic and basing evidence
  are combined in capped groups instead of a raw sum, so a market-wide selloff
  no longer pins almost every token at 97. Scores still resolve inside the
  danger band: at 75+ the BUY score is capped and graded downward, and at 80+
  (EXTREME) it is forced to zero. These are historical, drawdown/RSI-conditioned
  estimates, not guarantees; the detail card also shows the same odds as
  labelled metrics.
- The custom QPainter chart has 7D / 1M / 3M / 1Y ranges, labelled **HIGH**
  and **LOW** levels, the absolute and percent **RANGE** between them, a NOW
  line and the recommended buy-limit line.
- The **LIMIT BUY LADDER** is a risk-aware algorithm, not a fixed percentage:
  it combines the nearest support shelf (swing lows, SMA20/50/100, Bollinger
  lower band, Fibonacci retracements), a close-to-close ATR proxy, RSI, trend
  slope, fall risk, quality and unlock flags. The fast tranche uses the
  reference terminal's risk-based 2.5-10.5% buffer. The card shows fast,
  balanced and patient entries, invalidation stop, tactical target, the
  separate +20% target, R:R, expected fill and confidence.
- Token artwork is downloaded in the background and cached twice: PNG files
  in data/logos/ and metadata in the SQLite icons table. Missing artwork gets
  a deterministic colour placeholder.
- The Base mark in the header is drawn with QPainter (blue tile + base
  wordmark); no external image is required.

The GUI starts a live scan automatically and uses the same engine as the
terminal: CoinGecko universe and details plus incremental daily candles. Every
successful payload and every new daily candle is committed to
data/basedtrader.db, so later scans reuse the cache and only ask for missing
days. If CoinGecko responds with HTTP 429, an amber banner above the status
bar shows the rate-limit message and a live "waiting Ns" countdown while the
scan retries automatically. A single rate-limit wait is capped at 10 seconds. Use REFRESH to rescan; search and sort are local
and instant.

## What it scans

- **Base only** - CoinGecko platform key base; CoinPaprika tag
  base-token is the automatic fallback when CoinGecko is unavailable.
- Market cap **>= $2M**, at least 60 days of history and real liquidity.
- The universe comes from CoinGecko's **Base ecosystem category** (up to
  1,000 Base tokens), not just the global top-1,000. That is the same broad
  taxonomy the reference terminal uses, and it is what surfaces small Base
  memecoins while preserving the quality gates.
- **Excluded:** stablecoins and pegged cash, liquid-staking / restaking
  receipts (wstETH, cbETH, rETH, weETH, ...), wrapped BTC/ETH (cbBTC, wBTC,
  tBTC, WETH), tokenized treasuries/gold and other RWA, plus tokens with a
  dangerous locked-supply overhang.
- **Unlock watch:** circulating/total below 55% blocks a token; 55-80% is
  flagged. A live supply jump hard-blocks only while less than 90% is
  circulating; above that it stays visible with a `!+x%SUP` badge and a risk
  penalty, because a provider revision or emissions change should not hide a
  liquid token. There is no stale hard-coded unlock calendar for Base - the U
  key opens DefiLlama for the token's current schedule.
- **Why was it skipped?** `data/last_scan.json` now records every universe
  token with a specific filter reason, including coins dropped before the deep
  study queue. Nothing disappears silently.

## Terminal keys

| Key | Action |
| --- | --- |
| Up / Down / j / k | move selection |
| **Enter** | **open the selected Base token on CoW Swap** |
| d | deep report - description first, then metrics and evidence |
| c | terminal chart (7D / 1M / 3M / 1Y) |
| u | open the token's unlock page on DefiLlama |
| s | cycle sort: buy score / dip / +20% chance / low-risk / social |
| r | rescan |
| h | help |
| q | quit / back |

Enter opens:

~~~text
https://swap.cow.fi/#/8453/swap/0x4200000000000000000000000000000000000006/<contract>
~~~

That is CoW Swap on Base (chain id 8453), selling WETH for the selected
token. The contract is resolved from CoinGecko and stored in the database.

## How the score works

Daily candles feed RSI(14), Bollinger z-score, SMA20/50/100/200, trend
slope, ATR-style volatility, drawdown depth, volume capitulation/dry-up,
swing-low structure and support clustering. The rebound probability is the
empirical rate at which the same token (blended with a peer pool) rebounded
>= +20% within 30 days from a similar drawdown/RSI regime. The final verdict
combines dip quality, rebound odds, further-dip risk and an anti-shitcoin
quality score.

The GUI buy ladder is deliberately separate from the verdict. It builds a
limit below spot from the support shelf and volatility, then places the stop
under the patient tranche and targets three ATRs above the limit (capped by
the token's own recovery target). That keeps reward/risk in a useful range
instead of turning a distant all-time-high into a fantasy 20R trade.

## Files

- basedtrader.py - curses TUI, charts, CoW Swap launcher.
- basedtrader_gui.py - PyQt6 desktop cockpit.
- basecore.py - Base universe, SQLite cache, analysis engine, buy planner.
- data/basedtrader.db - shared history/icon metadata database (WAL mode).
- data/logos/ - cached token artwork.
- data/icon.png - desktop application icon.
- run_gui.sh, basedtrader.desktop - desktop launchers.
- install_desktop.sh - installs the menu entry for the current user.
- DEPENDENCIES.md - Linux package instructions.
- requirements-gui.txt - pip requirement (PyQt6) for the desktop app.
- test_verify.py, test_sources.py, test_resilience.py,
  test_wait_ui.py, test_gui.py, tui_smoke.py - offline test suite.
- README.md, GUIDE.txt - this guide.

## Verify

~~~bash
python3 basecore.py --selftest
python3 basecore.py --cache-stats
python3 test_verify.py
python3 test_sources.py
python3 test_resilience.py
python3 test_wait_ui.py
QT_QPA_PLATFORM=offscreen python3 test_gui.py
LC_ALL=C.UTF-8 python3 tui_smoke.py
~~~

## Notes

- Data: CoinGecko primary, CoinPaprika fallback, optional Coinranking
  cross-check with COINRANKING_API_KEY.
- Environment knobs: BASEDTRADER_DATA_DIR, BASEDTRADER_RETRIES,
  BASEDTRADER_RATE_LIMIT_RETRIES, BASEDTRADER_SCAN_PASSES.
- The limit ladder is a planning aid: support can break, and a low limit is
  not a guarantee of a fill or a rebound.
- Not financial advice. The study is statistical, not clairvoyant.
