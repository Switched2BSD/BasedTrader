#!/usr/bin/env python3
"""Headless TUI smoke test + screen capture for basedtrader.py."""
import os
import pty
import re
import select
import signal
import struct
import sys
import termios
import fcntl
import time

ROWS, COLS = 40, 130


def _spawn(args):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
    pid = os.fork()
    if pid == 0:
        os.close(master)
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
        os.dup2(slave, 0)
        os.dup2(slave, 1)
        os.dup2(slave, 2)
        if slave > 2:
            os.close(slave)
        os.environ["TERM"] = "xterm-256color"
        os.environ["LANG"] = "en_US.UTF-8"
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
        os.execvp(sys.executable, [sys.executable, "basedtrader.py"] + args)
        os._exit(1)
    os.close(slave)
    return pid, master


def render_ansi(text):
    """Tiny VT renderer for the subset of sequences curses emits."""
    grid = {}
    row, col = 0, 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\x1b":
            m = re.match(r"\x1b\[(\d*);(\d*)H", text[i:])
            if m:
                row = int(m.group(1) or 1) - 1
                col = int(m.group(2) or 1) - 1
                i += m.end()
                continue
            m = re.match(r"\x1b\[(\d*)G", text[i:])
            if m:
                col = max(0, int(m.group(1) or 1) - 1)
                i += m.end()
                continue
            m = re.match(r"\x1b\[(\d*)d", text[i:])
            if m:
                row = max(0, int(m.group(1) or 1) - 1)
                i += m.end()
                continue
            m = re.match(r"\x1b\[(\d*)X", text[i:])
            if m:
                k = int(m.group(1) or 1)
                r_ = grid.setdefault(row, [" "] * COLS)
                for cc in range(col, min(COLS, col + k)):
                    r_[cc] = " "
                i += m.end()
                continue
            m = re.match(r"\x1b\[(\d+)K", text[i:])
            if m:
                k = int(m.group(1))
                if k == 0 or k == "":
                    r_ = grid.setdefault(row, [" "] * COLS)
                    for cc in range(col, COLS):
                        r_[cc] = " "
                i += m.end()
                continue
            if text[i:].startswith("\x1b[2J"):
                grid = {}
                row = col = 0
                i += 4
                continue
            m = re.match(r"\x1b\[[0-9;?]*[a-zA-Z]", text[i:])
            if m:
                i += m.end()
                continue
            m = re.match(r"\x1b[()][A-Z0-9]", text[i:])
            if m:
                i += m.end()
                continue
            i += 1
            continue
        if ch == "\r":
            col = 0
        elif ch == "\n":
            row += 1
        elif ch == "\t":
            col = min(COLS - 1, (col // 8 + 1) * 8)
        elif ch >= " ":
            r_ = grid.setdefault(row, [" "] * COLS)
            if 0 <= col < COLS:
                r_[col] = ch
            col += 1
            if col >= COLS:
                col = 0
                row += 1
        i += 1
    out = []
    for r in range(ROWS):
        line = "".join(grid.get(r, [" "] * COLS)).rstrip()
        out.append(line)
    # trim trailing blank lines
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def run_cmd(args, label=None, show=True):
    pid, fd = _spawn(args)
    buf = b""
    start = last = time.time()
    while time.time() - start < 30:
        r, _, _ = select.select([fd], [], [], 0.3)
        if r:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            last = time.time()
        elif time.time() - last > 1.0:
            break
    try:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass
    if not show:
        return buf.decode("utf-8", errors="replace")
    text = buf.decode("utf-8", errors="replace")
    if label:
        print("=" * 100)
        print(label)
        print("=" * 100)
    print(render_ansi(text))
    return text


def main():
    keys = [b"j", b"j", b"k", b"d", b"j", b"j", b"q", b"c",
            b"\x1b[D", b"\x1b[C", b"1", b"4", b"s", b"r", b"q", b"h", b"q", b"q"]
    pid, fd = _spawn(["--demo"])
    buf = b""
    ki = 0
    start = last = time.time()
    while time.time() - start < 90:
        r, _, _ = select.select([fd], [], [], 0.3)
        if r:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            last = time.time()
        elif ki < len(keys) and time.time() - last > 1.2:
            os.write(fd, keys[ki])
            ki += 1
            last = time.time()
        elif ki >= len(keys) and time.time() - last > 2.0:
            break
    try:
        os.kill(pid, signal.SIGTERM)
        os.waitpid(pid, 0)
    except (ProcessLookupError, ChildProcessError):
        pass

    text = buf.decode("utf-8", errors="replace")
    clean = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", text)
    clean = re.sub(r"\x1b[()][A-Z0-9]", "", clean)
    checks = {
        "banner": "BASED" in clean and "Chris T." in clean,
        "table header": "SYMBOL" in clean and "VERDICT" in clean,
        "demo data": "BASEDIP" in clean,
        "detail screen": "DEEP REPORT" in clean,
        "description first": "ABOUT — WHAT IT IS" in clean,
        "chart screen": "TERMINAL CHART" in clean,
        "timeframes": "1Y" in clean and "3M" in clean,
        "help screen": "HOW THE DEEP STUDY WORKS" in clean,
        "cowswap footer": "COWSWAP" in clean.upper(),
        "no old dex leftovers": "JUP.AG" not in clean.lower(),
        "no traceback": "Traceback" not in clean,
    }
    fails = 0
    for name, ok in checks.items():
        print(("  [OK]   " if ok else "  [FAIL] ") + name)
        if not ok:
            fails += 1
    if fails:
        print("--- tail ---")
        print(clean[-2500:])
        return 1
    print("TUI SMOKE TEST PASSED (%d keys sent)" % len(keys))
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--rawsave":
        # save raw pty output of a dump screen for offline inspection
        which = sys.argv[2] if len(sys.argv) > 2 else "main"
        args = {"main": ["--demo", "--dump=main"],
                "detail": ["--demo", "--dump=detail"],
                "chart": ["--demo", "--dump=chart"],
                "help": ["--demo", "--dump=help"]}[which]
        text = run_cmd(args, show=False)
        with open("tui_raw_%s.txt" % which, "w") as f:
            f.write(text)
        print("saved tui_raw_%s.txt (%d bytes)" % (which, len(text)))
        sys.exit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "--screens":
        which = sys.argv[2] if len(sys.argv) > 2 else "all"
        if which in ("all", "main"):
            run_cmd(["--demo", "--dump=main"], "MAIN SCREEN (demo)")
        if which in ("all", "detail"):
            run_cmd(["--demo", "--dump=detail"], "DETAIL SCREEN")
        if which in ("all", "chart"):
            run_cmd(["--demo", "--dump=chart"], "CHART SCREEN 1M")
        if which in ("all", "chart1y"):
            run_cmd(["--demo", "--dump=chart1y"], "CHART SCREEN 1Y")
        if which in ("all", "help"):
            run_cmd(["--demo", "--dump=help"], "HELP SCREEN")
        sys.exit(0)
    sys.exit(main())
