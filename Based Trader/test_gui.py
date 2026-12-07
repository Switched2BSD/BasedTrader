#!/usr/bin/env python3
"""Headless checks for the Qt cockpit, icon cache and buy planner."""

import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

import basecore
import basedtrader_gui as gui


def check_planner():
    coins = basecore.build_demo_universe()
    assert len(coins) == 8, len(coins)
    for c in coins:
        plan = basecore.compute_buy_plan(c)
        assert plan, c.symbol
        assert 0 < plan["stop"] < plan["patient"] <= plan["limit"] < c.price, (c.symbol, plan)
        assert plan["limit"] < plan["fast"] < c.price, (c.symbol, plan)
        assert plan["target"] > plan["limit"], (c.symbol, plan)
        assert 0 <= plan["confidence"] <= 100, (c.symbol, plan)
        assert plan["rr"] > 0, (c.symbol, plan)
    print("  [OK]   buy planner invariants on 8 demo regimes")


def check_icons():
    old = basecore.CACHE_DIR
    with tempfile.TemporaryDirectory() as td:
        basecore.CACHE_DIR = td
        try:
            path = basecore.icon_path("0xAbC123", "test-coin")
            assert path.startswith(td), path
            assert path.endswith(".png"), path
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n")
            assert basecore.icon_record("0xAbC123", "test-coin",
                                        "https://example.invalid/i.png", path)
            hit = basecore.icon_lookup("0xabc123", "test-coin")
            assert hit and hit["path"] == path, hit
            assert basecore.icon_stats() == 1
        finally:
            basecore.CACHE_DIR = old
    print("  [OK]   icon path + SQLite metadata round-trip")


def check_wait_banner(app):
    win = gui.MainWindow(demo=True, auto_scan=False)
    win.resize(1120, 720)
    win.show()
    win.load_demo()
    app.processEvents()

    win.on_wait("Rate limited by the data source (429) — chart "
                "(attempt 1/∞) — waiting 7s…", 7)
    app.processEvents()
    assert win.wait_banner.isVisible(), "rate-limit banner hidden"
    assert "429" in win.wait_banner.text()
    assert "7s" in win.wait_banner.text()
    assert win.progress.isVisible() and win.progress.value() == 7

    win.on_progress("Studying BEAM...")
    app.processEvents()
    assert not win.wait_banner.isVisible(), "banner did not clear on progress"
    win.close()
    app.processEvents()

    # The worker must install basecore's wait hook and forward its countdown.
    previous = basecore.WAIT_CALLBACK
    real_scan = basecore.run_scan
    seen = []

    def fake_scan(progress=None, max_candidates=60):
        if progress:
            progress("fake scan")
        if basecore.WAIT_CALLBACK:
            basecore.WAIT_CALLBACK(
                "Rate limited by the data source (429) — chart "
                "(attempt 1/∞) — waiting 3s…", 3)
        return basecore.build_demo_universe()

    basecore.run_scan = fake_scan
    worker = gui.ScanWorker(demo=False)
    worker.wait_update.connect(lambda msg, secs: seen.append((msg, secs)))
    try:
        worker.start()
        assert worker.wait(3000), "fake scan worker did not finish"
        app.processEvents()
    finally:
        basecore.run_scan = real_scan
        basecore.WAIT_CALLBACK = previous
        worker.deleteLater()
    assert seen and seen[0][1] == 3, seen
    print("  [OK]   rate-limit banner + live countdown + worker wait hook")


def check_gui(app):
    win = gui.MainWindow(demo=True, auto_scan=False)
    win.resize(1480, 940)
    win.show()
    win.load_demo()
    app.processEvents()

    assert len(win.all_coins) == 6, len(win.all_coins)
    assert win.table.rowCount() == 6, win.table.rowCount()
    assert win.table.coins, "table empty"
    assert win.sort.currentText() == "Best buy"
    scores = [basecore.opportunity_score(c) for c in win.table.coins]
    assert scores == sorted(scores, reverse=True), scores
    assert win.table.iconSize().width() >= 44
    assert win.table.verticalHeader().defaultSectionSize() >= 56
    assert win.table.columnWidth(4) >= 40
    first = win.table.coins[0]
    assert first.verdict != "EXCLUDED"
    win.table.selectRow(0)
    app.processEvents()
    assert win.detail.coin is first
    assert win.detail.chart.values, "chart has no values"
    assert win.detail.plan.plan, "plan card empty"
    assert win.detail.plan.plan["limit"] < first.price
    assert win.detail.risk_line.text().startswith("FURTHER-DIP RISK")
    assert "LOWER LOW" in win.detail.risk_line.text()
    assert win.detail.metrics["risk"].text().strip() != "--"
    assert win.detail.metrics["risk_any"].text().endswith("%")
    assert win.detail.metrics["buy"].text().strip() != "--"
    assert win.detail.metrics["chance"].text().endswith("%")
    assert "SOCIAL SENTIMENT" in win.detail.sentiment_note.text()
    assert win.table.item(0, 5).text().strip() != ""
    assert win.table.item(0, 8).text().strip() != ""

    rect = win.table.visualItemRect(win.table.item(0, 1))
    QTest.mouseClick(win.table.viewport(), Qt.MouseButton.MiddleButton,
                     Qt.KeyboardModifier.NoModifier, rect.center())
    app.processEvents()
    assert QApplication.clipboard().text() == first.contract, (
        QApplication.clipboard().text(), first.contract)
    print("  [OK]   table selection, chart, plan and table middle-click copy")

    opened = []
    win.table.open_requested.disconnect()
    win.table.open_requested.connect(opened.append)
    rect = win.table.visualItemRect(win.table.item(0, 1))
    QTest.mouseDClick(win.table.viewport(), Qt.MouseButton.LeftButton,
                      Qt.KeyboardModifier.NoModifier, rect.center())
    app.processEvents()
    assert opened == [first], opened
    print("  [OK]   table double-click opens CoW Swap for the row")

    QApplication.clipboard().clear()
    QTest.mouseClick(win.detail.chart, Qt.MouseButton.MiddleButton,
                     Qt.KeyboardModifier.NoModifier, win.detail.chart.rect().center())
    app.processEvents()
    assert QApplication.clipboard().text() == first.contract
    print("  [OK]   chart middle-click copy")

    win.detail.chart.set_days(7)
    assert len(win.detail.chart.values) == 7
    win.detail.chart.set_days(365)
    assert len(win.detail.chart.values) == min(365, len(first.closes))
    print("  [OK]   chart timeframe switching")

    win.sort.setCurrentText("Low risk")
    app.processEvents()
    risks = [c.risk for c in win.table.coins]
    assert risks == sorted(risks), risks
    win.sort.setCurrentText("Terminal rank")
    app.processEvents()
    print("  [OK]   terminal ranking + low-risk sort")

    win.resize(1120, 720)
    app.processEvents()
    assert win.scroll.horizontalScrollBar().maximum() == 0, (
        "unexpected horizontal scroll at 1120px")
    print("  [OK]   narrow layout has no horizontal scroll")

    win.close()
    app.processEvents()
    print("  [OK]   window closes cleanly")


def main():
    check_planner()
    check_icons()
    app = QApplication.instance() or QApplication([])
    check_wait_banner(app)
    check_gui(app)
    print("GUI TEST PASSED")


if __name__ == "__main__":
    main()
