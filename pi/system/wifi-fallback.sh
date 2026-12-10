#!/bin/bash
# Keeps the Pi reachable: on the home Wi-Fi when it's there, on its own "LaserPi" Wi-Fi when it isn't.
# Run every 30 s by laserpi-wifi.timer. Needs NetworkManager (nmcli).
AP=LaserPi-AP
RUN=/run/laserpi-wifi
mkdir -p "$RUN"
command -v nmcli >/dev/null || exit 0

active=$(nmcli -t -f NAME,DEVICE con show --active | awk -F: '$2=="wlan0"{print $1}')

if [ -n "$active" ] && [ "$active" != "$AP" ]; then
  rm -f "$RUN/down"          # on the home Wi-Fi: nothing to do
  exit 0
fi

if [ "$active" = "$AP" ]; then
  # On our own network. If a tablet is connected, stay. Otherwise, every 5 minutes, look for the home Wi-Fi.
  if iw dev wlan0 station dump 2>/dev/null | grep -q '^Station'; then exit 0; fi
  [ -n "$(find "$RUN/ap" -mmin -5 2>/dev/null)" ] && exit 0
  nmcli con down "$AP" >/dev/null 2>&1
  sleep 3
  nmcli dev wifi rescan >/dev/null 2>&1; sleep 6
  if timeout 40 nmcli dev connect wlan0 >/dev/null 2>&1 && \
     [ "$(nmcli -t -f NAME,DEVICE con show --active | awk -F: '$2=="wlan0"{print $1}')" != "" ]; then
    logger -t laserpi-wifi "home Wi-Fi is back"
    exit 0
  fi
  nmcli con up "$AP" >/dev/null 2>&1 && touch "$RUN/ap"
  exit 0
fi

# Not on any Wi-Fi. Give the home Wi-Fi one more check (30 s), then start our own network.
if [ -f "$RUN/down" ]; then
  if nmcli con up "$AP" >/dev/null 2>&1; then
    touch "$RUN/ap"; logger -t laserpi-wifi "no home Wi-Fi: started the LaserPi network"
  fi
  rm -f "$RUN/down"
else
  touch "$RUN/down"
fi
