# BASED TRADER - Linux dependencies

BASED TRADER has two front ends:

- **Terminal app** (basedtrader.py): Python 3 standard library only.
- **Desktop app** (basedtrader_gui.py): Python 3 + PyQt6 / Qt 6.

The desktop app deliberately uses a custom QPainter chart. It does **not**
need QtCharts or QtSvg.

Tested with Python 3.11-3.13 and PyQt6 6.9 / Qt 6.8. The pip wheels bundle
their own Qt libraries, so the PyQt6 package is the only hard dependency on
most systems.

## Quick check

~~~bash
cd "/home/chris/Apps/Based Trader"
python3 -c "from PyQt6.QtWidgets import QApplication; print('PyQt6 OK')"
./run_gui.sh
~~~

If the import fails, install PyQt6 with your distribution package or in a
virtual environment (pip fallback below).

## Debian / Devuan / Ubuntu / Mint

### Distribution packages (recommended)

~~~bash
sudo apt update
sudo apt install python3 python3-venv python3-pip \
  python3-pyqt6 \
  libqt6gui6 libqt6widgets6 libqt6network6 \
  libxcb-cursor0 libxkbcommon-x11-0 libegl1 libgl1 \
  libfontconfig1 libdbus-1-3 \
  fonts-dejavu-core ca-certificates sqlite3
~~~

If python3-pyqt6 is unavailable on an older release, use the pip fallback.

### Pip fallback

~~~bash
sudo apt install python3 python3-venv python3-pip \
  libxcb-cursor0 libxkbcommon-x11-0 libegl1 libgl1 \
  libfontconfig1 libdbus-1-3 fonts-dejavu-core
cd "/home/chris/Apps/Based Trader"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-gui.txt
./run_gui.sh
~~~

## Fedora

### Distribution packages

~~~bash
sudo dnf install python3 python3-pip python3-virtualenv \
  python3-pyqt6 \
  qt6-qtbase-gui \
  xcb-util-cursor libxkbcommon-x11 mesa-libGL mesa-libEGL \
  fontconfig dbus-libs dejavu-sans-fonts ca-certificates sqlite
~~~

### Pip fallback

~~~bash
sudo dnf install python3 python3-pip python3-virtualenv \
  xcb-util-cursor libxkbcommon-x11 mesa-libGL mesa-libEGL \
  fontconfig dbus-libs dejavu-sans-fonts
cd "/home/chris/Apps/Based Trader"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-gui.txt
./run_gui.sh
~~~

## openSUSE (Tumbleweed / Leap)

### Distribution packages

~~~bash
sudo zypper refresh
sudo zypper install python3 python3-pip python3-virtualenv \
  python3-PyQt6 \
  libQt6Gui6 libQt6Widgets6 libQt6Network6 \
  libxcb-cursor0 libxkbcommon-x11-0 libGL1 libEGL1 \
  fontconfig dbus-1 dejavu-fonts ca-certificates sqlite3
~~~

If the package is named differently in your repository, search for it:

~~~bash
zypper search -s pyqt6
~~~

### Pip fallback

~~~bash
sudo zypper install python3 python3-pip python3-virtualenv \
  libxcb-cursor0 libxkbcommon-x11-0 libGL1 libEGL1 \
  fontconfig dbus-1 dejavu-fonts
cd "/home/chris/Apps/Based Trader"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-gui.txt
./run_gui.sh
~~~

## RHEL 9 / 10, Rocky Linux, AlmaLinux

RHEL repositories do not always carry a current PyQt6. The pip route is the
most predictable one; build tools are only needed if a wheel is unavailable
for your architecture.

~~~bash
sudo dnf install python3 python3-pip python3-devel gcc \
  xcb-util-cursor libxkbcommon-x11 mesa-libGL mesa-libEGL \
  fontconfig dbus-libs dejavu-sans-fonts ca-certificates sqlite
cd "/home/chris/Apps/Based Trader"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-gui.txt
./run_gui.sh
~~~

If your organization provides python3-pyqt6 through EPEL or an internal
repository, installing that package plus the runtime libraries above is
enough; the code itself is unchanged.

## Generic pip install (any modern Linux)

~~~bash
cd "/home/chris/Apps/Based Trader"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-gui.txt
~~~

run_gui.sh automatically uses .venv/bin/python when it exists and can
import PyQt6; otherwise it falls back to python3.

## Wayland and X11 notes

Qt 6 selects the platform automatically. If the app fails to start on a
minimal X11 desktop with a message about the **xcb** platform plugin, install
the libxcb-cursor0 / xcb-util-cursor package listed for your distribution.

To force a backend for testing:

~~~bash
QT_QPA_PLATFORM=xcb ./run_gui.sh
QT_QPA_PLATFORM=wayland ./run_gui.sh
QT_QPA_PLATFORM=offscreen python3 basedtrader_gui.py --demo --screenshot /tmp/gui.png
~~~

## Fonts

The interface is designed around DejaVu Sans / DejaVu Sans Mono. If they are
missing, Qt falls back to another sans font; the layout still works but the
branding and charts look slightly different. Install fonts-dejavu-core
(Debian), dejavu-sans-fonts (Fedora/RHEL) or dejavu-fonts (openSUSE).

## Network / data

No API key is required. Live scans use CoinGecko, with CoinPaprika as the
automatic Base fallback. Token logos are downloaded from the image URL in the
CoinGecko market data and cached in:

~~~text
data/logos/<contract>.png
data/basedtrader.db        (table: icons)
~~~

The application can start offline from the existing history in
data/basedtrader.db; only a refresh needs the network.

## Terminal-only install

If you only want the curses interface, nothing beyond Python 3.11+ is
required:

~~~bash
cd "/home/chris/Apps/Based Trader"
python3 basedtrader.py
~~~
