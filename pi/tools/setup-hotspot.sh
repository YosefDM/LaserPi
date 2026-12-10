#!/bin/bash
# One-time setup (safe to run again) of the Pi's own Wi-Fi network, "LaserPi", used only when the
# home Wi-Fi isn't there. The tablet joins it and opens http://10.42.0.1/ to control the laser.
# Run on the Pi from the repo folder:  sudo bash pi/tools/setup-hotspot.sh [new-password]
# With no password it keeps the one already set (or makes one up the first time).
set -euo pipefail
cd "$(dirname "$0")/../.."
command -v nmcli >/dev/null || { echo "This needs NetworkManager (nmcli)."; exit 1; }

PASSFILE=/etc/laserpi-hotspot.pass   # the Wi-Fi password lives only on the Pi, never in the repo
if [ -n "${1:-}" ]; then
  [ ${#1} -ge 8 ] && [ ${#1} -le 63 ] || { echo "The Wi-Fi password must be 8 to 63 characters."; exit 1; }
  printf '%s' "$1" > "$PASSFILE"
  chmod 600 "$PASSFILE"
elif [ ! -s "$PASSFILE" ]; then
  tr -dc 'a-km-z2-9' </dev/urandom | head -c 10 > "$PASSFILE"
  chmod 600 "$PASSFILE"
fi
PASS=$(cat "$PASSFILE")

nmcli -t -f NAME con show | grep -qx LaserPi-AP && nmcli con delete LaserPi-AP >/dev/null
nmcli con add type wifi ifname wlan0 con-name LaserPi-AP ssid LaserPi autoconnect no \
  802-11-wireless.mode ap 802-11-wireless.band bg 802-11-wireless.channel 6 \
  ipv4.method shared ipv4.addresses 10.42.0.1/24 ipv6.method disabled \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PASS" >/dev/null

install -m 755 pi/system/wifi-fallback.sh /usr/local/bin/laserpi-wifi-fallback
install -m 644 pi/systemd/laserpi-wifi.service pi/systemd/laserpi-wifi.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now laserpi-wifi.timer >/dev/null

echo "The Pi's own Wi-Fi is ready. It only turns on when the home Wi-Fi isn't there."
echo "  Network: LaserPi   Password: $PASS"
echo "  Then open: http://10.42.0.1/"
