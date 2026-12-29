#!/bin/sh
# Сборка установочного пакета: packaging/build-deb.sh [версия]. Результат в dist/.
set -eu
cd "$(dirname "$0")/.."
VERSION="${1:-1.0.0}"
ROOT="$(mktemp -d)"
trap 'rm -rf "$ROOT"' EXIT
umask 022
chmod 755 "$ROOT"

app="$ROOT/usr/lib/second-monitor"
install -Dm755 host/monitor.py "$app/monitor.py"
install -Dm755 host/gui.py "$app/gui.py"
install -Dm644 host/link.py "$app/link.py"
install -Dm644 host/touch.py "$app/touch.py"
install -Dm644 host/icon.svg "$app/icon.svg"
install -Dm644 host/icon.svg "$ROOT/usr/share/icons/hicolor/scalable/apps/local.secondmonitor.svg"
mkdir -p "$ROOT/usr/bin"
ln -s ../lib/second-monitor/gui.py "$ROOT/usr/bin/second-monitor"
ln -s ../lib/second-monitor/monitor.py "$ROOT/usr/bin/second-monitor-server"

install -Dm644 packaging/local.secondmonitor.Server.desktop \
    "$ROOT/usr/share/applications/local.secondmonitor.Server.desktop"
install -Dm644 packaging/modprobe.conf "$ROOT/usr/lib/modprobe.d/second-monitor.conf"
install -Dm644 packaging/modules-load.conf "$ROOT/usr/lib/modules-load.d/second-monitor.conf"
install -Dm644 packaging/udev.rules "$ROOT/usr/lib/udev/rules.d/70-second-monitor.rules"

mkdir -p "$ROOT/DEBIAN"
sed "s/@VERSION@/$VERSION/" packaging/control > "$ROOT/DEBIAN/control"
install -m755 packaging/postinst packaging/postrm "$ROOT/DEBIAN/"

mkdir -p dist
dpkg-deb --root-owner-group --build "$ROOT" "dist/second-monitor_${VERSION}_all.deb"
