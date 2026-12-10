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
| MeerK40t plugin | `pi/mk-plugin/` | Adds `jobinfo` (live job progress and laser board health as JSON) and `blackbox` (the running log). Fixes two MeerK40t bugs that froze jobs, and the console port not coming back after a restart. |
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
left side shows live progress (time gone, time left) using MeerK40t's own time estimate, all the way
until the laser board has finished (MeerK40t drops the job from its list earlier than that).

## Using the page

- **Corner** button (top bar, always there): sends the head to its starting corner. During a job it asks
  first, then stops the job and goes to the corner.
- **Move and resize**: drag the design on the bed to move it, drag a corner to resize it (it never
  stretches). Tap the size under the bed to type an exact width. Show outline traces the new spot.
- **Material** (step 2): Cardboard (knob 20%, cut 10 mm/s) or Thin wood 3 mm (knob 40%, line 40 mm/s,
  cut 8 mm/s x2). Changes you make are remembered per material.
- **On/Off** on each row in step 2 skips that step for the next run.
- After a job: **Run again**, or **Cut again only** (switches everything but CUT off; don't move the material).
- Designs with colours other than pure red, blue and black get a warning and their own row.

## How the tablet reaches the Pi

Wi-Fi first, Bluetooth as backup:

1. **Over the internet** (Cloudflare tunnel, HTTPS, behind a Cloudflare sign-in): the page and the Pi's
   answers come from the same address, so it's plain web requests. The top bar shows "Wi-Fi link".
2. **Bluetooth**: if the Pi doesn't answer over Wi-Fi for a few checks, the page offers Bluetooth.
   While on Bluetooth it keeps checking Wi-Fi every 20 s and switches back by itself.
3. **The Pi's own Wi-Fi**: when the Pi can't find the home Wi-Fi, it starts its own network, **LaserPi**
   (same password as the home Wi-Fi; stored only in `/etc/laserpi-hotspot.pass` on the Pi; set up by `pi/tools/setup-hotspot.sh`, checked
   every 30 s by `laserpi-wifi.timer`). Join it and open `http://10.42.0.1/`. Every 5 minutes with no
   tablet connected, the Pi looks for the home Wi-Fi again. On the home Wi-Fi without internet,
   `http://laserpi.local/` works too. (A secure page can't talk to a plain local address, so these open
   the page straight from the Pi.)

## When something goes wrong

- **Watchdog**: while a job runs, the Pi watches the laser board. If the board stays busy far longer than
  any single move could take, or the job stops moving with data still waiting, the Pi stops the job and
  the page says why above the bed. If the board stops answering USB at all, the page says to switch the
  machine off and on.
- **Black box**: the MeerK40t plugin keeps a running log of everything sent to the board (and its answers)
  in `~/diag/blackbox.log` on the Pi, written every second, so it survives the machine being switched off.
  When the watchdog steps in, a copy is saved as `~/diag/incident-<date>-<kind>.log` (the last 10 are kept).
- **Version check**: the page and the Pi both carry a version (`PAGE_VERSION` in the page, `VERSION` in
  app.py). If they differ, the page says which one needs updating.

## MeerK40t fixes (in the plugin)

The plugin patches two MeerK40t 0.9.9100 bugs that froze jobs on the Pi, and these patches touch MeerK40t's
insides, so keep MeerK40t at **0.9.9100** (the update script warns if it isn't):

1. Half-written commands: on the slow Pi, MeerK40t padded part of a command with `F` filler and sent it,
   and the M2 board froze on it. Now it waits for a full 30-byte packet while the job is still being written.
2. Sender falling asleep: MeerK40t's sender could miss its wake-up call and sleep forever with the job half
   done. Now it never sleeps longer than 0.1 s.

## Building the page

```
cd pi/laserweb
python3 build.py        # makes index.html and copies it to site/
```

Commit and push. `.github/workflows/pages.yml` publishes `site/` to Cloudflare Pages on every push that
changes it, once the repo has two Actions secrets: `CLOUDFLARE_API_TOKEN` (a token with "Cloudflare Pages:
Edit") and `CLOUDFLARE_ACCOUNT_ID`. Until then: zip `site/` and upload it under Create deployment.

## Updating the Pi

One command on the Pi (it won't restart anything while a job is running):

```
bash <(curl -fsSL https://raw.githubusercontent.com/YosefDM/LaserPi/main/pi/tools/update.sh)
```

It downloads the latest version from GitHub, installs the web app, page, plugin and Bluetooth bridge,
restarts them, and prints the version.

## Installing on the Pi (summary)

```
python3 -m venv ~/mk-venv && ~/mk-venv/bin/pip install meerk40t==0.9.9100 pyusb pillow flask bless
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

## Fixing a Pi that can't get online (from the SD card)

`sd-card/laserpi-fix.sh` + `sd-card/user-data.fix` run once on the Pi with no internet: they add the router's
other Wi-Fi bands, install an update copied onto the card (`laserpi-update.tar.gz`, made with `git archive`),
set up the LaserPi Wi-Fi, and write `laserpi-diag.txt` (network diagnostics) to the card after every boot.
Copy them to the card's boot drive (user-data.fix as `user-data`), bump `instance-id` in `meta-data`, and put
the two passwords in `laserpi-wifi.pass` and `laserpi-hotspot.pass` there (the script deletes them after use).
