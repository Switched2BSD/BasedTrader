#!/usr/bin/env python3
"""
BASED TRADER ! by Chris T. - Qt desktop cockpit for Base-chain dip hunting.

The terminal app remains available in basedtrader.py.  This GUI shares the
same basedtrader.db history, descriptions and cache with it.
"""

import argparse
import os
import statistics
import sys
import time
import urllib.request
import zlib
from datetime import datetime, timedelta

from PyQt6.QtCore import (
    QObject, QPointF, QRectF, QSettings, QSize, Qt, QThread, QTimer, QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush, QColor, QDesktopServices, QFont, QIcon, QImage, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication, QButtonGroup, QComboBox, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QSplitter, QTableWidget, QTableWidgetItem,
    QTextBrowser, QVBoxLayout, QWidget, QHeaderView, QAbstractItemView,
)

import basecore

APP_NAME = "BASED TRADER ! by Chris T."
APP_VERSION = "2.4"
TIMEFRAMES = (("7D", 7), ("1M", 30), ("3M", 90), ("1Y", 365))

BG = "#080b12"
PANEL = "#0d1420"
PANEL_2 = "#111b2b"
BORDER = "#1d2a3e"
TEXT = "#e7eef9"
MUTED = "#7f8da6"
BLUE = "#0052ff"
BLUE_LIGHT = "#4f8cff"
GREEN = "#36d399"
RED = "#ff5d73"
AMBER = "#ffbd59"
PURPLE = "#a78bfa"


def fmt_money(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "--"
    sign = "-" if x < 0 else ""
    x = abs(x)
    for unit, div in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if x >= div:
            return "%s$%.2f%s" % (sign, x / div, unit)
    return "%s$%.2f" % (sign, x)


def fmt_price(p):
    try:
        p = float(p)
    except (TypeError, ValueError):
        return "--"
    if p >= 1000:
        return "$%s" % format(p, ",.2f")
    if p >= 1:
        return "$%.4f" % p
    if p >= 0.01:
        return "$%.6f" % p
    if p >= 0.0001:
        return "$%.8f" % p
    return "$%.10f" % p


def fmt_axis(p):
    try:
        p = float(p)
    except (TypeError, ValueError):
        return "--"
    if p >= 1000:
        return "$%s" % format(p, ",.0f")
    if p >= 10:
        return "$%.2f" % p
    if p >= 1:
        return "$%.3f" % p
    return "$%.5f" % p


def fmt_pct(v, digits=1):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "--"
    return ("+" if v >= 0 else "") + ("%." + str(digits) + "f%%") % v


def clamp(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def verdict_color(verdict):
    return {
        "STRONG DIP BUY": GREEN,
        "WATCHLIST": BLUE_LIGHT,
        "SPECULATIVE": AMBER,
        "PASS": MUTED,
        "FALLING KNIFE": RED,
        "EXCLUDED": RED,
    }.get(verdict, MUTED)


def risk_color(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = 50.0
    if value < 40:
        return GREEN
    if value < 60:
        return AMBER
    return RED


def risk_band(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = 50.0
    if value < 40:
        return "LOW"
    if value < 60:
        return "MODERATE"
    if value < 80:
        return "HIGH"
    return "EXTREME"


def risk_line_text(c, forecast=None):
    """Compact but explicit further-dip valuation for the detail header."""
    if c is None:
        return "FURTHER-DIP RISK  --"
    risk = float(getattr(c, "risk", 0) or 0)
    fc = forecast or basecore.further_dip_forecast(
        getattr(c, "closes", []) or [], risk)
    return ("FURTHER-DIP RISK  %.0f/100  %s   ·   %.0f%% LOWER LOW   ·   "
            "%.0f%% >5%% DIP  (%dd)" %
            (risk, risk_band(risk), fc["any"], fc["deep"], fc["horizon"]))


def sentiment_line_text(c):
    """One-line social read; never pretends missing chatter is a signal."""
    s = getattr(c, "sentiment", None) or {}
    if not s:
        return "SOCIAL SENTIMENT  --  no LunarCrush topic cached"
    label = s.get("label") or "NEUTRAL"
    score = float(s.get("score") or 50)
    posts = int(s.get("posts") or 0)
    people = int(s.get("contributors") or 0)
    trend = (s.get("trend") or "").strip()
    bits = ["SOCIAL SENTIMENT", "%s %.0f/100" % (label, score),
            "%s posts" % format(posts, ","), "%s people" % format(people, ",")]
    if trend:
        bits.append("trend " + trend)
    if s.get("stale"):
        bits.append("cached")
    return "  ·  ".join(bits)


def sentiment_color(c):
    s = getattr(c, "sentiment", None) or {}
    if not s or not s.get("available"):
        return MUTED
    score = float(s.get("score") or 50)
    if score >= 62:
        return GREEN
    if score <= 38:
        return RED
    return AMBER


def token_amount(x):
    """Token counts for the unlock note: 57.49B, 350.68M, ..."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "--"
    sign = "-" if x < 0 else ""
    x = abs(x)
    for unit, div in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if x >= div:
            return "%s%.2f%s" % (sign, x / div, unit)
    if x >= 1:
        return "%s%.2f" % (sign, x)
    return "%s%.4f" % (sign, x)


def unlock_explainer(c):
    """Plain-English explanation of the UNLOCK RISK badge and supply change."""
    if c is None:
        return ("<b>UNLOCK CHECK</b><br>Select a token to see how much of its "
                "supply is circulating, whether any is still locked, and what "
                "a supply change would mean.")
    badge = str(getattr(c, "unlock_badge", "") or "OK").strip()
    try:
        circ = float(getattr(c, "circ", 0) or 0)
    except (TypeError, ValueError):
        circ = 0.0
    try:
        jump = float(getattr(c, "jump_pct", 0) or 0)
    except (TypeError, ValueError):
        jump = 0.0
    ratio = getattr(c, "circ_ratio", None)
    try:
        ratio = float(ratio) if ratio is not None else None
    except (TypeError, ValueError):
        ratio = None

    bits = []
    if jump >= 1.5:
        hist = {}
        try:
            hist = basecore.load_supply_history().get(c.cg_id) or {}
        except Exception:   # noqa: BLE001
            hist = {}
        try:
            prev = float(hist.get("circ") or 0)
        except (TypeError, ValueError):
            prev = 0.0
        try:
            age = (time.time() - float(hist.get("ts") or 0)) / 86400.0
        except (TypeError, ValueError):
            age = 0.0
        when = " IN %.1f DAYS" % age if 0.1 < age < 40 else ""
        if prev > 0 and circ > prev:
            delta = circ - prev
            bits.append(
                "<b>SUPPLY +%.1f%%%s:</b> %s → %s %s (+%s)." %
                (jump, when, token_amount(prev), token_amount(circ),
                 c.symbol, token_amount(delta)))
        else:
            bits.append("<b>SUPPLY +%.1f%%%s:</b> current %s %s." %
                        (jump, when, token_amount(circ), c.symbol))
        if ratio is not None and ratio >= 0.90:
            msg = ("%.0f%% is already circulating, so this is not a locked-token "
                   "cliff. It is emissions/minting or a data-provider revision." %
                   (ratio * 100.0))
            if prev > 0 and circ > prev:
                dilution = max(0.0, (1.0 - prev / circ) * 100.0)
                msg += (" If the increase is real, existing holders are diluted "
                        "by about %.1f%%." % dilution)
            bits.append(msg)
            bits.append("SUP means circulating supply, measured against the "
                        "previous local snapshot, not a 24h price move.")
        elif ratio is not None:
            bits.append(
                "Only %.0f%% is circulating, so a jump this size can be an "
                "active unlock. The newly circulating tokens become sellable "
                "and dilute existing holders." % (ratio * 100.0))
        else:
            bits.append("SUP means circulating supply; verify the reason on "
                        "DefiLlama before sizing a buy.")

    if ratio is not None and ratio < 0.90:
        locked = max(0.0, (1.0 - ratio) * 100.0)
        if jump < 1.5:
            if ratio < 0.60:
                bits.append(
                    "<b>HEAVY LOCK OVERHANG:</b> only %.0f%% is circulating; "
                    "%.0f%% is still locked or unvested." % (ratio * 100.0, locked))
            else:
                bits.append(
                    "<b>LOCKED SUPPLY %.0f%%:</b> %.0f%% is circulating; %.0f%% "
                    "is still locked or unvested." % (locked, ratio * 100.0, locked))
        else:
            bits.append("Another %.0f%% of total supply remains locked or "
                        "unvested." % locked)
        bits.append("Future releases add sellable supply and can dilute holders. "
                    "No dated Base unlock calendar is tracked; check DefiLlama "
                    "for the current schedule.")

    if badge.startswith(("VEST", "LIN")):
        bits.append("<b>ONGOING VESTING:</b> the engine badge <b>%s</b> means "
                    "tokens are released continuously, not in one cliff. That "
                    "steady supply is a background headwind." % badge)
    elif badge.startswith(("WARN", "SOON", "CLIFF", "UNLOCKING", "UNLOCK")):
        bits.append("<b>SCHEDULED UNLOCK:</b> engine badge <b>%s</b> is a dated "
                    "cliff or pending release. It adds sellable supply around "
                    "that date; check DefiLlama for the exact size and date." %
                    badge)

    if not bits:
        if ratio is not None and ratio >= 0.995:
            bits.append("<b>NO LOCK OVERHANG DETECTED:</b> 100% is circulating, "
                        "so there is no locked bucket left to unlock.")
        elif ratio is not None:
            bits.append("<b>NO LARGE LOCK OVERHANG DETECTED:</b> %.0f%% is "
                        "circulating." % (ratio * 100.0))
        else:
            bits.append("<b>NO UNLOCK DATA:</b> the engine has no total-supply "
                        "figure for this token.")
        bits.append("No dated Base unlock calendar is tracked; verify DefiLlama "
                    "before sizing a buy.")

    return "<b>UNLOCK CHECK</b><br>" + "<br>".join(bits)


def short_contract(c):
    c = c or ""
    return (c[:8] + "..." + c[-6:]) if len(c) > 22 else (c or "no contract")


def chg24(c):
    try:
        if len(c.closes) >= 2 and c.closes[-2] > 0:
            return (c.price / c.closes[-2] - 1.0) * 100.0
    except Exception:
        pass
    return 0.0


def token_key(c):
    return basecore.icon_key(getattr(c, "contract", ""), getattr(c, "cg_id", ""))


class BaseLogo(QWidget):
    """A hand-drawn vector version of the Base mark, tuned for this dark UI."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(174, 46)
        self.setToolTip("Base network")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(1, 7, 32, 32)
        glow = QLinearGradient(r.topLeft(), r.bottomRight())
        glow.setColorAt(0.0, QColor("#2d73ff"))
        glow.setColorAt(1.0, QColor(BLUE))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(glow))
        p.drawRoundedRect(r, 8, 8)
        p.setBrush(QColor(255, 255, 255, 28))
        p.drawRoundedRect(QRectF(5, 11, 24, 10), 5, 5)
        p.setPen(QColor(TEXT))
        f = QFont("DejaVu Sans", 22)
        f.setWeight(QFont.Weight.DemiBold)
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, -1.2)
        p.setFont(f)
        p.drawText(QRectF(41, 0, 132, 46),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   "base")


class StatCard(QFrame):
    def __init__(self, title, value="--", sub="", parent=None):
        super().__init__(parent)
        self.setObjectName("statCard")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(1)
        self.title = QLabel(title.upper())
        self.title.setObjectName("statTitle")
        self.value = QLabel(value)
        self.value.setObjectName("statValue")
        self.sub = QLabel(sub)
        self.sub.setObjectName("statSub")
        lay.addWidget(self.title)
        lay.addWidget(self.value)
        lay.addWidget(self.sub)

    def set(self, value, sub=None):
        self.value.setText(value)
        if sub is not None:
            self.sub.setText(sub)


class PriceChart(QWidget):
    copy_requested = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(330)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.coin = None
        self.values = []
        self.volumes = []
        self.times = []
        self.days = 90
        self.plan = None
        self.hover = -1
        self._plot = QRectF()

    def set_coin(self, coin, days=90):
        self.coin = coin
        self.days = days
        self.values = []
        self.volumes = []
        self.times = []
        if coin and coin.closes:
            n = len(coin.closes)
            start = max(0, n - int(days))
            self.values = [float(x) for x in coin.closes[start:]]
            self.volumes = [float(x) for x in (coin.volumes[start:] or [])]
            self.times = list((coin.times[start:] or []))
            while len(self.volumes) < len(self.values):
                self.volumes.append(0.0)
            while len(self.times) < len(self.values):
                self.times.append(0)
        self.hover = -1
        self.update()

    def set_days(self, days):
        self.days = days
        if self.coin:
            self.set_coin(self.coin, days)

    def set_plan(self, plan):
        self.plan = plan
        self.update()

    def _x(self, i):
        n = len(self.values)
        r = self._plot
        if n <= 1:
            return r.left()
        return r.left() + (i / float(n - 1)) * r.width()

    def _y(self, price):
        r = self._plot
        lo, hi = self._range()
        if hi <= lo:
            return r.center().y()
        return r.bottom() - ((price - lo) / (hi - lo)) * r.height()

    def _range(self):
        if not self.values:
            return 0.0, 1.0
        lo, hi = min(self.values), max(self.values)
        span = hi - lo
        pad = max(span * 0.07, hi * 0.008, 1e-12)
        return lo - pad, hi + pad

    def _fixed_tag(self, p, x, y, text, bg, fg, right=False):
        fm = p.fontMetrics()
        w = fm.horizontalAdvance(text) + 16
        h = 20
        if right:
            x -= w
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(bg))
        p.drawRoundedRect(QRectF(x, y, w, h), 5, 5)
        p.setPen(QColor(fg))
        p.drawText(QRectF(x + 8, y, w - 16, h),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   text)
        return w

    def _tag(self, p, x, y, text, bg, fg, above=True):
        fm = p.fontMetrics()
        w = fm.horizontalAdvance(text) + 16
        h = 24
        x = max(self._plot.left() + 3, min(x - w / 2, self._plot.right() - w - 3))
        yy = y - h - 11 if above else y + 11
        if yy < self._plot.top() + 2:
            yy = y + 11
        if yy + h > self._plot.bottom() - 2:
            yy = y - h - 11
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(bg))
        p.drawRoundedRect(QRectF(x, yy, w, h), 6, 6)
        p.setPen(QColor(fg))
        p.drawText(QRectF(x + 8, yy, w - 16, h),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   text)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()
        bg = QLinearGradient(0, 0, 0, H)
        bg.setColorAt(0.0, QColor("#0c1523"))
        bg.setColorAt(1.0, QColor("#090e18"))
        p.fillRect(self.rect(), QBrush(bg))

        if not self.values:
            p.setPen(QColor(MUTED))
            p.setFont(QFont("DejaVu Sans", 11))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                       "No chart loaded yet.\nRun a scan to study the Base market.")
            return

        self._plot = QRectF(68, 46, max(80, W - 84), max(100, H - 82))
        r = self._plot
        p.setPen(QPen(QColor(BORDER), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(r, 4, 4)

        lo, hi = self._range()
        p.setFont(QFont("DejaVu Sans", 9))
        for i in range(5):
            frac = i / 4.0
            y = r.bottom() - frac * r.height()
            p.setPen(QPen(QColor(29, 42, 62, 150), 1, Qt.PenStyle.DotLine))
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            val = lo + frac * (hi - lo)
            p.setPen(QColor(MUTED))
            p.drawText(QRectF(3, y - 9, 60, 18),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                       fmt_axis(val))

        maxv = max(self.volumes or [0]) or 1.0
        n = len(self.values)
        step = r.width() / max(1, n - 1)
        bar_w = max(1.2, min(5.0, step * 0.55))
        p.setPen(Qt.PenStyle.NoPen)
        for i, v in enumerate(self.volumes):
            if v <= 0:
                continue
            bh = (v / maxv) * (r.height() * 0.18)
            p.setBrush(QColor(0, 82, 255, 48))
            p.drawRect(QRectF(self._x(i) - bar_w / 2, r.bottom() - bh,
                              bar_w, bh))

        pts = [QPointF(self._x(i), self._y(v)) for i, v in enumerate(self.values)]
        line = QPainterPath()
        line.moveTo(pts[0])
        for pt in pts[1:]:
            line.lineTo(pt)
        area = QPainterPath(line)
        area.lineTo(QPointF(pts[-1].x(), r.bottom()))
        area.lineTo(QPointF(pts[0].x(), r.bottom()))
        area.closeSubpath()
        fill = QLinearGradient(0, r.top(), 0, r.bottom())
        fill.setColorAt(0.0, QColor(0, 82, 255, 105))
        fill.setColorAt(0.7, QColor(0, 82, 255, 24))
        fill.setColorAt(1.0, QColor(0, 82, 255, 2))
        p.fillPath(area, QBrush(fill))
        p.setPen(QPen(QColor(BLUE_LIGHT), 2.4))
        p.drawPath(line)

        hi = max(self.values)
        lo_v = min(self.values)
        hi_i = self.values.index(hi)
        lo_i = self.values.index(lo_v)
        hi_pt = QPointF(self._x(hi_i), self._y(hi))
        lo_pt = QPointF(self._x(lo_i), self._y(lo_v))
        p.setBrush(QColor(GREEN))
        p.setPen(QPen(QColor("#092218"), 3))
        p.drawEllipse(hi_pt, 5, 5)
        p.setBrush(QColor(RED))
        p.setPen(QPen(QColor("#2a0b12"), 3))
        p.drawEllipse(lo_pt, 5, 5)
        p.setFont(QFont("DejaVu Sans", 9, QFont.Weight.DemiBold))
        # Legend lives in the top margin so the callouts can never collide
        # with the curve, the NOW badge or each other.
        self._fixed_tag(p, r.left() + 2, 3, "HIGH " + fmt_price(hi),
                        "#0c2a20", GREEN)
        self._fixed_tag(p, r.left() + 2, 24, "LOW " + fmt_price(lo_v),
                        "#2a0d16", RED)
        rng = hi - lo_v
        rng_pct = (rng / lo_v * 100.0) if lo_v > 0 else 0.0
        range_text = "RANGE %s  /  %+.1f%%" % (fmt_price(rng), rng_pct)
        self._fixed_tag(p, r.right() - 2, 3, range_text,
                        "#10223c", BLUE_LIGHT, right=True)

        now = self.values[-1]
        now_y = self._y(now)
        p.setPen(QPen(QColor(231, 238, 249, 125), 1, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(r.left(), now_y), QPointF(r.right(), now_y))
        p.setFont(QFont("DejaVu Sans", 9, QFont.Weight.DemiBold))
        self._tag(p, r.right() - 30, now_y, "NOW " + fmt_price(now),
                  "#13243f", TEXT, above=True)

        if self.plan and self.plan.get("limit"):
            lim = float(self.plan["limit"])
            if lo <= lim <= hi:
                ly = self._y(lim)
                p.setPen(QPen(QColor(AMBER), 1.2, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(r.left(), ly), QPointF(r.right(), ly))
                self._tag(p, r.left() + 8, ly,
                          "BUY LIMIT " + fmt_price(lim), "#2a210e", AMBER,
                          above=False)

        p.setFont(QFont("DejaVu Sans", 9))
        p.setPen(QColor(MUTED))
        for i in (0, n // 3, (2 * n) // 3, n - 1):
            if 0 <= i < n:
                label = self._date_label(i)
                x = self._x(i)
                left = max(0.0, min(x - 40.0, r.right() - 80.0))
                p.drawText(QRectF(left, r.bottom() + 7, 80, 18),
                           Qt.AlignmentFlag.AlignHCenter, label)

        if 0 <= self.hover < n:
            hv = self.values[self.hover]
            hx = self._x(self.hover)
            hy = self._y(hv)
            p.setPen(QPen(QColor(231, 238, 249, 85), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(hx, r.top()), QPointF(hx, r.bottom()))
            p.setBrush(QColor(TEXT))
            p.setPen(QPen(QColor(BLUE), 2))
            p.drawEllipse(QPointF(hx, hy), 4, 4)
            txt = "%s   %s" % (self._date_label(self.hover), fmt_price(hv))
            p.setFont(QFont("DejaVu Sans", 9, QFont.Weight.DemiBold))
            self._tag(p, hx, hy, txt, "#1a263a", TEXT, above=True)

    def _date_label(self, i):
        try:
            t = self.times[i] if self.times and i < len(self.times) else 0
            if t and t > 100000000000:
                return datetime.fromtimestamp(t / 1000.0).strftime("%d %b")
            # Demo/synthetic histories store day indices.  Present them as
            # dates ending today rather than 1970.
            return (datetime.now() - timedelta(days=len(self.values) - 1 - i)).strftime("%d %b")
        except Exception:
            return "D-%d" % (len(self.values) - i)

    def mouseMoveEvent(self, event):
        if not self.values or not self._plot.contains(event.position()):
            if self.hover != -1:
                self.hover = -1
                self.update()
            return
        x = event.position().x()
        n = len(self.values)
        idx = int(round((x - self._plot.left()) /
                        max(1.0, self._plot.width()) * (n - 1)))
        idx = max(0, min(n - 1, idx))
        if idx != self.hover:
            self.hover = idx
            self.update()

    def leaveEvent(self, event):
        if self.hover != -1:
            self.hover = -1
            self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton and self.coin:
            self.copy_requested.emit(self.coin)


class CoinTable(QTableWidget):
    copy_requested = pyqtSignal(object)
    open_requested = pyqtSignal(object)
    coin_selected = pyqtSignal(object)

    HEADERS = ("#", "TOKEN", "PRICE", "MCAP", "BUY", "20%", "DIP",
               "RISK", "QUAL", "VERDICT")

    def __init__(self, parent=None):
        super().__init__(0, len(self.HEADERS), parent)
        self.coins = []
        self._icons = {}
        self.setHorizontalHeaderLabels(self.HEADERS)
        self.setShowGrid(False)
        self.setAlternatingRowColors(False)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSortingEnabled(False)
        self.setWordWrap(False)
        self.verticalHeader().setVisible(False)
        self.setIconSize(QSize(46, 46))
        self.verticalHeader().setDefaultSectionSize(58)
        self.horizontalHeader().setHighlightSections(False)
        self.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for i, width in ((0, 30), (2, 82), (3, 70), (4, 42),
                         (5, 44), (6, 42), (7, 42), (8, 40), (9, 84)):
            self.setColumnWidth(i, width)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.horizontalHeader().setMinimumSectionSize(28)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.itemSelectionChanged.connect(self._on_selection)

    def set_coins(self, coins):
        self.blockSignals(True)
        self.clearContents()
        self.coins = list(coins)
        self.setRowCount(len(self.coins))
        for row, c in enumerate(self.coins):
            sym = QTableWidgetItem("%s  %s" % (c.symbol, c.name[:24]))
            sym.setData(Qt.ItemDataRole.UserRole, c)
            sline = sentiment_line_text(c)
            sym.setToolTip("%s\n%s\n%s\n%s" % (c.name, c.symbol,
                                                 c.contract or "no contract", sline))
            sym.setIcon(self._placeholder_icon(c))
            self.setItem(row, 0, QTableWidgetItem(str(row + 1)))
            self.setItem(row, 1, sym)
            self.setItem(row, 2, self._num(fmt_price(c.price)))
            self.setItem(row, 3, self._num(fmt_money(c.mcap)))
            buy = self._num("%.0f" % (c.buy_score or 0))
            buy.setForeground(QBrush(QColor(
                GREEN if c.buy_score >= 65 else
                (AMBER if c.buy_score >= 45 else RED))))
            buy.setToolTip("Risk-guarded BUY score: quality + 20% odds + setup, "
                           "minus further-dip risk (high risk is hard-capped).")
            self.setItem(row, 4, buy)
            chance = self._num("%.0f%%" % (c.rebound_prob or 0))
            chance.setForeground(QBrush(QColor(
                GREEN if c.rebound_prob >= 55 else
                (AMBER if c.rebound_prob >= 40 else RED))))
            chance.setToolTip("Historical chance of a +20% move within ~30 days")
            self.setItem(row, 5, chance)
            dip = self._num("%.1f" % c.dip_score)
            dip.setForeground(QBrush(QColor(BLUE_LIGHT if c.dip_score >= 50 else TEXT)))
            self.setItem(row, 6, dip)
            risk = self._num("%.0f" % (c.risk or 0))
            risk.setForeground(QBrush(QColor(risk_color(c.risk))))
            risk.setToolTip("Further-dip risk score (0-100); higher is more dangerous")
            self.setItem(row, 7, risk)
            qual = self._num("%.0f" % c.quality)
            qual.setToolTip("Quality: liquidity, turnover, maturity and supply")
            self.setItem(row, 8, qual)
            vtxt = {"STRONG DIP BUY": "STRONG", "WATCHLIST": "WATCH",
                    "SPECULATIVE": "SPEC"}.get(c.verdict or "PASS", c.verdict or "PASS")
            verdict = QTableWidgetItem(vtxt)
            verdict.setForeground(QBrush(QColor(verdict_color(c.verdict))))
            self.setItem(row, 9, verdict)
        self.blockSignals(False)
        if self.coins:
            self.selectRow(0)
        else:
            self.coin_selected.emit(None)

    @staticmethod
    def _num(text):
        it = QTableWidgetItem(text)
        it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return it

    def _on_selection(self):
        rows = self.selectionModel().selectedRows() if self.selectionModel() else []
        if not rows:
            return
        c = self.coin_at(rows[0].row())
        self.coin_selected.emit(c)

    def coin_at(self, row):
        if 0 <= row < len(self.coins):
            return self.coins[row]
        return None

    def _placeholder_icon(self, c):
        pix = QPixmap(48, 48)
        pix.fill(Qt.GlobalColor.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        hue = zlib.crc32((c.symbol or "?").encode("utf-8")) % 360
        col = QColor.fromHsv(hue, 145, 205)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawEllipse(QRectF(4, 4, 40, 40))
        p.setPen(QColor("#07101d"))
        f = QFont("DejaVu Sans", 11, QFont.Weight.Bold)
        p.setFont(f)
        initials = (c.symbol or "?")[:2].upper()
        p.drawText(QRectF(4, 4, 40, 40), Qt.AlignmentFlag.AlignCenter, initials)
        p.end()
        return QIcon(pix)

    def set_icon(self, key, pix):
        self._icons[key] = pix
        for row, c in enumerate(self.coins):
            if token_key(c) == key:
                item = self.item(row, 1)
                if item:
                    item.setIcon(QIcon(pix))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            row = self.rowAt(int(event.position().y()))
            c = self.coin_at(row)
            if c:
                self.copy_requested.emit(c)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            row = self.rowAt(int(event.position().y()))
            c = self.coin_at(row)
            if c:
                self.open_requested.emit(c)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        c = self.coin_at(self.currentRow())
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and c:
            self.open_requested.emit(c)
            event.accept()
            return
        if event.key() == Qt.Key.Key_C and event.modifiers() & Qt.KeyboardModifier.ControlModifier and c:
            self.copy_requested.emit(c)
            event.accept()
            return
        super().keyPressEvent(event)


class _IconWorker(QThread):
    done = pyqtSignal(str, str)

    def __init__(self, key, url, path, parent=None):
        super().__init__(parent)
        self.key = key
        self.url = url
        self.path = path

    def run(self):
        try:
            req = urllib.request.Request(
                self.url, headers={"User-Agent": "BasedTrader/2.0"})
            with urllib.request.urlopen(req, timeout=20) as f:
                data = f.read(3_000_000 + 1)
            if not data or len(data) > 3_000_000:
                return
            img = QImage.fromData(data)
            if img.isNull():
                return
            if img.width() > 160 or img.height() > 160:
                img = img.scaled(160, 160, Qt.AspectRatioMode.KeepAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation)
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            if img.save(self.path, "PNG"):
                self.done.emit(self.key, self.path)
        except Exception:
            return


class IconCache(QObject):
    ready = pyqtSignal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pending = {}
        self.paths = {}
        self.threads = []

    def request(self, coin):
        key = token_key(coin)
        if not key:
            return
        path = basecore.icon_path(coin.contract, coin.cg_id)
        if os.path.exists(path):
            self.paths[key] = path
            self.ready.emit(key, path)
            return
        meta = basecore.icon_lookup(coin.contract, coin.cg_id)
        if meta and os.path.exists(meta.get("path") or ""):
            self.paths[key] = meta["path"]
            self.ready.emit(key, meta["path"])
            return
        url = getattr(coin, "image_url", "") or (meta or {}).get("url", "")
        if not url or key in self.pending:
            return
        worker = _IconWorker(key, url, path)
        worker.done.connect(self._done)
        worker.finished.connect(lambda w=worker: self._cleanup(w))
        self.pending[key] = worker
        self.threads.append(worker)
        worker.start()

    def _done(self, key, path):
        if key not in self.pending:
            return
        self.pending.pop(key, None)
        self.paths[key] = path
        self.ready.emit(key, path)

    def _cleanup(self, worker):
        if worker in self.threads:
            self.threads.remove(worker)
        worker.deleteLater()

    def wait_for_icons(self, timeout=1500):
        end = time.time() + timeout / 1000.0
        for w in list(self.threads):
            left = max(1, int((end - time.time()) * 1000))
            w.wait(left)

    def shutdown(self, timeout=800):
        """Do not let a slow logo download outlive the window."""
        for w in list(self.threads):
            if not w.isRunning():
                continue
            w.requestInterruption()
            if not w.wait(timeout):
                w.terminate()
                w.wait(500)


class ScanWorker(QThread):
    progress = pyqtSignal(str)
    wait_update = pyqtSignal(str, int)
    done = pyqtSignal(list)
    failed = pyqtSignal(str)

    def __init__(self, demo=False, parent=None):
        super().__init__(parent)
        self.demo = demo
        self.cancelled = False

    def cancel(self):
        self.cancelled = True

    def _progress(self, msg):
        if self.cancelled:
            raise RuntimeError("scan cancelled")
        self.progress.emit(str(msg))

    def _wait_status(self, msg, seconds_left):
        """Forward basecore's rate-limit/network wait countdown to the GUI."""
        if not self.cancelled:
            self.wait_update.emit(str(msg), max(0, int(seconds_left)))

    def run(self):
        # The engine calls this twice a second while it is sleeping for a 429,
        # so the window can show "rate limited / 42s left" instead of freezing.
        previous_wait = basecore.WAIT_CALLBACK
        basecore.WAIT_CALLBACK = self._wait_status
        try:
            if self.demo:
                coins = basecore.build_demo_universe()
            else:
                self._progress("Starting Base scan...")
                coins = basecore.run_scan(self._progress, max_candidates=60)
            self.done.emit(coins)
        except Exception as e:
            if not self.cancelled:
                self.failed.emit(str(e))
        finally:
            basecore.WAIT_CALLBACK = previous_wait


class BuyPlanCard(QFrame):
    copy_limit_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("planCard")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 14, 18, 16)
        lay.setSpacing(10)
        top = QHBoxLayout()
        title = QLabel("LIMIT BUY LADDER")
        title.setObjectName("sectionTitle")
        self.confidence = QLabel("--")
        self.confidence.setObjectName("confidencePill")
        top.addWidget(title)
        top.addStretch(1)
        top.addWidget(self.confidence)
        lay.addLayout(top)
        hero = QHBoxLayout()
        self.limit = QLabel("--")
        self.limit.setObjectName("limitHero")
        self.limit_note = QLabel("waiting for a chart")
        self.limit_note.setObjectName("muted")
        hero.addWidget(self.limit)
        hero.addWidget(self.limit_note, 1, Qt.AlignmentFlag.AlignBottom)
        lay.addLayout(hero)
        ladder = QHBoxLayout()
        self.level_labels = {}
        for name in ("FAST", "BALANCED", "PATIENT"):
            box = QFrame()
            box.setObjectName("ladderCell")
            bl = QVBoxLayout(box)
            bl.setContentsMargins(10, 7, 10, 7)
            k = QLabel(name)
            k.setObjectName("statTitle")
            v = QLabel("--")
            v.setObjectName("ladderValue")
            bl.addWidget(k)
            bl.addWidget(v)
            ladder.addWidget(box)
            self.level_labels[name] = v
        lay.addLayout(ladder)
        grid = QGridLayout()
        grid.setHorizontalSpacing(22)
        grid.setVerticalSpacing(5)
        self.detail_labels = {}
        for row, (key, label) in enumerate((("stop", "STOP / INVALIDATION"),
                                            ("target", "TACTICAL TARGET"),
                                            ("target20", "+20% TARGET"),
                                            ("chance", "+20% CHANCE"),
                                            ("buy", "BUY SCORE"),
                                            ("rr", "REWARD / RISK"),
                                            ("fill", "EXPECTED FILL"))):
            k = QLabel(label)
            k.setObjectName("statTitle")
            v = QLabel("--")
            v.setObjectName("planValue")
            grid.addWidget(k, row, 0)
            grid.addWidget(v, row, 1)
            self.detail_labels[key] = v
        lay.addLayout(grid)
        self.thesis = QLabel("")
        self.thesis.setObjectName("thesis")
        self.thesis.setWordWrap(True)
        lay.addWidget(self.thesis)
        self.warnings = QLabel("")
        self.warnings.setObjectName("warningText")
        self.warnings.setWordWrap(True)
        lay.addWidget(self.warnings)
        row = QHBoxLayout()
        self.copy_btn = QPushButton("Copy limit price")
        self.copy_btn.setObjectName("ghostButton")
        self.copy_btn.clicked.connect(self._copy)
        row.addStretch(1)
        row.addWidget(self.copy_btn)
        lay.addLayout(row)
        self.plan = None
        self.copy_btn.setEnabled(False)

    def _copy(self):
        if self.plan and self.plan.get("limit"):
            self.copy_limit_requested.emit(fmt_price(self.plan["limit"]))

    def set_plan(self, plan, price, coin=None):
        self.plan = plan
        self.copy_btn.setEnabled(bool(plan))
        if not plan:
            self.limit.setText("--")
            self.limit_note.setText("not enough history")
            self.confidence.setText("--")
            for v in self.level_labels.values():
                v.setText("--")
            for v in self.detail_labels.values():
                v.setText("--")
            self.thesis.setText("")
            self.warnings.setText("")
            return
        dist = plan.get("distance_pct", 0)
        self.limit.setText(fmt_price(plan["limit"]))
        self.limit_note.setText("%.1f%% below spot  /  %.1f%% ATR" %
                                (dist, plan.get("atr_pct", 0)))
        conf = plan.get("confidence", 0)
        self.confidence.setText("%.0f%% CONFIDENCE" % conf)
        self.confidence.setStyleSheet(
            "color:%s; border-color:%s;" %
            (GREEN if conf >= 70 else (AMBER if conf >= 50 else RED),
             GREEN if conf >= 70 else (AMBER if conf >= 50 else RED)))
        for name, key in (("FAST", "fast"), ("BALANCED", "limit"),
                          ("PATIENT", "patient")):
            self.level_labels[name].setText(fmt_price(plan.get(key, 0)))
        self.detail_labels["stop"].setText(fmt_price(plan.get("stop", 0)))
        self.detail_labels["target"].setText(fmt_price(plan.get("target", 0)))
        self.detail_labels["target20"].setText(fmt_price(plan.get("target_20", 0)))
        chance = float(getattr(coin, "rebound_prob", 0) or 0)
        self.detail_labels["chance"].setText("%.0f%%  (%s)" %
                                             (chance, "historic odds" if chance else "--"))
        buy = float(getattr(coin, "buy_score", 0) or 0)
        self.detail_labels["buy"].setText(
            "%.0f / 100  %s" % (buy, "BUY" if buy >= 65 else
                               ("WAIT" if buy >= 45 else "AVOID")))
        self.detail_labels["rr"].setText("%.1fR" % plan.get("rr", 0))
        self.detail_labels["fill"].setText("~%d day(s) at current ATR" %
                                           plan.get("fill_days", 0))
        self.thesis.setText(plan.get("thesis", ""))
        self.warnings.setText("  ".join(plan.get("warnings", [])))
        self.warnings.setVisible(bool(plan.get("warnings")))


class DetailPanel(QFrame):
    copy_requested = pyqtSignal(object)
    open_requested = pyqtSignal(object)
    copy_text_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("detailPanel")
        self.coin = None
        self.days = 90
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 12, 10, 14)
        lay.setSpacing(9)

        head = QHBoxLayout()
        head.setSpacing(4)
        self.icon = QLabel()
        self.icon.setFixedSize(54, 54)
        self.icon.setStyleSheet("background:#111c2d; border-radius:14px;")
        self.icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(self.icon)
        names = QVBoxLayout()
        self.name = QLabel("Select a token")
        self.name.setObjectName("detailName")
        self.symbol = QLabel("Middle-click any row to copy its contract")
        self.symbol.setObjectName("muted")
        self.risk_line = QLabel("FURTHER-DIP RISK  --")
        self.risk_line.setObjectName("riskLine")
        self.risk_line.setWordWrap(True)
        self.risk_line.setMinimumWidth(0)
        self.risk_line.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        names.addWidget(self.name)
        names.addWidget(self.symbol)
        head.addLayout(names, 1)
        self.verdict = QLabel("--")
        self.verdict.setObjectName("verdictPill")
        head.addWidget(self.verdict, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(head)
        lay.addWidget(self.risk_line)

        self.unlock_note = QLabel(unlock_explainer(None))
        self.unlock_note.setObjectName("unlockNote")
        self.unlock_note.setTextFormat(Qt.TextFormat.RichText)
        self.unlock_note.setWordWrap(True)
        self.unlock_note.setMinimumWidth(0)
        self.unlock_note.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay.addWidget(self.unlock_note)

        self.sentiment_note = QLabel(sentiment_line_text(None))
        self.sentiment_note.setObjectName("sentimentNote")
        self.sentiment_note.setWordWrap(True)
        self.sentiment_note.setMinimumWidth(0)
        self.sentiment_note.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay.addWidget(self.sentiment_note)

        contract_row = QHBoxLayout()
        contract_row.setSpacing(8)
        self.contract = QLabel("--")
        self.contract.setObjectName("contractText")
        self.contract.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.contract.setToolTip("Select and copy, or middle-click the table")
        self.contract.setMinimumWidth(0)
        self.contract.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        contract_row.addWidget(self.contract, 1)
        self.copy_btn = QPushButton("COPY")
        self.copy_btn.setObjectName("ghostButton")
        self.copy_btn.setToolTip("Copy the full Base contract")
        self.copy_btn.clicked.connect(self._copy)
        self.swap_btn = QPushButton("COW SWAP")
        self.swap_btn.setObjectName("primaryButton")
        self.swap_btn.setToolTip("Open this token on CoW Swap (Base)")
        self.swap_btn.clicked.connect(self._open)
        contract_row.addWidget(self.copy_btn)
        contract_row.addWidget(self.swap_btn)
        lay.addLayout(contract_row)

        about_title = QLabel("ABOUT - WHAT IT IS / WHAT IT DOES")
        about_title.setObjectName("sectionTitle")
        self.about = QTextBrowser()
        self.about.setObjectName("aboutText")
        self.about.setMinimumHeight(66)
        self.about.setMaximumHeight(88)
        self.about.setOpenExternalLinks(True)
        lay.addWidget(about_title)
        lay.addWidget(self.about)

        chart_head = QHBoxLayout()
        chart_title = QLabel("PRICE STRUCTURE + LIMIT PLAN")
        chart_title.setObjectName("sectionTitle")
        chart_head.addWidget(chart_title)
        chart_head.addStretch(1)
        self.tf_group = QButtonGroup(self)
        self.tf_group.setExclusive(True)
        for i, (label, days) in enumerate(TIMEFRAMES):
            b = QPushButton(label)
            b.setObjectName("tfButton")
            b.setCheckable(True)
            b.setFixedSize(42, 26)
            if i == 2:
                b.setChecked(True)
            b.clicked.connect(lambda checked=False, d=days: self._set_days(d))
            self.tf_group.addButton(b)
            chart_head.addWidget(b)
        lay.addLayout(chart_head)
        self.chart = PriceChart()
        self.chart.copy_requested.connect(self.copy_requested)
        self.chart.setMinimumHeight(250)
        self.chart.setMaximumHeight(265)
        lay.addWidget(self.chart, 1)

        self.plan = BuyPlanCard()
        self.plan.copy_limit_requested.connect(self.copy_text_requested)
        lay.addWidget(self.plan)

        self.stats_title = QLabel("MARKET / RISK SNAPSHOT")
        self.stats_title.setObjectName("sectionTitle")
        lay.addWidget(self.stats_title)
        self.stats_grid = QGridLayout()
        self.stats_grid.setHorizontalSpacing(8)
        self.stats_grid.setVerticalSpacing(5)
        self.metrics = {}
        self._build_stats()
        lay.addLayout(self.stats_grid)

        self.flags = QLabel("")
        self.flags.setObjectName("flagsText")
        self.flags.setWordWrap(True)
        lay.addWidget(self.flags)
        lay.addStretch(1)
        self._set_enabled(False)

    def _build_stats(self):
        keys = (
            ("price", "PRICE"), ("mcap", "MARKET CAP"),
            ("buy", "BUY SCORE"), ("chance", "+20% CHANCE"),
            ("volume", "24H VOLUME"), ("fdv", "FDV"),
            ("circ", "CIRC / TOTAL"), ("rsi", "RSI (14)"),
            ("dd90", "90D DRAWDOWN"), ("ddall", "1Y DRAWDOWN"),
            ("atr", "ATR / DAY"), ("support", "SUPPORT"),
            ("unlock", "UNLOCK RISK"), ("sentiment", "SOCIAL"),
            ("chg24", "24H MOVE"), ("chg30", "30D MOVE"),
            ("chg60", "60D MOVE"), ("risk", "FURTHER-DIP RISK"),
            ("risk_any", "LOWER LOW (14D)"), ("risk_deep", ">5% DIP (14D)"),
        )
        for i, (key, label) in enumerate(keys):
            col = (i % 2) * 2
            row = i // 2
            k = QLabel(label)
            k.setObjectName("statTitle")
            v = QLabel("--")
            v.setObjectName("metricValue")
            v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.stats_grid.addWidget(k, row, col)
            self.stats_grid.addWidget(v, row, col + 1)
            self.metrics[key] = v

    def _set_enabled(self, on):
        self.copy_btn.setEnabled(on)
        self.swap_btn.setEnabled(on)
        self.chart.setEnabled(on)

    def _set_days(self, days):
        self.days = days
        self.chart.set_days(days)

    def _copy(self):
        if self.coin:
            self.copy_requested.emit(self.coin)

    def _open(self):
        if self.coin:
            self.open_requested.emit(self.coin)

    def set_coin(self, c):
        self.coin = c
        if c is None:
            self.name.setText("No token selected")
            self.symbol.setText("Scan the Base market or choose a row")
            self.risk_line.setText("FURTHER-DIP RISK  --")
            self.risk_line.setStyleSheet("")
            self.contract.setText("--")
            self.about.setPlainText("")
            self.verdict.setText("--")
            self.chart.set_coin(None)
            self.plan.set_plan(None, 0, None)
            self.unlock_note.setText(unlock_explainer(None))
            self.unlock_note.setToolTip("")
            self.sentiment_note.setText(sentiment_line_text(None))
            self.sentiment_note.setStyleSheet("")
            self.flags.setText("")
            for value in self.metrics.values():
                value.setText("--")
                value.setStyleSheet("")
            self._set_enabled(False)
            return
        self._set_enabled(True)
        self.name.setText(c.name or c.symbol)
        self.symbol.setText("$%s  /  rank #%s  /  Base" %
                            (c.symbol, c.rank if c.rank else "--"))
        risk = float(getattr(c, "risk", 0) or 0)
        forecast = basecore.further_dip_forecast(
            getattr(c, "closes", []) or [], risk)
        self.risk_line.setText(risk_line_text(c, forecast))
        self.risk_line.setStyleSheet("color:%s;" % risk_color(risk))
        self.risk_line.setToolTip(
            "Further-dip risk score: %.0f/100 (%s). Empirical odds from this "
            "token's history, conditional on drawdown/RSI, horizon %d days: "
            "%.0f%% chance of at least one lower low; %.0f%% chance of a low "
            "at least %.0f%% below today's price. Samples: %d (%s)." %
            (risk, risk_band(risk), forecast["horizon"],
             forecast["any"], forecast["deep"], forecast["depth"] * 100,
             forecast["samples"],
             "reliable" if forecast["reliable"] else "thin sample"))
        self.verdict.setText(c.verdict or "PASS")
        self.verdict.setStyleSheet(
            "color:%s; border:1px solid %s; border-radius:9px; padding:5px 10px;"
            % (verdict_color(c.verdict), verdict_color(c.verdict)))
        self.contract.setText("CONTRACT  " + (c.contract or "not resolved"))
        self.contract.setToolTip(c.contract or "")
        self.about.setPlainText(c.description or
                                "No description cached yet. Refresh the scan to fetch it.")
        self.chart.set_coin(c, self.days)
        plan = basecore.compute_buy_plan(c)
        self.plan.set_plan(plan, c.price, c)
        self.chart.set_plan(plan)
        self.sentiment_note.setText(sentiment_line_text(c))
        self.sentiment_note.setStyleSheet("color:%s;" % sentiment_color(c))
        self.sentiment_note.setToolTip(
            "LunarCrush public topic sentiment. Positive/negative share is "
            "weighted across platforms that actually reported posts; few "
            "posts means low confidence and only a small effect on BUY.")
        m = c.metrics or {}
        self.metrics["price"].setText(fmt_price(c.price))
        self.metrics["mcap"].setText(fmt_money(c.mcap))
        self.metrics["volume"].setText(fmt_money(c.vol24h))
        self.metrics["fdv"].setText(fmt_money(c.fdv))
        circ = c.circ_ratio
        self.metrics["circ"].setText("%.1f%%" % (circ * 100) if circ else "--")
        self.metrics["rsi"].setText("%.1f" % m.get("rsi", 0) if m.get("rsi") is not None else "--")
        self.metrics["dd90"].setText("%.1f%%" % ((m.get("dd90") or 0) * 100))
        self.metrics["ddall"].setText("%.1f%%" % ((m.get("dd_all") or 0) * 100))
        self.metrics["atr"].setText("%.2f%%" % (plan["atr_pct"] if plan else 0))
        self.metrics["support"].setText(
            fmt_price(plan["support"]) if plan and plan.get("support") else "--")
        self.metrics["unlock"].setText(c.unlock_badge or "OK")
        self.metrics["buy"].setText("%.0f / 100" % c.buy_score)
        buy_col = GREEN if c.buy_score >= 65 else (AMBER if c.buy_score >= 45 else RED)
        self.metrics["buy"].setStyleSheet("color:%s; font-weight:700;" % buy_col)
        self.metrics["buy"].setToolTip(
            "Risk-guarded BUY score. Hard-capped when further-dip risk is high.")
        chance = c.rebound_prob
        self.metrics["chance"].setText("%.0f%%" % chance)
        self.metrics["chance"].setStyleSheet(
            "color:%s;" % (GREEN if chance >= 55 else (AMBER if chance >= 40 else RED)))
        s = c.sentiment or {}
        self.metrics["sentiment"].setText(
            ("%s %.0f" % (s.get("label", "?"), float(s.get("score") or 50)))
            if s else "--")
        self.metrics["sentiment"].setStyleSheet(
            "color:%s;" % sentiment_color(c))
        self.metrics["sentiment"].setToolTip(sentiment_line_text(c))
        move = chg24(c)
        self.metrics["chg24"].setText(fmt_pct(move))
        self.metrics["chg24"].setStyleSheet(
            "color:%s;" % (GREEN if move >= 0 else RED))
        for key, pct in (("chg30", c.chg30), ("chg60", c.chg60)):
            self.metrics[key].setText(fmt_pct(pct))
            self.metrics[key].setStyleSheet(
                "color:%s;" % (GREEN if pct >= 0 else RED))
        self.metrics["risk"].setText("%.1f / 100  %s" % (risk, risk_band(risk)))
        self.metrics["risk"].setStyleSheet("color:%s;" % risk_color(risk))
        self.metrics["risk"].setToolTip(
            "Composite further-dip risk: trend, volatility, drawdown age, "
            "unlock pressure and basing evidence. Higher is more dangerous.")
        self.metrics["risk_any"].setText("%.0f%%" % forecast["any"])
        self.metrics["risk_any"].setStyleSheet("color:%s;" % risk_color(risk))
        self.metrics["risk_any"].setToolTip(
            "Empirical chance that this token prints at least one lower low "
            "within %d sessions (conditional on current drawdown/RSI)." %
            forecast["horizon"])
        self.metrics["risk_deep"].setText("%.0f%%" % forecast["deep"])
        self.metrics["risk_deep"].setStyleSheet("color:%s;" % risk_color(risk))
        self.metrics["risk_deep"].setToolTip(
            "Empirical chance of a low at least %.0f%% below today's price "
            "within %d sessions." % (forecast["depth"] * 100,
                                     forecast["horizon"]))
        self.unlock_note.setText(unlock_explainer(c))
        unlock_notes = [f for f in (c.flags or [])
                        if any(k in f.upper() for k in
                               ("UNLOCK", "SUPPLY", "VEST", "LOCK"))]
        self.unlock_note.setToolTip(
            "\n".join(unlock_notes) if unlock_notes
            else "No unlock warnings stored for this token.")
        flags = list(c.flags or [])
        self.flags.setText(("  /  ".join(flags)) if flags else "No red flags reported.")

    def set_icon(self, path):
        pix = QPixmap(path)
        if pix.isNull():
            return
        self.icon.setPixmap(pix.scaled(52, 52, Qt.AspectRatioMode.KeepAspectRatio,
                                       Qt.TransformationMode.SmoothTransformation))


class MainWindow(QMainWindow):
    def __init__(self, demo=False, auto_scan=True, parent=None):
        super().__init__(parent)
        self.demo = demo
        self.all_coins = []
        self.current = None
        self.worker = None
        self.icon_cache = IconCache(self)
        self.icon_cache.ready.connect(self.on_icon_ready)
        self.setWindowTitle(APP_NAME + "  /  Base desktop")
        self.setMinimumSize(1120, 720)
        self.resize(1480, 940)
        self._build()
        self._restore_window()
        if demo:
            QTimer.singleShot(80, self.load_demo)
        elif auto_scan:
            QTimer.singleShot(220, self.start_scan)

    def _build(self):
        root = QWidget()
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(18, 14, 18, 12)
        outer.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(12)
        header.addWidget(BaseLogo())
        titles = QVBoxLayout()
        titles.setSpacing(1)
        title = QLabel(APP_NAME)
        title.setObjectName("brandTitle")
        sub = QLabel("BASE CHAIN  /  DIP INTELLIGENCE  /  LIMIT-BUY STUDIO")
        sub.setObjectName("brandSub")
        titles.addWidget(title)
        titles.addWidget(sub)
        header.addLayout(titles)
        header.addStretch(1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search symbol, name or 0x contract...")
        self.search.setObjectName("searchBox")
        self.search.setFixedWidth(285)
        self.search.textChanged.connect(self.rebuild_table)
        header.addWidget(self.search)
        self.sort = QComboBox()
        self.sort.addItems(["Best buy", "Best dip", "Rebound",
                            "Low risk", "Quality", "Social",
                            "Market cap", "24h move"])
        self.sort.setFixedWidth(134)
        self.sort.setToolTip(
            "Best buy = quality + +20% odds + setup, hard-capped by further-dip "
            "risk. Social sorts by LunarCrush sentiment score.")
        self.sort.currentTextChanged.connect(self.rebuild_table)
        header.addWidget(self.sort)
        self.scan_btn = QPushButton("REFRESH")
        self.scan_btn.setObjectName("primaryButton")
        self.scan_btn.clicked.connect(self.start_scan)
        header.addWidget(self.scan_btn)
        outer.addLayout(header)

        stats = QHBoxLayout()
        stats.setSpacing(10)
        self.stat_tokens = StatCard("BASE CANDIDATES", "--", "after quality gates")
        self.stat_best = StatCard("TOP BUY", "--", "risk-guarded buy score")
        self.stat_quality = StatCard("AVG QUALITY", "--", "anti-shitcoin score")
        self.stat_db = StatCard("HISTORY DB", "--", "shared with terminal app")
        for w in (self.stat_tokens, self.stat_best, self.stat_quality, self.stat_db):
            stats.addWidget(w)
        outer.addLayout(stats)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        left = QFrame()
        left.setObjectName("panel")
        left.setMinimumWidth(600)
        ll = QVBoxLayout(left)
        ll.setContentsMargins(12, 12, 12, 10)
        ll.setSpacing(8)
        lhead = QHBoxLayout()
        ltitle = QLabel("BASE OPPORTUNITIES")
        ltitle.setObjectName("sectionTitle")
        self.count_label = QLabel("0 tokens")
        self.count_label.setObjectName("muted")
        lhead.addWidget(ltitle)
        lhead.addStretch(1)
        lhead.addWidget(self.count_label)
        ll.addLayout(lhead)
        self.table = CoinTable()
        self.table.copy_requested.connect(self.copy_contract)
        self.table.open_requested.connect(self.open_cowswap)
        self.table.coin_selected.connect(self.select_coin)
        ll.addWidget(self.table, 1)
        hint = QLabel("DOUBLE-CLICK ROW = COW SWAP  /  MIDDLE-CLICK = COPY CONTRACT")
        hint.setObjectName("hint")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ll.addWidget(hint)
        split.addWidget(left)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("detailScroll")
        self.scroll.setWidgetResizable(True)
        self.detail = DetailPanel()
        self.detail.copy_requested.connect(self.copy_contract)
        self.detail.open_requested.connect(self.open_cowswap)
        self.detail.copy_text_requested.connect(self.copy_text)
        self.scroll.setWidget(self.detail)
        split.addWidget(self.scroll)
        split.setStretchFactor(0, 4)
        split.setStretchFactor(1, 6)
        split.setSizes([640, 810])
        outer.addWidget(split, 1)

        status_row = QHBoxLayout()
        self.status = QLabel("Ready. Scanning Base...")
        self.status.setObjectName("statusText")
        self.wait_banner = QLabel("")
        self.wait_banner.setObjectName("waitBanner")
        self.wait_banner.setWordWrap(True)
        self.wait_banner.hide()
        outer.addWidget(self.wait_banner)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedWidth(190)
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.db_label = QLabel("")
        self.db_label.setObjectName("muted")
        status_row.addWidget(self.status, 1)
        status_row.addWidget(self.db_label)
        status_row.addWidget(self.progress)
        outer.addLayout(status_row)

        self.statusBar().setSizeGripEnabled(False)

    def _restore_window(self):
        s = QSettings("BasedTrader", "BasedTraderGUI")
        geo = s.value("geometry")
        if geo:
            self.restoreGeometry(geo)

    def closeEvent(self, event):
        s = QSettings("BasedTrader", "BasedTraderGUI")
        s.setValue("geometry", self.saveGeometry())
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            if not self.worker.wait(2500):
                # Network waits can outlive the UI.  The process is exiting, so
                # terminate the worker rather than destroying a running QThread.
                self.worker.terminate()
                self.worker.wait(1000)
        self.icon_cache.wait_for_icons(800)
        self.icon_cache.shutdown(500)
        event.accept()

    def load_demo(self):
        self.status.setText("Loading demo market...")
        coins = basecore.build_demo_universe()
        self.on_scan_done(coins)
        self.status.setText("Demo market loaded. REFRESH starts a live Base scan.")

    def start_scan(self):
        if self.worker and self.worker.isRunning():
            return
        self.scan_btn.setEnabled(False)
        self.wait_banner.hide()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.show()
        self.status.setText("Scanning Base — fetching live market and chart data...")
        self.worker = ScanWorker(demo=False, parent=self)
        self.worker.progress.connect(self.on_progress)
        self.worker.wait_update.connect(self.on_wait)
        self.worker.done.connect(self.on_scan_done)
        self.worker.failed.connect(self.on_scan_failed)
        self.worker.finished.connect(self.on_scan_finished)
        self.worker.start()

    def on_scan_finished(self):
        old = self.worker
        self.worker = None
        if old is not None:
            old.deleteLater()

    def on_progress(self, msg):
        self.wait_banner.hide()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.status.setText(msg)

    def on_wait(self, msg, seconds_left):
        """Show an explicit, live countdown while the data source is busy."""
        self.wait_banner.setText(
            "WAITING FOR DATA SOURCE  /  %s" % msg)
        self.wait_banner.setToolTip(
            "The GUI fetches live market and chart data just like the terminal. "
            "It is retrying automatically; no action is needed.")
        self.wait_banner.show()
        self.status.setText(msg)
        self.progress.show()
        if seconds_left > 0:
            self.progress.setRange(0, seconds_left)
            self.progress.setValue(seconds_left)
            self.progress.setFormat("%ds" % seconds_left)
            self.progress.setTextVisible(True)
        else:
            self.progress.setRange(0, 0)
            self.progress.setTextVisible(False)

    def _reset_scan_status(self):
        self.wait_banner.hide()
        self.progress.hide()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFormat("%p%")

    def on_scan_failed(self, msg):
        self._reset_scan_status()
        self.scan_btn.setEnabled(True)
        self.status.setText("Scan failed: " + msg)
        QMessageBox.warning(self, "Based Trader", "Base scan failed:\n\n" + msg)

    def on_scan_done(self, coins):
        self._reset_scan_status()
        self.scan_btn.setEnabled(True)
        self.all_coins = [c for c in (coins or []) if c.verdict != "EXCLUDED"]
        if not self.all_coins:
            self.status.setText("No qualifying Base tokens found in this pass.")
        else:
            self.status.setText(
                "Scan complete  /  %d qualifying token(s)  /  data saved in shared DB."
                % len(self.all_coins))
        self.rebuild_table()
        self.update_summary()
        self.refresh_icons()

    def update_summary(self):
        valid = self.all_coins
        self.stat_tokens.set(str(len(valid)), "after quality gates")
        if valid:
            best = max(valid, key=lambda c: c.buy_score)
            self.stat_best.set(best.symbol, "BUY %.0f / %.0f%% +20%%" %
                               (best.buy_score, best.rebound_prob))
            avg = statistics.mean([c.quality for c in valid])
            self.stat_quality.set("%.0f" % avg, "0-100 anti-shitcoin")
        else:
            self.stat_best.set("--", "")
            self.stat_quality.set("--", "")
        try:
            h = basecore.db_health()
            self.stat_db.set("%d series" % h.get("coins", 0),
                             "%s days stored" % format(h.get("days", 0), ","))
            self.db_label.setText("DB: %s  /  %s" %
                                  (h.get("integrity", "?"), basecore._db_path()))
        except Exception:
            self.stat_db.set("--", "")
        self.count_label.setText("%d tokens" % len(self.table.coins))

    def rebuild_table(self):
        q = (self.search.text() or "").strip().lower()
        coins = list(self.all_coins)
        if q:
            coins = [c for c in coins
                     if q in (c.symbol or "").lower()
                     or q in (c.name or "").lower()
                     or q in (c.contract or "").lower()]
        mode = self.sort.currentText()
        if mode == "Market cap":
            coins.sort(key=lambda c: c.mcap, reverse=True)
        elif mode == "Quality":
            coins.sort(key=lambda c: c.quality, reverse=True)
        elif mode == "24h move":
            coins.sort(key=lambda c: chg24(c), reverse=True)
        elif mode == "Best dip":
            coins.sort(key=lambda c: c.dip_score, reverse=True)
        elif mode == "Rebound":
            coins.sort(key=lambda c: c.rebound_prob, reverse=True)
        elif mode == "Social":
            coins.sort(key=lambda c: float((c.sentiment or {}).get("score") or 50),
                       reverse=True)
        elif mode == "Low risk":
            coins.sort(key=lambda c: c.risk)
        else:
            coins.sort(key=basecore.opportunity_score, reverse=True)
        self.table.set_coins(coins)
        self.count_label.setText("%d tokens" % len(coins))

    def select_coin(self, c):
        self.current = c
        self.detail.set_coin(c)
        if c:
            key = token_key(c)
            pix = self.table._icons.get(key)
            if pix:
                self.detail.icon.setPixmap(
                    pix.scaled(52, 52, Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation))

    def refresh_icons(self):
        for c in self.all_coins:
            self.icon_cache.request(c)
        if self.current:
            self.icon_cache.request(self.current)

    def on_icon_ready(self, key, path):
        pix = QPixmap(path)
        if pix.isNull():
            return
        self.table.set_icon(key, pix)
        if self.current and token_key(self.current) == key:
            self.detail.set_icon(path)
        # The worker only knows the file path; persist metadata lazily.
        for c in self.all_coins:
            if token_key(c) == key:
                basecore.icon_record(c.contract, c.cg_id,
                                     getattr(c, "image_url", ""), path)
                break

    def copy_contract(self, c):
        if c is None:
            return
        if not c.contract:
            self.status.setText("No contract resolved for %s yet." % c.symbol)
            return
        QApplication.clipboard().setText(c.contract)
        self.status.setText("COPIED  %s  ->  %s" % (c.symbol, c.contract))
        QTimer.singleShot(3500, lambda: self.status.setText("Ready."))

    def copy_text(self, text):
        QApplication.clipboard().setText(text)
        self.status.setText("Copied  " + text)
        QTimer.singleShot(3000, lambda: self.status.setText("Ready."))

    def open_cowswap(self, c):
        if c is None:
            return
        contract = c.contract
        if not contract and c.cg_id:
            contract = basecore.resolve_contract(c.cg_id)
        if not contract:
            self.status.setText("No Base contract resolved for %s." % c.symbol)
            return
        url = basecore.COWSWAP_TOKEN_URL.format(contract=contract)
        QDesktopServices.openUrl(QUrl(url))
        self.status.setText("Opened CoW Swap for %s." % c.symbol)


def make_app_pixmap(size=128):
    scale = size / 128.0
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    g = QLinearGradient(0, 0, size, size)
    g.setColorAt(0.0, QColor("#2d73ff"))
    g.setColorAt(1.0, QColor(BLUE))
    p.setBrush(g)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(QRectF(8 * scale, 8 * scale, 112 * scale, 112 * scale),
                      25 * scale, 25 * scale)
    p.setPen(QColor("white"))
    f = QFont("DejaVu Sans", max(8, int(64 * scale)), QFont.Weight.Bold)
    p.setFont(f)
    p.drawText(QRectF(8 * scale, 4 * scale, 112 * scale, 120 * scale),
               Qt.AlignmentFlag.AlignCenter, "b")
    p.end()
    return pix


def make_app_icon():
    return QIcon(make_app_pixmap(128))


def apply_theme(app):
    app.setStyle("Fusion")
    app.setStyleSheet("""
* { font-family: "DejaVu Sans", "Inter", sans-serif; }
QMainWindow, QWidget { background: #080b12; color: #e7eef9; }
QFrame#panel, QFrame#detailPanel { background: #0d1420; border: 1px solid #1d2a3e; border-radius: 12px; }
QFrame#statCard { background: #0e1725; border: 1px solid #1d2a3e; border-radius: 10px; }
QLabel#brandTitle { font-size: 22px; font-weight: 700; letter-spacing: 0.5px; color: #f4f8ff; }
QLabel#brandSub { font-size: 9px; font-weight: 600; letter-spacing: 1.4px; color: #4f8cff; }
QLabel#statTitle { font-size: 9px; font-weight: 600; letter-spacing: 0.7px; color: #8fa1bc; }
QLabel#statValue { font-size: 20px; font-weight: 700; color: #f4f8ff; }
QLabel#statSub { font-size: 9px; color: #7f8da6; }
QLabel#sectionTitle { font-size: 10px; font-weight: 700; letter-spacing: 1.1px; color: #8da4c6; }
QLabel#detailName { font-size: 24px; font-weight: 700; color: #f4f8ff; }
QLabel#muted { color: #8494ad; font-size: 11px; }
QLabel#contractText { color: #9bb4d8; font-family: "DejaVu Sans Mono", monospace; font-size: 10px; }
QLabel#hint { color: #4f8cff; font-size: 9px; letter-spacing: 0.8px; font-weight: 600; padding: 3px; }
QLabel#statusText { color: #9bb4d8; font-size: 11px; }
QLabel#metricValue { color: #e7eef9; font-size: 12px; font-weight: 600; }
QLabel#unlockNote { color: #b9c9df; font-size: 11px; }
QLabel#sentimentNote { color: #7f8da6; font-size: 11px; font-weight: 600;
                       padding: 5px 8px; background: #0b1320;
                       border: 1px solid #1d2a3e; border-radius: 8px; }
QLabel#waitBanner { color: #ffd58a; background: #2a210e; border: 1px solid #6b4d19; border-radius: 7px; padding: 6px 10px; font-size: 11px; font-weight: 600; }
QLabel#flagsText { color: #ffbd59; font-size: 10px; }
QLabel#confidencePill { color: #36d399; border: 1px solid #36d399; border-radius: 9px; padding: 4px 9px; font-size: 9px; font-weight: 700; }
QLabel#limitHero { color: #ffbd59; font-size: 32px; font-weight: 700; }
QLabel#ladderValue { color: #f4f8ff; font-size: 15px; font-weight: 700; }
QLabel#planValue { color: #f4f8ff; font-size: 11px; font-weight: 600; }
QLabel#thesis { color: #b9c9df; font-size: 10px; line-height: 1.5; }
QLabel#warningText { color: #ffbd59; font-size: 10px; }
QLabel#verdictPill { font-size: 10px; font-weight: 700; letter-spacing: 0.6px; }
QLabel#riskLine { font-size: 11px; font-weight: 700; letter-spacing: 0.2px; color: #ffbd59; }
QFrame#planCard { background: #101a28; border: 1px solid #6b4d19; border-radius: 12px; }
QFrame#ladderCell { background: #0b1320; border: 1px solid #1d2a3e; border-radius: 7px; }
QTextBrowser#aboutText { background: transparent; border: none; color: #a9bbd3; font-size: 11px; }
QLineEdit#searchBox { background: #0e1725; border: 1px solid #22324a; border-radius: 8px; padding: 7px 10px; color: #e7eef9; selection-background-color: #0052ff; }
QComboBox { background: #0e1725; border: 1px solid #22324a; border-radius: 8px; padding: 6px 9px; color: #cfe0f7; }
QComboBox QAbstractItemView { background: #111b2b; color: #e7eef9; selection-background-color: #0052ff; }
QPushButton#primaryButton { background: #0052ff; color: white; border: 1px solid #2d73ff; border-radius: 8px; padding: 8px 14px; font-size: 10px; font-weight: 700; letter-spacing: 0.6px; }
QPushButton#primaryButton:hover { background: #2d73ff; }
QPushButton#primaryButton:disabled { background: #172338; color: #607089; border-color: #1d2a3e; }
QPushButton#ghostButton { background: transparent; color: #9bb4d8; border: 1px solid #263852; border-radius: 7px; padding: 7px 10px; font-size: 9px; font-weight: 600; }
QPushButton#ghostButton:hover { border-color: #4f8cff; color: #dceaff; }
QPushButton#tfButton { background: transparent; color: #7f8da6; border: 1px solid transparent; border-radius: 5px; font-size: 9px; font-weight: 700; }
QPushButton#tfButton:hover { color: #dceaff; }
QPushButton#tfButton:checked { background: #11233d; color: #4f8cff; border-color: #244c7d; }
QTableWidget { background: transparent; border: none; color: #e7eef9; selection-background-color: #112847; selection-color: #ffffff; font-size: 12px; }
QTableWidget::item { padding: 3px 4px; border-bottom: 1px solid #101a28; }
QHeaderView::section { background: transparent; color: #62738d; border: none; border-bottom: 1px solid #1d2a3e; font-size: 9px; font-weight: 700; letter-spacing: 1px; padding: 8px 5px; }
QScrollArea#detailScroll { border: none; background: transparent; }
QScrollBar:vertical { background: #0a101a; width: 9px; margin: 2px; }
QScrollBar::handle:vertical { background: #22324a; min-height: 30px; border-radius: 4px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QProgressBar { background: #101a28; border: none; border-radius: 4px; }
QProgressBar::chunk { background: #0052ff; border-radius: 4px; }
QStatusBar { background: #080b12; color: #62738d; border-top: 1px solid #101a28; }
""")


def main(argv=None):
    parser = argparse.ArgumentParser(description=APP_NAME + " desktop")
    parser.add_argument("--demo", action="store_true", help="use fictional demo data")
    parser.add_argument("--no-scan", action="store_true", help="open without scanning")
    parser.add_argument("--screenshot", metavar="PATH", help="save a screenshot and quit")
    args = parser.parse_args(argv)

    app = QApplication(sys.argv if argv is None else [sys.argv[0]] + list(argv))
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setWindowIcon(make_app_icon())
    apply_theme(app)
    win = MainWindow(demo=args.demo,
                     auto_scan=not args.demo and not args.no_scan)
    if args.screenshot:
        win.resize(1480, 940)
    win.show()
    if args.screenshot:
        path = os.path.abspath(args.screenshot)

        def snap():
            QApplication.processEvents()
            win.grab().save(path, "PNG")
            print("screenshot:", path)
            app.quit()

        QTimer.singleShot(1400 if args.demo else 900, snap)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
