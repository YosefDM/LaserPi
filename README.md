# Laser Pi

Run a 40/50W CO2 laser cutter (6040, **M2 Nano** board) from a **Raspberry Pi 4**, and send jobs from a
tablet over **Bluetooth**. No Wi-Fi needed in the garage, and no logging in to the Pi's desktop.

```
Tablet (Chrome) --Bluetooth--> Raspberry Pi --USB--> Laser (M2 Nano)
 laser.tabulasms.com            laserble.py -> app.py -> MeerK40t
```

## How it works

| Part | Where | What it does |
|---|---|---|
| Laser page | `site/` on Cloudflare Pages (laser.tabulasms.com) | The app on the tablet. Works offline once opened. Talks to the Pi over Web Bluetooth. |
| Bluetooth bridge | `pi/ble/laserble.py` | Shows up as **LaserPi**. Passes the page's requests to the local web app. |
| Web app | `pi/laserweb/app.py` (Flask, port 80) | Upload, outline, start, stop, home, practice/real mode. Drives MeerK40t. |
| MeerK40t plugin | `pi/mk-plugin/` | Adds a `jobinfo` command (live job progress as JSON) and fixes MeerK40t's console port not coming back after a restart. |
| MeerK40t | `pi/systemd/meerk40t.service` | The laser software, running with no screen. Console on `127.0.0.1:2323` (blocked from outside by `pi/system/laserpi.nft`). |
| Command runner | `pi/webcmd/webcmd.py` (port 8080; the SD-card template carries an identical copy) | Setup-only shell in the browser. Remote access via Cloudflare Tunnel + Access at pi.tabulasms.com. |
| SD card setup | `sd-card/` | cloud-init template + PowerShell script that writes it to the card. |

On the home network the same page is served by the Pi at `http://laserpi.local` and talks to it directly (no Bluetooth).

## Colours in the design

- **Red line** = cut through
- **Blue line** = engrave a line
- **Black fill** = engrave the area

## Practice mode

The laser starts in **practice mode**: START runs a pretend job and the laser never fires. Switch with the
**Practice / REAL** button in the top bar.

## Before START (automatic checks)

The page and the Pi both check, before any job starts: the laser software is running, no other job is
running, a design is loaded, and (in REAL mode) the laser's USB cable is plugged in. While a job runs, the
left side shows live progress (time gone, time left) using MeerK40t's own time estimate.

## Building the page

```
cd pi/laserweb
python3 build.py        # makes index.html and copies it to site/
```

Deploy `site/` to Cloudflare Pages (zip it, then upload under Create deployment). Copy `pi/laserweb/index.html`
(built) and `app.py` to `/home/yosef/laserweb/` on the Pi.

## Installing on the Pi (summary)

```
python3 -m venv ~/mk-venv && ~/mk-venv/bin/pip install meerk40t pyusb pillow flask bless
~/mk-venv/bin/pip install ./pi/mk-plugin     # then: sudo systemctl restart meerk40t
sudo cp pi/system/97-k40-laser.rules /etc/udev/rules.d/
sudo cp pi/system/laserpi.nft /etc/
sudo cp pi/webcmd/webcmd.py pi/ble/laserble.py /usr/local/bin/
sudo cp pi/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now meerk40t laserweb laserble webcmd
sudo systemctl restart meerk40t laserweb laserble webcmd   # picks up the copied files
```

Then save the starting laser settings once (red = Cut, blue = Engrave, black = Raster), so every
design starts from them instead of picking up extra settings from MeerK40t's built-in library:

```
python3 pi/tools/mkcmd.py "material load previous" "material save laserpi"
```

## Secrets (not in this repo)

- `/etc/webcmd.pass`: command runner password
- `/etc/cloudflared/*.json`, `~/.cloudflared/cert.pem`: Cloudflare tunnel credentials
- Pi password: typed in when running `sd-card/update-card.ps1`
- Wi-Fi name and password: in the SD card's own `network-config` file (written once when the card was set up; not in this repo)

## Safety

Never leave the laser running alone. Water pump and exhaust fan on, lid closed, power at 30–40% to start.
Cut and Engrave speeds can't go below 5 mm/s: at 1 mm/s the head barely moves, so the beam burns in one spot.

## Tests

```
python3 -m unittest discover -s tests      # needs flask installed
```
