#!/bin/bash
# Runs once on the Pi (started by cloud-init from the SD card), with or without internet:
#  1. lets the Pi also join the router's 2.4 GHz Wi-Fi (longer range than 5 GHz)
#  2. installs the laser software update that was copied onto the card
#  3. sets up the Pi's own "LaserPi" Wi-Fi for when there's no home Wi-Fi
#  4. leaves a diagnostics file on the card after every boot (laserpi-diag.txt)
B=/boot/firmware
exec >>"$B/laserpi-fix.log" 2>&1
echo "===== $(date) laserpi-fix start"
set -x

# ---- 1. Wi-Fi: every network of the same router, same password; 2.4 GHz preferred (reaches further)
if [ -s "$B/laserpi-wifi.pass" ]; then
  WIFIPASS=$(cat "$B/laserpi-wifi.pass")
  nmcli radio wifi on; sleep 5
  nmcli dev wifi rescan; sleep 10
  nmcli -f SSID,CHAN,FREQ,SIGNAL,SECURITY dev wifi list > "$B/laserpi-wifi-scan.txt" 2>&1
  nmcli -t -f SSID dev wifi list | grep '^TP-LINK_9ADA' | sort -u | while IFS= read -r ssid; do
    name="laserpi-$ssid"
    case "$ssid" in *_5G) prio=5 ;; *) prio=10 ;; esac
    nmcli con delete "$name" >/dev/null 2>&1
    nmcli con add type wifi ifname wlan0 con-name "$name" ssid "$ssid" \
      wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$WIFIPASS" \
      connection.autoconnect yes connection.autoconnect-priority "$prio" >/dev/null
  done
  rm -f "$B/laserpi-wifi.pass"
fi

# ---- 2. the update (same steps as pi/tools/update.sh, from the card instead of GitHub)
if [ -s "$B/laserpi-update.tar.gz" ]; then
  W=$(mktemp -d)
  tar -xzf "$B/laserpi-update.tar.gz" -C "$W"
  cd "$W"
  install -o yosef -g yosef -m 644 pi/laserweb/app.py /home/yosef/laserweb/app.py
  install -o yosef -g yosef -m 644 site/index.html /home/yosef/laserweb/index.html
  PLUG=$(ls -d /home/yosef/mk-venv/lib/python3*/site-packages/laserpi_mk | head -1)
  [ -n "$PLUG" ] && install -o yosef -g yosef -m 644 pi/mk-plugin/laserpi_mk/__init__.py "$PLUG/__init__.py"
  install -m 755 pi/ble/laserble.py /usr/local/bin/laserble.py
  install -m 644 pi/systemd/meerk40t.service pi/systemd/laserweb.service pi/systemd/laserble.service /etc/systemd/system/
  # ---- 3. the Pi's own Wi-Fi (password from the card, then removed from it)
  if [ -s "$B/laserpi-hotspot.pass" ]; then
    bash pi/tools/setup-hotspot.sh "$(cat "$B/laserpi-hotspot.pass")"
    rm -f "$B/laserpi-hotspot.pass"
  fi
  cd /; rm -rf "$W"
  rm -f "$B/laserpi-update.tar.gz"
fi

# ---- 4. diagnostics on the card after every boot, so a Pi that can't get online can still be checked
cat > /usr/local/bin/laserpi-diag <<'DIAG'
#!/bin/bash
{
  echo "laserpi diagnostics, $(date)"
  echo; echo "== uptime / power"; uptime; vcgencmd get_throttled 2>/dev/null
  echo; echo "== network devices"; nmcli dev status
  echo; echo "== active connections"; nmcli -f NAME,TYPE,DEVICE con show --active
  echo; echo "== saved Wi-Fi"; nmcli -f NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY con show
  echo; echo "== Wi-Fi it can see"; nmcli -f SSID,CHAN,FREQ,SIGNAL dev wifi list
  echo; echo "== addresses"; ip -br addr
  echo; echo "== internet"; ping -c2 -W3 1.1.1.1 2>&1 | tail -2; getent hosts github.com || echo "no DNS"
  echo; echo "== cloudflared"; systemctl is-active cloudflared; journalctl -u cloudflared -b --no-pager | tail -15
  echo; echo "== NetworkManager"; journalctl -u NetworkManager -b --no-pager | grep -iE "wlan0|wifi|ssid|fail|reason|activat" | tail -40
  echo; echo "== laser services"; systemctl is-active meerk40t laserweb laserble laserpi-wifi.timer
} > /boot/firmware/laserpi-diag.txt 2>&1
DIAG
chmod 755 /usr/local/bin/laserpi-diag
cat > /etc/systemd/system/laserpi-diag.service <<'U'
[Unit]
Description=Write network diagnostics to the SD card
[Service]
Type=oneshot
ExecStart=/usr/local/bin/laserpi-diag
U
cat > /etc/systemd/system/laserpi-diag.timer <<'U'
[Unit]
Description=Network diagnostics 2 minutes after boot, then every 10 minutes
[Timer]
OnBootSec=120
OnUnitActiveSec=600
[Install]
WantedBy=timers.target
U
systemctl daemon-reload
systemctl enable --now laserpi-diag.timer
systemctl restart meerk40t laserweb laserble
sleep 20
nmcli dev wifi rescan; sleep 8
nmcli con up "$(nmcli -t -f NAME,AUTOCONNECT-PRIORITY con show | sort -t: -k2 -nr | grep '^laserpi-TP' | head -1 | cut -d: -f1)" || true
/usr/local/bin/laserpi-diag
set +x
echo "===== $(date) laserpi-fix done"
