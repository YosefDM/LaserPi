#!/bin/bash
# Updates the Pi to the latest version on GitHub, in one step.
# On the Pi:   bash <(curl -fsSL https://raw.githubusercontent.com/YosefDM/LaserPi/main/pi/tools/update.sh)
# It won't restart anything while a job is running.
set -euo pipefail

TARBALL=https://codeload.github.com/YosefDM/LaserPi/tar.gz/refs/heads/main
MK_TESTED=0.9.9100   # the freeze fixes patch MeerK40t's insides: they were tested on this version
VENV=$HOME/mk-venv
WEB=$HOME/laserweb

if curl -fsS --max-time 5 http://127.0.0.1/api/status 2>/dev/null | grep -q '"busy":true'; then
  echo "A job is running. Wait for it to finish, then run this again."
  exit 1
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
echo "Downloading the latest version…"
curl -fsSL "$TARBALL" | tar -xz -C "$work" --strip-components=1
cd "$work"

have=$("$VENV/bin/python" -c "import importlib.metadata as m; print(m.version('meerk40t'))" 2>/dev/null || echo none)
if [ "$have" != "$MK_TESTED" ]; then
  echo "WARNING: MeerK40t here is $have, but the fixes were tested on $MK_TESTED."
  echo "         Install that version:  $VENV/bin/pip install meerk40t==$MK_TESTED"
fi

echo "Installing…"
mkdir -p "$WEB"
install -m 644 pi/laserweb/app.py "$WEB/app.py"
install -m 644 site/index.html "$WEB/index.html"
"$VENV/bin/pip" install -q --no-deps --force-reinstall ./pi/mk-plugin
sudo install -m 755 pi/ble/laserble.py /usr/local/bin/laserble.py
sudo install -m 644 pi/systemd/meerk40t.service pi/systemd/laserweb.service pi/systemd/laserble.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo bash pi/tools/setup-hotspot.sh   # the Pi's own Wi-Fi for when there's no home Wi-Fi (keeps its password)

echo "Restarting the laser software…"
sudo systemctl restart meerk40t laserweb laserble
sleep 15
ver=$(curl -fsS --max-time 5 http://127.0.0.1/api/status | grep -o '"version":"[^"]*"' || true)
fixes=$(curl -fsS --max-time 5 http://127.0.0.1/api/status | grep -o '"fixes":[a-z]*' || true)
echo "Done. $ver $fixes"
