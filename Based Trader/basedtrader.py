#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BASED TRADER ! by Chris T. — Base-chain dip detector for the terminal.

Scans Base tokens (>= $100M market cap, no stablecoins, no liquid-staking
tokens, no wrapped majors, no token-unlock overhang), deep-studies each
token's full chart history and surfaces the ones with the highest probability
of a >= +20% rebound within ~30 days and the lowest risk of a further dip.

Keys (main screen):
  ↑/↓ or j/k   move             d  deep detail report
  Enter        open on CoW Swap  c  terminal chart (multi timeframe)
  r            rescan            s  cycle sort order
  h            help              q  quit

Requirements: python3 (stdlib only).  dnf install -y python3
"""
from __future__ import annotations

import curses
import json
import locale
import os
import struct
import subprocess
import sys
import textwrap
import time

import basecore

locale.setlocale(locale.LC_ALL, "")

APP_NAME = "BASED TRADER ! by Chris T."
APP_VER = "1.0"

# ---------------------------------------------------------------- unicode --
def _u(s):
    """Unicode fallback for dumb terminals."""
    try:
        "╔╚╠".encode(sys.stdout.encoding or "utf-8")
        return s
    except Exception:
        table = {"╔": "+", "╗": "+", "╚": "+", "╝": "+", "═": "-", "║": "|",
                 "╣": "+", "╠": "+", "╦": "+", "╩": "+", "█": "#", "░": ".",
                 "▒": "+", "▓": "#", "►": ">", "◄": "<", "▲": "^", "▼": "v",
                 "·": ".", "•": "*", "↑": "^", "↓": "v"}
        return "".join(table.get(ch, ch) for ch in s)


BANNER = [
    r" ____    _    ____  _____ ____    _____ ____      _    ____  _____ ____  ",
    r"| __ )  / \  / ___|| ____|  _ \  |_   _|  _ \    / \  |  _ \| ____|  _ \ ",
    r"|  _ \ / _ \ \___ \|  _| | | | |   | | | |_) |  / _ \ | | | |  _| | |_) |",
    r"| |_) / ___ \ ___) | |___| |_| |   | | |  _ <  / ___ \| |_| | |___|  _ < ",
    r"|____/_/   \_\____/|_____|____/    |_| |_| \_\/_/   \_\____/|_____|_| \_ ",
    "",
    "                    !   by   Chris   T.",
]

TIMEFRAMES = [("7D", 7), ("1M", 30), ("3M", 90), ("1Y", 365)]


# ------------------------------------------------------------------ colors --
class C:
    """Color pair ids."""
    MONO = 0
    GREEN = 1
    RED = 2
    YELLOW = 3
    CYAN = 4
    MAGENTA = 5
    HEADER = 6        # white on blue
    SELECT = 7        # black on yellow
    FRAME = 8         # cyan frame
    DIM = 9
    TITLE = 10


def init_colors():
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(C.GREEN, curses.COLOR_GREEN, -1)
    curses.init_pair(C.RED, curses.COLOR_RED, -1)
    curses.init_pair(C.YELLOW, curses.COLOR_YELLOW, -1)
    curses.init_pair(C.CYAN, curses.COLOR_CYAN, -1)
    curses.init_pair(C.MAGENTA, curses.COLOR_MAGENTA, -1)
    curses.init_pair(C.HEADER, curses.COLOR_WHITE, curses.COLOR_BLUE)
    curses.init_pair(C.SELECT, curses.COLOR_BLACK, curses.COLOR_YELLOW)
    curses.init_pair(C.FRAME, curses.COLOR_CYAN, -1)
    curses.init_pair(C.DIM, curses.COLOR_WHITE, -1)     # dim-ish via A_DIM
    curses.init_pair(C.TITLE, curses.COLOR_YELLOW, -1)


def verdict_color(verdict):
    return {"STRONG DIP BUY": C.GREEN, "WATCHLIST": C.CYAN,
            "SPECULATIVE": C.YELLOW, "PASS": C.DIM,
            "FALLING KNIFE": C.RED, "EXCLUDED": C.RED}.get(
        verdict, C.MONO)


def fmt_money(x):
    if x is None or x == 0:
        return "-"
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(x) >= div:
            return "%.2f%s" % (x / div, suf)
    return "%.2f" % x


def fmt_price(p):
    if p is None or p == 0:
        return "-"
    if p >= 1000: return "%10.2f" % p
    if p >= 1:    return "%10.4f" % p
    if p >= 0.01: return "%10.5f" % p
    return "%10.8f" % p


def pct_color(v, good_up=True):
    if v is None:
        return C.DIM
    if good_up:
        return C.GREEN if v >= 0 else C.RED
    return C.RED if v >= 0 else C.GREEN


# ------------------------------------------------------------------ charts --
# Braille dot patterns: bit for each of 2x4 pixels in a cell.
_BRAILLE_BASE = 0x2800
_DOT = [[0x01, 0x08],
        [0x02, 0x10],
        [0x04, 0x20],
        [0x40, 0x80]]


def braille_canvas(w_cells, h_cells):
    return [[0x2800] * w_cells for _ in range(h_cells)]


def _set_dot(canvas, x, y):
    h = len(canvas)
    w = len(canvas[0])
    if 0 <= x < w * 2 and 0 <= y < h * 4:
        canvas[y // 4][x // 2] |= _BRAILLE_BASE | _DOT[y % 4][x % 2]


def draw_line(canvas, pts):
    """pts: list of (x, y) pixel coords; connect with bresenham."""
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx + dy
        while True:
            _set_dot(canvas, x0, y0)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy


def render_series(canvas, series, overlay=None):
    """Render series (and optional overlay) onto a braille canvas."""
    h = len(canvas)
    w = len(canvas[0])
    px_w, px_h = w * 2, h * 4
    n = len(series)
    if n < 2 or px_w < 4:
        return
    lo = min(min(series), min(overlay) if overlay else series[0])
    hi = max(max(series), max(overlay) if overlay else series[0])
    if overlay:
        lo = min(lo, min(overlay))
        hi = max(hi, max(overlay))
    if hi <= lo:
        hi = lo + 1e-12

    def to_px(vals):
        pts = []
        for i, v in enumerate(vals):
            x = int(i * (px_w - 1) / max(1, len(vals) - 1))
            y = int((1.0 - (v - lo) / (hi - lo)) * (px_h - 1))
            pts.append((x, y))
        return pts

    if overlay:
        draw_line(canvas, to_px(overlay))
    draw_line(canvas, to_px(series))


def ascii_bar(value, width, lo=0.0, hi=100.0, fill="█", empty="░"):
    v = max(lo, min(hi, value))
    filled = int(round((v - lo) / (hi - lo) * width))
    return fill * filled + empty * (width - filled)


# ------------------------------------------------------------------- TUI ----
class App:
    def __init__(self, stdscr, demo=False, include_excluded=False):
        self.stdscr = stdscr
        self.demo = demo
        self.include_excluded = include_excluded
        self.coins = []
        self.sel = 0
        self.top = 0
        self.sort_mode = 0
        self.sort_names = ["BUY SCORE", "DIP SCORE", "20% CHANCE",
                           "LOW RISK", "SOCIAL"]
        self.status = ""
        self.scanning = False
        self.scan_msg = ""
        self.spin = 0
        self.offline_note = demo

    def _wait_draw(self, message, seconds_left):
        """Data-layer wait hook: show the countdown on the loading screen."""
        self.scan_msg = message
        self.draw_loading()

    # ---------------- scanning ----------------
    def _progress(self, msg):
        self.scan_msg = msg
        try:
            self.draw_loading()
        except Exception:
            pass

    def rescan(self):
        self.scanning = True
        try:
            if self.demo:
                self.scan_msg = "offline demo universe — simulating deep study…"
                self.draw_loading()
                time.sleep(0.4)
                self.coins = basecore.build_demo_universe()
            else:
                self.coins = basecore.run_scan(self._progress,
                                              include_excluded=self.include_excluded)
            info = basecore.LAST_SCAN_INFO
            sk = info.get("skipped") or []
            stl = info.get("stale") or []
            msg = "studied %d/%d (verified fresh: %d)" % (
                info.get("studied", len(self.coins)),
                info.get("pool", len(self.coins)),
                info.get("verified", len(self.coins)))
            if stl:
                msg += " │ stale-cache data: " + ", ".join(stl[:3]) + (", …" if len(stl) > 3 else "")
            if sk:
                msg += (" │ skipped: "
                        + ", ".join("%s (%s)" % (s, r) for s, r in sk[:4])
                        + (", …" if len(sk) > 4 else "")
                        + " — press r to retry")
            self.status = msg + " — %s" % time.strftime("%H:%M:%S")
            self.status += " │ " + str(play_alert_sound())
        except Exception as e:      # noqa: BLE001
            self.status = "SCAN ERROR: %s" % e
        finally:
            self.scanning = False
        self.sort()
        self.sel = 0
        self.top = 0

    def sort(self):
        keyf = {
            0: basecore.opportunity_score,
            1: lambda c: c.dip_score,
            2: lambda c: c.rebound_prob,
            3: lambda c: -c.risk,
            4: lambda c: float((c.sentiment or {}).get("score") or 50),
        }[self.sort_mode]
        self.coins.sort(key=keyf, reverse=True)

    # ---------------- drawing helpers ----------------
    def safe_addstr(self, y, x, text, attr=0):
        """addstr that never overflows the screen edge."""
        s = self.stdscr
        try:
            H, W = s.getmaxyx()
        except Exception:
            return
        if y < 0 or y >= H or x < 0:
            return
        text = text[: max(0, W - 1 - x)]
        if not text:
            return
        try:
            s.addstr(y, x, text, attr)
        except curses.error:
            pass

    def frame(self, y0, x0, y1, x1, title=None, color=C.FRAME):
        s = self.stdscr
        s.attron(curses.color_pair(color))
        try:
            s.hline(y0, x0, curses.ACS_HLINE, x1 - x0)
            s.hline(y1, x0, curses.ACS_HLINE, x1 - x0)
            s.vline(y0, x0, curses.ACS_VLINE, y1 - y0)
            s.vline(y0, x1, curses.ACS_VLINE, y1 - y0)
            for (yy, xx, ch_) in ((y0, x0, curses.ACS_ULCORNER),
                                  (y0, x1, curses.ACS_URCORNER),
                                  (y1, x0, curses.ACS_LLCORNER),
                                  (y1, x1, curses.ACS_LRCORNER)):
                try:
                    s.addch(yy, xx, ch_)
                except curses.error:
                    pass
            if title:
                t = " %s " % _u(title)
                tx = max(x0 + 2, x0 + (x1 - x0 - len(t)) // 2)
                s.attron(curses.color_pair(C.TITLE) | curses.A_BOLD)
                s.addstr(y0, tx, t[: max(1, x1 - x0 - 4)])
                s.attroff(curses.color_pair(C.TITLE) | curses.A_BOLD)
        finally:
            s.attroff(curses.color_pair(color))

    def draw_loading(self):
        s = self.stdscr
        s.erase()
        H, W = s.getmaxyx()
        self.frame(2, 2, min(H - 3, 20), W - 3, "SCANNING THE BASE CHARTS")
        self.spin = (self.spin + 1) % 4
        spin = "░▒▓█"[self.spin] if self.spin < 4 else "█"
        banner_w = max(len(line) for line in BANNER)
        banner_x = max(2, (W - banner_w) // 2)
        for i, line in enumerate(BANNER):
            if 3 + i < H:
                self.safe_addstr(3 + i, banner_x, _u(line),
                                 curses.color_pair(C.GREEN) | curses.A_BOLD)
        msg = self.scan_msg or "working…"
        s.addstr(min(H - 5, 17), 5, "%s %s" % (spin, msg[: W - 14]),
                 curses.color_pair(C.YELLOW) | curses.A_BOLD)
        s.addstr(min(H - 4, 18), 5, "deep-studying full chart history — please hold",
                 curses.color_pair(C.DIM) | curses.A_DIM)
        s.refresh()

    # ---------------- main screen ----------------
    COLS_SPEC = [
        ("SYMBOL", 9), ("NAME", 14), ("PRICE", 10), ("MCAP", 7),
        ("30D%", 7), ("BUY", 5), ("20%", 5), ("DIP", 5),
        ("RISK", 5), ("SOCIAL", 6), ("VERDICT", 14),
    ]

    def draw_main(self):
        s = self.stdscr
        s.erase()
        H, W = s.getmaxyx()
        # banner strip
        s.attron(curses.color_pair(C.HEADER) | curses.A_BOLD)
        title = " %s v%s — deep chart study of Base tokens " % (APP_NAME, APP_VER)
        s.addstr(0, 0, title.center(W)[: W - 1])
        s.attroff(curses.color_pair(C.HEADER) | curses.A_BOLD)
        if self.offline_note:
            self.safe_addstr(1, 2, _u("OFFLINE DEMO DATA — run without --demo for live scan"),
                             curses.color_pair(C.MAGENTA))
        if self.status:
            self.safe_addstr(1, min(max(24, W - len(self.status) - 3), W - 12),
                             self.status[: W - 30],
                             curses.color_pair(C.DIM) | curses.A_DIM)

        # table
        widths = [w for _, w in self.COLS_SPEC]
        total = sum(widths) + len(widths)
        x0 = 1
        hdr_y = 3
        s.attron(curses.color_pair(C.HEADER) | curses.A_BOLD)
        cx = x0
        for (name, w) in self.COLS_SPEC:
            self.safe_addstr(hdr_y, cx, name.ljust(w)[:w],
                             curses.color_pair(C.HEADER) | curses.A_BOLD)
            cx += w + 1
        s.attroff(curses.color_pair(C.HEADER) | curses.A_BOLD)

        rows = H - hdr_y - 3
        if self.sel < self.top:
            self.top = self.sel
        if self.sel >= self.top + rows:
            self.top = self.sel - rows + 1
        for r, c in enumerate(self.coins[self.top: self.top + rows]):
            y = hdr_y + 1 + r
            i = self.top + r
            selected = (i == self.sel)
            if selected:
                s.attron(curses.color_pair(C.SELECT) | curses.A_BOLD)
            m = c.metrics
            ret7 = c.metrics.get("ret7")
            ret30 = c.metrics.get("ret30")
            sent = (c.sentiment or {}).get("label") or "NO DATA"
            sent = {"NO CHATTER": "NONE", "NEUTRAL": "NEUT"}.get(sent, sent)
            vals = [
                (c.symbol[:9], C.MAGENTA if getattr(c, "unlock_badge", "OK") != "OK"
                 else (C.YELLOW if not selected else 0)),
                ((c.name or "")[:14], C.DIM),
                (fmt_price(c.price).strip()[:10], C.MONO),
                (fmt_money(c.mcap)[:7], C.MONO),
                ("%+6.1f%%" % (ret30 * 100) if ret30 is not None else "     -", 0),
                ("%5.1f" % c.buy_score, C.GREEN if c.buy_score >= 65 else
                 C.YELLOW if c.buy_score >= 45 else C.RED),
                ("%5.1f" % c.rebound_prob, C.GREEN if c.rebound_prob >= 55 else C.MONO),
                ("%5.1f" % c.dip_score, C.GREEN if c.dip_score >= 55 else C.MONO),
                ("%5.1f" % c.risk, C.RED if c.risk >= 60 else C.YELLOW if c.risk >= 40 else C.GREEN),
                (sent[:6], C.GREEN if sent == "BULLISH" else
                 C.RED if sent == "BEARISH" else C.DIM),
                (c.verdict[:14], verdict_color(c.verdict)),
            ]
            cx = x0
            for idx, (txt, col) in enumerate(vals):
                attr = (curses.color_pair(C.SELECT) | curses.A_BOLD if selected
                        else curses.color_pair(col) if col else curses.A_NORMAL)
                self.safe_addstr(y, cx, txt.ljust(widths[idx])[:widths[idx]], attr)
                cx += widths[idx] + 1
            if selected:
                s.attroff(curses.color_pair(C.SELECT) | curses.A_BOLD)

        # footer
        fy = H - 1
        foot = (_u(" ↑↓ move │ ⏎ COWSWAP │ [d]etail │ [c]hart │ [u]nlocks │ ")
                + "[r]escan │ [s]ort:%s │ [h]elp │ [q]uit " % self.sort_names[self.sort_mode])
        self.safe_addstr(fy, 0, foot.ljust(W)[: W - 1],
                         curses.color_pair(C.HEADER) | curses.A_BOLD)
        s.refresh()

    # ---------------- detail screen ----------------
    def coin_report_lines(self, c):
        m = c.metrics
        L = []
        add = L.append
        add(("TITLE", "%s  (%s)   —  %s" % (c.name, c.symbol, c.verdict)))
        try:
            W = self.stdscr.getmaxyx()[1]
        except Exception:      # noqa: BLE001 — --test uses a text-only app
            W = 100
        wrap_w = max(28, W - 12)
        desc = getattr(c, "description", "")
        if not desc:
            info = basecore.description_get(getattr(c, "cg_id", ""))
            if info:
                desc = info["text"]
                try:
                    c.description = desc
                except Exception:   # noqa: BLE001
                    pass
        add(("SEP", ""))
        add(("HDR", "ABOUT — WHAT IT IS / WHAT IT DOES"))
        if desc:
            started = False
            for raw in desc.split("\n"):
                raw = " ".join(raw.split())
                if not raw:
                    if started and L[-1] != ("DESC", ""):
                        add(("DESC", ""))
                    continue
                started = True
                for line in textwrap.wrap(raw, width=wrap_w,
                                          break_long_words=True,
                                          break_on_hyphens=False):
                    add(("DESC", line))
            while L and L[-1] == ("DESC", ""):
                L.pop()
            if c.categories:
                add(("DESC", ""))
                cats = "Categories: " + ", ".join(str(x) for x in c.categories)
                for line in textwrap.wrap(cats, width=wrap_w,
                                          break_long_words=True,
                                          break_on_hyphens=False):
                    add(("DESC", line))
        else:
            add(("DESC", "No description stored yet — run a rescan (r) "
                         "to fetch it from the data source."))
        add(("SEP", ""))
        add(("KV", "Price", "%s USD" % (fmt_price(c.price).strip())))
        add(("KV", "Market cap", fmt_money(c.mcap) + " USD  (rank #%s)" % c.rank))
        add(("KV", "24h volume", "%s USD  (%.2f%% of cap)" % (fmt_money(c.vol24h), c.vol_mcap * 100)))
        if m.get("circ_ratio") is not None:
            add(("KV", "Circulating / total", "%.1f%%" % (m["circ_ratio"] * 100)))
        add(("KV", "Contract (Base)", c.contract))
        add(("SEP", ""))
        add(("KV", "BUY SCORE (risk-guarded)", "%.1f / 100" % c.buy_score))
        add(("KV", "Chance of ≥+20% in ~30d", "%.1f %%" % c.rebound_prob))
        add(("KV", "DIP SCORE", "%.1f / 100" % c.dip_score))
        add(("KV", "Further-dip risk", "%.1f / 100" % c.risk))
        add(("KV", "Quality (liquidity/maturity)", "%.1f / 100" % c.quality))
        s = c.sentiment or {}
        if s:
            add(("KV", "Social sentiment", "%s %.0f/100 · %d posts · %d people"
                 % (s.get("label", "?"), float(s.get("score") or 50),
                    int(s.get("posts") or 0), int(s.get("contributors") or 0))))
        else:
            add(("KV", "Social sentiment", "no LunarCrush topic / chatter"))
        add(("KV", "Suggested tactical target", "%s USD" % fmt_price(c.target_price).strip()))
        plan = basecore.compute_buy_plan(c)
        if plan:
            add(("SEP", ""))
            add(("HDR", "LIMIT-BUY PLAN (risk-aware)"))
            add(("KV", "Balanced limit", "%s USD  (%.1f%% below spot)"
                 % (fmt_price(plan["limit"]).strip(), plan["distance_pct"])))
            add(("KV", "Fast / patient", "%s / %s USD"
                 % (fmt_price(plan["fast"]).strip(),
                    fmt_price(plan["patient"]).strip())))
            add(("KV", "Stop / invalidation", "%s USD"
                 % fmt_price(plan["stop"]).strip()))
            add(("KV", "Tactical target / +20%", "%s / %s USD"
                 % (fmt_price(plan["target"]).strip(),
                    fmt_price(plan.get("target_20", 0)).strip())))
            add(("KV", "Reward / risk", "%.1fR  ·  %.0f%% confidence"
                 % (plan["rr"], plan["confidence"])))
            add(("KV", "Expected fill", "~%d day(s)" % plan["fill_days"]))
        add(("SEP", ""))
        add(("HDR", "CHART STRUCTURE"))
        add(("KV", "Drawdown from 90d high", "%.1f %%" % (m.get("dd90", 0) * 100)))
        add(("KV", "Drawdown from 1y high", "%.1f %%" % (m.get("dd_all", 0) * 100)))
        add(("KV", "RSI(14) now / 10d low", "%.1f  /  %.1f" % (m.get("rsi", 0), m.get("rsi_min10", 0))))
        add(("KV", "Bollinger z(20)", "%.2f  (10d min %.2f)" % (m.get("z20", 0), m.get("z_min10", 0))))
        for tag, key in (("SMA20", "sma20"), ("SMA50", "sma50"),
                         ("SMA100", "sma100"), ("SMA200", "sma200")):
            v = m.get(key)
            if v:
                add(("KV", "Price vs %s" % tag, "%+.1f %%" % ((m["price"] / v - 1) * 100)))
        add(("KV", "Trend slope 15d / 60d", "%+.2f%%/d  /  %+.2f%%/d"
             % (m.get("slope15", 0), m.get("slope60", 0))))
        add(("KV", "Returns 7d/30d/60d", "%+.1f%% / %+.1f%% / %+.1f%%"
             % (m.get("ret7", 0) * 100, m.get("ret30", 0) * 100,
                m.get("ret60", 0) * 100)))
        add(("SEP", ""))
        add(("HDR", "DIP QUALITY EVIDENCE"))
        add(("KV", "Days since swing low", str(m.get("days_since_low", "?"))))
        add(("KV", "Post-dip low holding", "YES" if m.get("higher_lows") else "no"))
        add(("KV", "Volatility compressing", "YES" if m.get("vol_compress") else "no"))
        add(("KV", "Volume capitulation ratio", "%.2f (dry-up %.2f)"
             % (m.get("cap_ratio", 0), m.get("dryup", 0))))
        if m.get("support_level"):
            add(("KV", "Nearest support", "%s (%.1f%% below price)"
                 % (fmt_price(m["support_level"]).strip(), m["support_dist"] * 100)))
        add(("KV", "Mean-reversion room to target", "%.1f %%" % (m.get("room", 0) * 100)))
        add(("KV", "Historical analog rebound rate", "%.1f%% (n=%s days)"
             % (m.get("histP", 0) * 100, m.get("hist_n", 0))))
        add(("SEP", ""))
        add(("HDR", "UNLOCK WATCH"))
        add(("KV", "Unlock badge", getattr(c, "unlock_badge", "OK")))
        uw = [f for f in c.flags if any(w in f.lower() for w in
              ("unlock", "vesting", "cliff", "supply", "locked", "overhang"))]
        if uw:
            for f in uw:
                add(("FLAG", f))
        else:
            add(("KV", "Status", "no unlock danger detected"))
        add(("KV", "Vesting page", "press U to open on DefiLlama"))
        add(("SEP", ""))
        add(("HDR", "RISK FLAGS"))
        if c.flags:
            for f in c.flags:
                add(("FLAG", f))
        else:
            add(("KV", "Flags", "none"))
        near = m.get("near_miss")
        if near is not None and c.verdict not in ("EXCLUDED", "STRONG DIP BUY"):
            add(("SEP", ""))
            add(("HDR", "WHY NOT STRONG DIP BUY"))
            if near:
                for nreq in near:
                    add(("FLAG", nreq))
            else:
                add(("KV", "Note", "all numeric gates pass — trend structure check failed"))
        return L

    def draw_detail(self, c):
        s = self.stdscr
        H, W = s.getmaxyx()
        lines = self.coin_report_lines(c)
        off = getattr(self, "_detail_off", 0)
        off = max(0, min(off, max(0, len(lines) - (H - 6))))
        self._detail_off = off
        s.erase()
        self.frame(1, 1, H - 2, W - 2, "DEEP REPORT — %s" % c.symbol)
        y = 3
        for kind, *rest in lines[off: off + H - 6]:
            a = curses.A_BOLD if kind in ("HDR", "FLAG", "TITLE") else curses.A_NORMAL
            if kind == "TITLE":
                self.safe_addstr(y, 4, _u(rest[0]),
                                 curses.color_pair(C.TITLE) | curses.A_BOLD)
            elif kind == "HDR":
                self.safe_addstr(y, 4, _u("── " + rest[0]),
                                 curses.color_pair(C.CYAN) | curses.A_BOLD)
            elif kind == "SEP":
                self.safe_addstr(y, 4, "·" * min(40, W - 8),
                                 curses.color_pair(C.DIM) | curses.A_DIM)
            elif kind == "FLAG":
                self.safe_addstr(y, 6, _u("⚠ " + rest[0]), curses.color_pair(C.RED))
            elif kind == "DESC":
                self.safe_addstr(y, 6, _u(rest[0])[:W - 8],
                                 curses.color_pair(C.MONO))
            else:
                k, v = rest
                self.safe_addstr(y, 6, _u(k)[: min(30, W - 44)],
                                 curses.color_pair(C.DIM) | curses.A_DIM)
                col = C.MONO
                if "risk" in k.lower(): col = C.RED if c.risk >= 60 else C.YELLOW
                if "Rebound" in k: col = C.GREEN
                if "DIP SCORE" in k: col = C.GREEN if c.dip_score >= 55 else C.MONO
                self.safe_addstr(y, min(38, W - 2 - len(str(v))), _u(str(v)),
                                 curses.color_pair(col) | a)
            y += 1
        self.footer(_u(" ↑↓/PgUp/PgDn scroll │ Enter CoW Swap │ [c]hart │ [q]back "))
        s.refresh()

    # ---------------- chart screen ----------------
    def draw_chart(self, c, tf_idx, show_sma=True, show_rsi=True):
        s = self.stdscr
        H, W = s.getmaxyx()
        s.erase()
        name, days = TIMEFRAMES[tf_idx]
        self.frame(0, 0, H - 1, W - 1, "TERMINAL CHART — %s (%s) — %s" % (c.symbol, c.name, name))
        closes = c.closes[-days:] if len(c.closes) >= days else c.closes
        vols = c.volumes[-len(closes):]
        m = c.metrics

        # header line
        chg = (closes[-1] / closes[0] - 1) * 100 if len(closes) > 1 and closes[0] else 0
        s.addstr(1, 3, "%s  %s  %s  chg %+.1f%%  dd90 %.1f%%  RSI %.0f"
                 % (c.symbol, fmt_price(c.price).strip(), "USD", chg,
                    m.get("dd90", 0) * 100, m.get("rsi", 0)),
                 curses.color_pair(C.TITLE) | curses.A_BOLD)

        # timeframe tabs
        x = 3
        for i, (nm, _) in enumerate(TIMEFRAMES):
            attr = (curses.color_pair(C.SELECT) | curses.A_BOLD
                    if i == tf_idx else curses.color_pair(C.DIM) | curses.A_DIM)
            s.addstr(2, x, " %s " % nm, attr)
            x += len(nm) + 3

        chart_top = 4
        chart_h = max(6, H - chart_top - (6 if show_rsi else 3) - 2)
        chart_w = max(10, W - 10)
        canvas = braille_canvas(chart_w, chart_h)

        overlay = None
        if show_sma and len(closes) >= 50:
            sma = basecore.sma_series(closes, 50)
            pts = [v for v in sma if v is not None]
            if len(pts) > 2:
                overlay = pts + [pts[-1]] * (len(closes) - len(pts))
        elif show_sma and len(closes) >= 20:
            sma = basecore.sma_series(closes, 20)
            pts = [v for v in sma if v is not None]
            if len(pts) > 2:
                overlay = pts + [pts[-1]] * (len(closes) - len(pts))
        render_series(canvas, closes, overlay)

        for r in range(chart_h):
            line = "".join(chr(d) for d in canvas[r])
            s.addstr(chart_top + r, 4, line[: W - 6], curses.color_pair(C.GREEN) | curses.A_BOLD)
        # axis labels
        s.addstr(chart_top, 1, "%s" % fmt_money(max(closes))[:5], curses.color_pair(C.DIM))
        s.addstr(chart_top + chart_h - 1, 1, fmt_money(min(closes))[:5], curses.color_pair(C.DIM))
        if show_sma and overlay:
            s.addstr(chart_top + chart_h, 4, _u("─ price    ─ moving average (dim)"),
                     curses.color_pair(C.DIM) | curses.A_DIM)

        # volume strip
        vy = chart_top + chart_h + (2 if show_sma else 1)
        if vols and vy < H - 5:
            s.addstr(vy, 4, "VOL", curses.color_pair(C.DIM) | curses.A_DIM)
            vw = min(chart_w, W - 12)
            mx = max(vols) or 1
            cells = vw // 2
            for i in range(cells):
                seg = vols[max(0, i * len(vols) // cells): (i + 1) * len(vols) // cells] or [0]
                v = sum(seg) / len(seg) / mx
                bars = "▁▂▃▄▅▆▇█"
                ch = bars[min(len(bars) - 1, int(v * (len(bars) - 1) + 0.5))]
                s.addstr(vy, 8 + i * 2, ch * 2, curses.color_pair(C.CYAN))

        # RSI strip
        if show_rsi and vy + 3 < H - 2:
            rsi_arr = basecore.rsi_series(c.closes, 14)
            r = [v for v in rsi_arr if v is not None][-days:]
            if len(r) > 4:
                ry = vy + 2
                s.addstr(ry, 4, "RSI", curses.color_pair(C.DIM) | curses.A_DIM)
                canvas2 = braille_canvas(chart_w, 2)
                render_series(canvas2, r)
                for i in range(2):
                    s.addstr(ry + i, 8, "".join(chr(d) for d in canvas2[i])[: W - 10],
                             curses.color_pair(C.YELLOW))

        self.footer(_u(" ◄► or 1-4 timeframe │ [s]ma │ [r]si │ Enter CoW Swap │ [q]back "))
        s.refresh()

    def footer(self, text):
        s = self.stdscr
        H, W = s.getmaxyx()
        s.attron(curses.color_pair(C.HEADER) | curses.A_BOLD)
        s.addstr(H - 1, 0, text.ljust(W)[: W - 1])
        s.attroff(curses.color_pair(C.HEADER) | curses.A_BOLD)

    # ---------------- help ----------------
    def draw_help(self):
        s = self.stdscr
        H, W = s.getmaxyx()
        s.erase()
        self.frame(1, 1, H - 2, W - 2, "HELP — HOW THE DEEP STUDY WORKS")
        lines = [
            ("TITLE", "WHAT THIS APP DOES"),
            ("KV", "Universe", "Base tokens, mcap ≥ $100M"),
            ("KV", "Excluded", "stablecoins, LST/LRTs, wrapped BTC/ETH, RWA, unlock overhangs"),
            ("KV", "Unlock gate", "circ/total < 60% blocked; 60-80% flagged & penalized"),
            ("KV", "Unlock schedule", "no stale hard-coded calendar; live supply jumps + overhang"),
            ("KV", "Live unlock watch", "circulating-supply snapshots catch active unlocks"),
            ("KV", "U key", "open the token's vesting schedule on DefiLlama"),
            ("KV", "Study", "365 days of daily candles: RSI, Bollinger, SMA20/50/100/200,"),
            ("KV", "", "ATR-style volatility, volume capitulation & dry-up, swing lows,"),
            ("KV", "", "support clustering, drawdown depth, stabilization structure"),
            ("KV", "Rebound prob", "empirical rate at which THIS token (and its peer pool)"),
            ("KV", "", "rebounded ≥ +20% within 30 days from the same drawdown/RSI regime,"),
            ("KV", "", "blended with mean-reversion room + stabilization evidence"),
            ("KV", "Dip risk", "probability of another substantial leg down (knife-catching)"),
            ("KV", "Quality", "rank, liquidity (volume/mcap), history age, category checks"),
            ("KV", "Sources", "CoinGecko primary; CoinPaprika automatic fallback;"),
            ("KV", "", "Coinranking cross-check with COINRANKING_API_KEY env var"),
            ("KV", "Resilience", "skipped tokens are retried once and listed in the status bar"),
            ("KV", "When waiting", "rate-limit backoffs show a live countdown on the loading screen"),
            ("SEP", ""),
            ("TITLE", "KEYS"),
            ("KV", "↑ / ↓  j / k", "select token"),
            ("KV", "magenta symbol", "unlock watch active (vesting/cliff/supply jump)"),
            ("KV", "Enter", "open token on CoW Swap (Base) in the default browser"),
            ("KV", "u", "open the token's vesting/unlock schedule on DefiLlama"),
            ("KV", "d", "deep report (description first, then all metrics + evidence)"),
            ("KV", "c", "multi-timeframe terminal chart (7D/1M/3M/1Y)"),
            ("KV", "s", "cycle sort: opportunity / dip / rebound / low-risk"),
            ("KV", "r", "rescan (cached data refreshes automatically)"),
            ("KV", "q", "quit  (q / ESC also leaves sub-screens)"),
            ("SEP", ""),
            ("FLAG", "NOT FINANCIAL ADVICE — the study is statistical, not clairvoyant."),
        ]
        y = 3
        for kind, *rest in lines[: H - 6]:
            if kind == "TITLE":
                s.addstr(y, 4, _u(rest[0])[: W - 8], curses.color_pair(C.TITLE) | curses.A_BOLD)
            elif kind == "SEP":
                y += 0
            elif kind == "FLAG":
                s.addstr(y, 4, _u(rest[0])[: W - 8], curses.color_pair(C.RED))
            else:
                s.addstr(y, 4, _u(rest[0])[: 24], curses.color_pair(C.CYAN) | curses.A_BOLD)
                s.addstr(y, 30, _u(rest[1])[: W - 32], curses.color_pair(C.MONO))
            y += 1
        self.footer(" [q] back ")
        s.refresh()

    # ---------------- actions ----------------
    def open_cowswap(self, c):
        if not getattr(c, "contract", ""):
            self.status = "resolving %s contract…" % c.symbol
            self.draw_main()
            c.contract = basecore.resolve_contract(getattr(c, "cg_id", ""))
        if not c.contract:
            self.status = "could not resolve contract for %s" % c.symbol
            return
        url = basecore.COWSWAP_TOKEN_URL.format(contract=c.contract)
        try:
            subprocess.Popen(["xdg-open", url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.status = "opened %s on CoW Swap" % c.symbol
        except Exception as e:      # noqa: BLE001
            self.status = "browser error: %s" % e

    def open_defillama(self, c):
        slug = getattr(c, "llama_slug", "") or basecore.slugify(c.name)
        url = "https://defillama.com/unlocks/" + slug
        try:
            subprocess.Popen(["xdg-open", url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.status = "opened %s vesting schedule on DefiLlama" % c.symbol
        except Exception as e:      # noqa: BLE001
            self.status = "browser error: %s" % e

    def selected(self):
        if 0 <= self.sel < len(self.coins):
            return self.coins[self.sel]
        return None

    # ---------------- main loop ----------------
    def run(self):
        s = self.stdscr
        s.keypad(True)
        s.nodelay(False)
        curses.curs_set(0)
        s.timeout(100)
        basecore.WAIT_CALLBACK = self._wait_draw
        try:
            self._run_loop()
        finally:
            basecore.WAIT_CALLBACK = None

    def _run_loop(self):
        s = self.stdscr
        self.rescan()
        screen = "main"
        tf_idx = 1
        show_sma = True
        show_rsi = True
        while True:
            if screen == "main":
                self.draw_main()
                ch = s.getch()
                if ch in (curses.KEY_UP, ord("k")):
                    self.sel = max(0, self.sel - 1)
                    self._detail_off = 0
                elif ch in (curses.KEY_DOWN, ord("j")):
                    self.sel = min(len(self.coins) - 1, self.sel + 1)
                    self._detail_off = 0
                elif ch in (curses.KEY_HOME,):
                    self.sel = 0
                elif ch in (curses.KEY_END,):
                    self.sel = max(0, len(self.coins) - 1)
                elif ch in (10, 13, curses.KEY_ENTER):
                    c = self.selected()
                    if c:
                        self.open_cowswap(c)
                elif ch in (ord("d"), ord("D")):
                    if self.selected():
                        screen = "detail"
                        self._detail_off = 0
                elif ch in (ord("u"), ord("U")):
                    if self.selected():
                        self.open_defillama(self.selected())
                elif ch in (ord("c"), ord("C")):
                    if self.selected():
                        screen = "chart"
                elif ch in (ord("r"), ord("R")):
                    self.rescan()
                elif ch in (ord("s"), ord("S")):
                    self.sort_mode = (self.sort_mode + 1) % len(self.sort_names)
                    self.sort()
                elif ch in (ord("h"), ord("H"), ord("?")):
                    screen = "help"
                elif ch in (ord("q"), ord("Q")):
                    break
            elif screen == "detail":
                c = self.selected()
                self.draw_detail(c)
                ch = s.getch()
                if ch in (ord("q"), ord("Q"), 27):
                    screen = "main"
                elif ch in (curses.KEY_UP, ord("k")):
                    self._detail_off = getattr(self, "_detail_off", 0) - 1
                elif ch in (curses.KEY_DOWN, ord("j")):
                    self._detail_off = getattr(self, "_detail_off", 0) + 1
                elif ch == curses.KEY_PPAGE:
                    self._detail_off = getattr(self, "_detail_off", 0) - 10
                elif ch == curses.KEY_NPAGE:
                    self._detail_off = getattr(self, "_detail_off", 0) + 10
                elif ch in (10, 13, curses.KEY_ENTER):
                    self.open_cowswap(c)
                elif ch in (ord("u"), ord("U")):
                    self.open_defillama(c)
                elif ch in (ord("c"), ord("C")):
                    screen = "chart"
            elif screen == "chart":
                c = self.selected()
                if not c:
                    screen = "main"
                    continue
                self.draw_chart(c, tf_idx, show_sma, show_rsi)
                ch = s.getch()
                if ch in (ord("q"), ord("Q"), 27):
                    screen = "main"
                elif ch in (curses.KEY_LEFT,):
                    tf_idx = (tf_idx - 1) % len(TIMEFRAMES)
                elif ch in (curses.KEY_RIGHT,):
                    tf_idx = (tf_idx + 1) % len(TIMEFRAMES)
                elif ord("1") <= ch <= ord("4"):
                    tf_idx = ch - ord("1")
                elif ch in (ord("s"), ord("S")):
                    show_sma = not show_sma
                elif ch in (ord("r"), ord("R")):
                    show_rsi = not show_rsi
                elif ch in (10, 13, curses.KEY_ENTER):
                    self.open_cowswap(c)
                elif ch in (ord("u"), ord("U")):
                    self.open_defillama(c)
            elif screen == "help":
                self.draw_help()
                ch = s.getch()
                if ch in (ord("q"), ord("Q"), 27, 10, 13):
                    screen = "main"


# ------------------------------------------------------------------- main ---
# ---------------------------------------------------------------- diagnose -
def diagnose_token(symbol):
    """Live one-token autopsy: print every gate check for --diagnose=SYMBOL."""
    def pr(msg):
        print("… %s" % msg, flush=True)
    try:
        coins = basecore.fetch_base_universe(pr)
    except Exception as e:      # noqa: BLE001
        print("ERROR fetching universe: %s" % e)
        return 1
    basecore.compute_supply_jumps(coins)
    cands = [c for c in coins if (c.symbol or "").upper() == symbol.upper()]
    if not cands:
        print("NOT FOUND: no token '%s' in the top-1000 CoinGecko universe that "
              "has a Base platform address." % symbol)
        print("If it exists on Base, CoinGecko may not list its 'base' "
              "platform entry yet — that is a data-source gap, not a filter.")
        return 0

    for c in cands:
        print()
        print("=== DIAGNOSE %s (%s) | coingecko id: %s ===" % (c.symbol, c.name, c.cg_id))
        print("  contract                : %s" % c.contract)
        print("  market cap          : %s USD (rank %s)  [gate: >= $100M -> %s]"
              % (fmt_money(c.mcap), c.rank,
                 "PASS" if c.mcap >= basecore.MIN_MARKET_CAP else "FAIL"))
        vmc = c.vol_mcap
        print("  24h volume          : %s USD (%.2f%% of cap)"
              % (fmt_money(c.vol24h), vmc * 100))
        cr = c.circ_ratio
        print("  circulating / total : %s"
              % ("%.1f%%" % (cr * 100) if cr is not None else "unpublished"))
        print("  supply jump (35d)   : %+.2f%%" % getattr(c, "jump_pct", 0.0))

        why = []
        if c.mcap < basecore.MIN_MARKET_CAP:
            why.append("market cap below $100M")
        if basecore.is_stablecoin(c.symbol, c.name, []):
            why.append("stablecoin match")
        if basecore.is_lst(c.symbol, c.name, []):
            why.append("liquid-staking match")
        if basecore.is_rwa_or_gold(c.symbol, c.name, []):
            why.append("tokenized RWA match")
        if basecore.is_wrapped_major(c.symbol, c.name, []):
            why.append("wrapped blue-chip match")
        blocked, pen, warns, slug, badge = basecore.assess_unlocks(
            c.cg_id, cr, getattr(c, "jump_pct", 0.0))
        print("  unlock assessment   : badge=%s penalty=%.1f llama=%s"
              % (badge, pen, slug or "-"))
        if blocked:
            print("                        BLOCKED: %s" % blocked)
        for w in warns:
            print("                        * %s" % w)
        if blocked:
            why.append("unlock gate: " + blocked)
        if why:
            print()
            print("  RESULT: FILTERED OUT before deep study:")
            for w in why:
                print("    - " + w)
            continue

        try:
            basecore.fetch_coin_detail(c, pr)
            if basecore.is_stablecoin(c.symbol, c.name, c.categories):
                print("  RESULT: FILTERED OUT — category check: stablecoin (%s)"
                      % ", ".join(c.categories))
                continue
            if basecore.is_lst(c.symbol, c.name, c.categories):
                print("  RESULT: FILTERED OUT — category check: liquid staking (%s)"
                      % ", ".join(c.categories))
                continue
            if basecore.is_rwa_or_gold(c.symbol, c.name, c.categories):
                print("  RESULT: FILTERED OUT — category check: RWA/pegged asset (%s)"
                      % ", ".join(c.categories))
                continue
            if basecore.is_wrapped_major(c.symbol, c.name, c.categories):
                print("  RESULT: FILTERED OUT — category check: wrapped blue-chip (%s)"
                      % ", ".join(c.categories))
                continue
            basecore.fetch_chart_history(c, pr)
        except Exception as e:      # noqa: BLE001
            print("  RESULT: SKIPPED — data fetch failed: %s" % e)
            continue
        basecore.analyze_coin(c)
        print("  categories          : %s" % (", ".join(c.categories) or "none"))
        print("  quality             : %.1f" % c.quality)
        print("  dip / rebound / risk: %.1f / %.1f / %.1f"
              % (c.dip_score, c.rebound_prob, c.risk))
        print("  verdict             : %s" % c.verdict)
        nm = c.metrics.get("near_miss")
        if nm:
            print("  missing for STRONG  : %s" % "; ".join(nm))
        if c.verdict == "EXCLUDED":
            print("  (excluded -> hidden from the list unless --show-excluded)")
        elif c.verdict == "PASS":
            print("  (scored too low -> no strong verdict; press 'd' in the app "
                  "for the full gate analysis)")
        print("  flags               : %s" % ("; ".join(c.flags) or "none"))
    return 0


# ---------------------------------------------------------------- alert sound
def _ensure_alert_wav(path):
    """Generate a short musical "scan complete" jingle WAV (stdlib only):
    rising C-major arpeggio (C5-E5-G5-C6) into a bright C6+E6 sparkle chord.
    ~1.5 s, loud and clearly attention-grabbing."""
    if os.path.exists(path) and os.path.getsize(path) > 1000:
        return path
    import wave
    import math
    rate = 22050
    # (start_s, duration_s, freq_hz, amp) — additive composition
    seq = [
        (0.00, 0.15, 523.25, 0.30),    # C5
        (0.12, 0.15, 659.25, 0.30),    # E5
        (0.24, 0.15, 783.99, 0.32),    # G5
        (0.36, 0.36, 1046.50, 0.34),   # C6 (held)
        (0.36, 0.36, 783.99, 0.15),    # G5 harmony
        (0.78, 0.72, 1318.51, 0.30),   # E6 top sparkle
        (0.78, 0.72, 1046.50, 0.36),   # C6
        (0.78, 0.72, 659.25, 0.12),    # E5 body
        (1.10, 0.40, 1567.98, 0.10),   # G6 tail shimmer
    ]
    total = 1.55
    buf = [0.0] * int(rate * total)
    for start, dur, freq, amp in seq:
        n = int(rate * dur)
        off = int(rate * start)
        for i in range(n):
            t = i / rate
            env = math.exp(-3.0 * t / max(0.05, dur)) * min(1.0, t / 0.012)
            val = amp * env * (math.sin(2 * math.pi * freq * t)
                               + 0.15 * math.sin(2 * math.pi * freq * 2 * t)
                               + 0.06 * math.sin(2 * math.pi * freq * 3 * t))
            idx = off + i
            if idx < len(buf):
                buf[idx] += val
    peak = max(abs(v) for v in buf) or 1.0
    gain = 0.92 / peak
    frames = bytearray()
    for v in buf:
        v = max(-1.0, min(1.0, v * gain))
        frames += bytearray(struct.pack("<h", int(v * 32767)))
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    os.replace(tmp, path)
    return path


def play_alert_sound():
    """Best-effort alert chime when a scan finishes. Falls back to the
    terminal bell when no audio player is available."""
    try:
        import shutil
        wav = _ensure_alert_wav(os.path.join(basecore.CACHE_DIR, "alert.wav"))
        for player, extra in (("paplay", []), ("aplay", ["-q"]),
                              ("pw-play", []), ("play", ["-q"]),
                              ("ffplay", ["-nodisp", "-autoexit", "-loglevel", "quiet"])):
            exe = shutil.which(player)
            if exe:
                subprocess.Popen([exe] + extra + [wav],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL,
                                 start_new_session=True)
                return "audio: " + player
    except Exception:           # noqa: BLE001
        pass
    try:
        curses.beep()
        return "audio: terminal bell"
    except Exception:           # noqa: BLE001
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except Exception:       # noqa: BLE001
            pass
        return "audio: bell (stdout)"


def main(argv):
    demo = "--demo" in argv
    include_excluded = "--show-excluded" in argv
    if "--selftest" in argv:
        fails = basecore.selftest()
        return 0 if fails == 0 else 1

    diag = None
    for a in argv:
        if a.startswith("--diagnose="):
            diag = a.split("=", 1)[1]

    if diag:
        return diagnose_token(diag)

    dump = None
    for a in argv:
        if a.startswith("--dump="):
            dump = a.split("=", 1)[1]

    if "--test" in argv:
        # live headless pipeline test — prints the full text report
        def pr(msg):
            print("… %s" % msg, flush=True)
        coins = basecore.run_scan(pr, max_candidates=25)
        print()
        print(_u("╔═" + "═" * 96 + "╗"))
        print(_u("║ BASED TRADER ! by Chris T. — LIVE SCAN REPORT ").ljust(98, " ") + _u("║"))
        print(_u("╚═" + "═" * 96 + "╝"))
        hdr = ("%-4s %-9s %-10s %-8s %-7s %-6s %-6s %-6s %-6s %-6s %-8s %-16s"
               % ("RK", "SYM", "PRICE", "MCAP", "DD90", "RSI", "DIP", "REB", "RISK", "QUAL", "UNL", "VERDICT"))
        print(hdr)
        print("-" * len(hdr))
        for c in coins:
            m = c.metrics
            print("%-4s %-9s %-10s %-8s %-7.1f %-6.1f %-6.1f %-6.1f %-6.1f %-6.1f %-8s %-16s"
                  % (str(c.rank)[:4], c.symbol, fmt_price(c.price).strip(),
                     fmt_money(c.mcap), m.get("dd90", 0) * 100,
                     m.get("rsi", 0), c.dip_score, c.rebound_prob, c.risk,
                     c.quality, getattr(c, "unlock_badge", "OK"), c.verdict))
        nears = [c for c in coins if c.verdict not in ("EXCLUDED", "STRONG DIP BUY")]
        nears.sort(key=lambda c: (0 if c.verdict == "WATCHLIST" else
                                  1 if c.verdict == "SPECULATIVE" else 2,
                                  -c.rebound_prob))
        if nears:
            print()
            print("CLOSEST TO STRONG DIP BUY (what is missing):")
            for c in nears[:5]:
                nm = c.metrics.get("near_miss") or []
                print("  %-9s %-15s -> %s" % (c.symbol, c.verdict,
                      "; ".join(nm) if nm else "trend-structure gate only"))
        if coins:
            print()
            top = coins[0]
            app = App(None, demo=False)
            for line in app.coin_report_lines(top):
                if line[0] == "TITLE":
                    print("TOP PICK: " + line[1])
                elif line[0] == "FLAG":
                    print("  flag: " + line[1])
            print("CoW Swap: " + basecore.COWSWAP_TOKEN_URL.format(contract=top.contract))
        return 0

    if dump:
        def _dump(stdscr):
            init_colors()
            app = App(stdscr, demo=demo, include_excluded=include_excluded)
            app.coins = basecore.build_demo_universe()
            app.sort()
            app.status = "dump mode"
            c = app.coins[0]
            if dump == "detail":
                app.draw_detail(c)
            elif dump == "chart":
                app.draw_chart(c, 1, True, True)
            elif dump == "chart1y":
                app.draw_chart(c, 3, True, True)
            elif dump == "help":
                app.draw_help()
            else:
                app.draw_main()
            stdscr.refresh()
            curses.napms(400)
        curses.wrapper(_dump)
        return 0

    def ui(stdscr):
        init_colors()
        app = App(stdscr, demo=demo, include_excluded=include_excluded)
        app.run()

    try:
        curses.wrapper(ui)
    except KeyboardInterrupt:
        print("\nInterrupted — bye.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
