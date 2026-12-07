#!/usr/bin/env python3
"""Capture specific screens from basedtrader.py --demo and print them."""
import os, pty, select, sys, time, struct, fcntl, termios, signal, re

COLS, ROWS = 130, 40

def run(keys, label):
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.environ["LANG"] = "en_US.UTF-8"
        os.chdir(os.path.dirname(os.path.abspath(__file__)))
        os.execvp(sys.executable, [sys.executable, "basedtrader.py", "--demo"])
        os._exit(1)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
    buf = b""
    ki = 0
    start = last = time.time()
    while time.time() - start < 60:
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
        elif ki < len(keys) and time.time() - last > 1.0:
            os.write(fd, keys[ki]); ki += 1; last = time.time()
        elif ki >= len(keys) and time.time() - last > 1.5:
            break
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    text = buf.decode("utf-8", errors="replace")
    # keep only after last clear-screen
    idx = text.rfind("\x1b[2J")
    if idx == -1:
        idx = text.rfind("\x1b[H")
    text = text[idx if idx > 0 else 0:]
    clean = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", text)
    clean = re.sub(r"\x1b[()][A-Z0-9]", "", clean)
    clean = re.sub(r"[=\>\<]", "", clean)
    lines = [l.rstrip() for l in clean.split("\n")]
    lines = [l for l in lines if l.strip()]
    print("=" * 100)
    print(label)
    print("=" * 100)
    for l in lines[:ROWS]:
        print(l[:130])
    print()

if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which in ("all", "main"):
        run([], "MAIN SCREEN (demo)")
    if which in ("all", "detail"):
        run([b"d"], "DETAIL SCREEN")
    if which in ("all", "chart"):
        run([b"c"], "CHART SCREEN 1M")
    if which in ("all", "chart1y"):
        run([b"c", b"4"], "CHART SCREEN 1Y")
