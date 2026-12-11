#!/usr/bin/env python3
"""Laser control page for the K40-style laser (M2 Nano board) via MeerK40t.

MeerK40t runs as a separate background service with its console server on
127.0.0.1:2323. This page sends it plain console commands.
"""
import configparser
import glob
import hashlib
import json
import math
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import xml.etree.ElementTree as ET

from flask import Flask, jsonify, request, send_file

VERSION = "2026.12.10"  # shown on the page; the page warns when it and the Pi don't match

MK_HOST, MK_PORT = "127.0.0.1", 2323
JOB_DIR = os.path.expanduser("~/jobs")
JOB_FILE = os.path.join(JOB_DIR, "current.svg")
RECENT_DIR = os.path.join(JOB_DIR, "recent")  # the last few designs, so they can be loaded again from the page
RECENT_KEEP = 8
BED_W, BED_H = 300, 200  # mm (K40 default; overridden by MeerK40t.cfg bedwidth/bedheight)
PLACE_FILE = os.path.join(JOB_DIR, "place.json")  # where the design was moved/resized to on the bed
DIAG_DIR = os.path.expanduser("~/diag")  # black box log (written by the MeerK40t plugin) + saved incidents
BASE_COLORS = {"#ff0000", "#0000ff", "#000000"}
MK_CFG = os.path.expanduser("~/.config/MeerK40t/MeerK40t.cfg")

# The laser settings every design starts from (saved in MeerK40t with "material save laserpi").
# Loading a design can make MeerK40t add extra settings from its built-in library (one of them
# cuts red at 1 mm/s), and they'd stay for every design after. Starting fresh each time stops that.
BASE_OPS = "material load laserpi"

# Safe limits for the speed boxes (mm/s)
LIMITS = {
    "Cut": (5, 100),      # at 1 mm/s the head barely moves and the beam burns one spot
    "Engrave": (5, 140),
    "Raster": (10, 500),
    "Image": (10, 500),
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20 MB is far more than any design needs
os.makedirs(RECENT_DIR, exist_ok=True)


# ---------------------------------------------------------------- MeerK40t
MK_LOCK = threading.Lock()  # MeerK40t's console mixes output between connections: one at a time


def mk(*commands, settle=0.6, limit=15.0, until=None):
    """Send console commands to MeerK40t and return what it printed.
    With until=..., keep listening (up to limit seconds) until that text shows up."""
    with MK_LOCK:
        return _mk(commands, settle, limit, until)


def _mk(commands, settle, limit, until, abort=None):
    out = b""
    with socket.create_connection((MK_HOST, MK_PORT), timeout=5) as s:
        s.settimeout(0.2)
        for c in commands:
            s.sendall((c + "\n").encode())
        start = last = time.time()
        while True:
            try:
                d = s.recv(65536)
                if not d:
                    break
                out += d
                last = time.time()
            except socket.timeout:
                pass
            now = time.time()
            if abort is not None and abort():
                break
            waiting = until is not None and until.encode() not in out
            if (now - last > settle and not waiting) or now - start > limit:
                break
    text = out.decode(errors="replace")
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def mk_alive():
    if MK_LOCK.locked():
        return True  # busy talking to MeerK40t right now, so it's running
    try:
        with socket.create_connection((MK_HOST, MK_PORT), timeout=1):
            return True
    except OSError:
        return False


def mk_device():
    """Name of MeerK40t's active device section, e.g. lhystudios1."""
    c = configparser.RawConfigParser()
    c.optionxform = str
    c.read(MK_CFG)
    return c, c["/"].get("activated_device", "lhystudios") if c.has_section("/") else "lhystudios"


def _parse_mm(val):
    if not val:
        return None
    m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(mm|cm|in|)\s*$", str(val).strip(), re.I)
    if not m:
        return None
    n, unit = float(m.group(1)), m.group(2).lower()
    mm = n * (10.0 if unit == "cm" else 25.4 if unit == "in" else 1.0)
    return round(mm) if 50 <= mm <= 2000 else None


def bed_size():
    """Bed (width, height) in mm from MeerK40t.cfg, falling back to (BED_W, BED_H)."""
    try:
        c, dev = mk_device()
        if c.has_section(dev):
            bw = _parse_mm(c.get(dev, "bedwidth", fallback=""))
            bh = _parse_mm(c.get(dev, "bedheight", fallback=""))
            if bw and bh:
                return bw, bh
    except Exception:
        pass
    return BED_W, BED_H


def practice_mode():
    """True = practice (laser never fires), False = REAL, None = couldn't tell.
    Only a positively-read 'mock = False' counts as REAL. None is treated as not safe to start."""
    info = LAST_INFO[0]
    if info is not None and isinstance(info.get("mock"), bool):
        return info["mock"]  # live value from MeerK40t itself
    try:
        c, dev = mk_device()
        v = c.get(dev, "mock") if c.has_section(dev) and c.has_option(dev, "mock") else None
    except Exception:
        v = None
    return True if v == "True" else False if v == "False" else None


LAST_INFO = [None]   # last good answer from the jobinfo plugin
LAST_BUSY = [False]  # last known "a job is running", for when MeerK40t is busy with something else


def job_info(fresh=False):
    """Live job details from the laserpi_mk MeerK40t plugin ('jobinfo' command), or None."""
    if MK_LOCK.locked() and not fresh:
        return LAST_INFO[0]  # don't queue status checks behind a long upload
    txt = mk("jobinfo", settle=0.3, limit=3)
    lines = [l for l in txt.splitlines() if "JOBINFO " in l]
    info = None
    if lines:
        try:
            info = json.loads(lines[-1].split("JOBINFO ", 1)[1])
        except ValueError:
            info = None
    if info is not None and not isinstance(info.get("jobs"), list):
        info = None  # plugin reported an error
    LAST_INFO[0] = info
    return info


def info_busy(info):
    """A job counts as running until the laser board has been sent every last bit of it.
    MeerK40t empties its job list early, while data is still waiting to go to the board."""
    return bool(info["jobs"]) or (info.get("buffered") or 0) > 0 or info.get("laser_status") == "active"


def job_running():
    if MK_LOCK.locked():
        info = LAST_INFO[0]  # never wait behind an upload: answer from the last check
        return info_busy(info) if info is not None else LAST_BUSY[0]
    info = job_info()
    LAST_BUSY[0] = info_busy(info) if info is not None else _job_running()
    return LAST_BUSY[0]


def job_progress(info):
    """The running job, for the page: name, time gone, time left and a 0-1 progress."""
    if not info or not info.get("jobs"):
        return None
    j = info["jobs"][0]
    elapsed, estimate = j.get("elapsed"), j.get("estimate")
    progress = left = None
    if elapsed is not None and estimate:
        progress = min(0.99, elapsed / estimate)
        left = max(0.0, estimate - elapsed)
    return {"name": j.get("label"), "status": j.get("status"), "elapsed": elapsed,
            "estimate": estimate, "left": left, "progress": progress,
            "pass": j.get("pass_done", 0) + 1, "passes": j.get("passes", 1)}


# ---------------------------------------------------------------- job tracking
# MeerK40t drops a job from its list as soon as it has turned it into laser commands, which can be
# well before the laser is done. So the Pi remembers the job itself and keeps showing time left
# until the laser board has finished.
TRACK = {"name": None, "started": None, "estimate": None, "done": None}
TRACK_LOCK = threading.Lock()


def track(info, busy):
    """Update the remembered job from a jobinfo answer. Returns the job for the page, or None."""
    now = time.time()
    with TRACK_LOCK:
        if info and info.get("jobs"):
            j = info["jobs"][0]
            elapsed = j.get("elapsed") or 0
            TRACK.update(name=j.get("label"), started=now - elapsed,
                         estimate=j.get("estimate") or TRACK["estimate"])
            return job_progress(info)
        if busy and TRACK["started"] is not None:
            elapsed = now - TRACK["started"]
            est = TRACK["estimate"]
            return {"name": TRACK["name"], "status": "Finishing", "elapsed": round(elapsed, 1),
                    "estimate": est, "left": max(0.0, est - elapsed) if est else None,
                    "progress": min(0.99, elapsed / est) if est else None, "pass": 1, "passes": 1}
        if not busy and TRACK["started"] is not None:
            TRACK["done"] = {"name": TRACK["name"], "secs": round(now - TRACK["started"]),
                             "when": now, "stopped": STOPPED[0]}
            TRACK.update(name=None, started=None, estimate=None)
        return None


STOPPED = [False]  # the last job was stopped (STOP, or by the watchdog) rather than finishing


# ---------------------------------------------------------------- watchdog
# Watches running jobs and steps in when the laser board stops making progress.
PROBLEM = {"now": None}  # {"kind", "message", "when", "incident"} until the page dismisses it
WATCH = {"slowest": 5.0, "seen": None}  # slowest speed in the running job (mm/s), set at START;
                                        # "seen": what looked wrong at the last check
def stuck_limit():
    """Longest the board can honestly stay busy on one command: one straight move across the
    whole bed at the job's slowest speed, plus a margin."""
    return max(65.0, math.hypot(*bed_size()) / max(WATCH["slowest"], 1.0) + 15)


def problem(kind, message):
    incident = save_incident(kind)
    PROBLEM["now"] = {"kind": kind, "message": message, "when": time.time(), "incident": incident}
    app.logger.warning("watchdog: %s (%s)", kind, incident)


def check_board(info, job_secs):
    """What's wrong with a running job, as (kind, auto_stop), or None if it looks fine."""
    b = info.get("board") or {}
    since_packet = b.get("since_packet")
    if since_packet is None:
        since_packet = job_secs
    # A USB hiccup now and then is normal (MeerK40t retries). Lots of them with nothing getting through is not.
    if (b.get("errors_10s") or 0) >= 5 and (since_packet is None or since_packet > 10):
        return "board_lost", False
    if since_packet is None:
        return None
    limit = stuck_limit()
    if b.get("status") == 238 and (b.get("status_for") or 0) > limit and since_packet > limit:
        return "frozen", True
    status_age = b.get("status_age")
    if ((info.get("buffered") or 0) > 0 and since_packet > 20
            and (status_age is None or status_age > 20)):
        return "stalled", True
    return None


MESSAGES = {
    "board_lost": "The laser board stopped answering the Pi. Turn the machine off and back on, "
                  "wait a minute, then start again.",
    "frozen": "The laser board froze in the middle of the job, so the Pi stopped it. "
              "Press the corner button, then start again.",
    "stalled": "The job stopped moving, so the Pi stopped it. Press the corner button, then start again.",
    "stop_failed": " The Pi couldn't stop it: turn the machine's power switch OFF now.",
}


def watchdog():
    while True:
        time.sleep(2)
        try:
            watch_once()
        except Exception:
            app.logger.exception("watchdog")


BOARD = {"check": None, "at": 0.0}  # last idle check of the laser board ("ok", "fail", "busy")
BOARD_EVERY = 10  # seconds between idle checks


def check_board_idle():
    """MeerK40t only talks to the laser board during jobs. When nothing's running,
    ask the board how it is every few seconds, so the page can show whether it answers."""
    if time.time() - BOARD["at"] < BOARD_EVERY or practice_mode() is not False or not laser_plugged_in():
        return
    BOARD["at"] = time.time()
    out = mk("boardcheck", settle=0.3, limit=8, until="BOARDCHECK")
    m = re.search(r"BOARDCHECK (\w+)", out)
    BOARD["check"] = m.group(1) if m else "fail"


def board_link(info, practice, plugged):
    """Is the Pi really talking to the laser board? For the status light at the top of the page."""
    if practice:
        return "practice"
    if not plugged:
        return "no_usb"
    b = (info or {}).get("board") or {}
    age, err = b.get("status_age"), b.get("since_error")
    if err is not None and err < 30 and (age is None or age > err):
        return "lost"  # the last thing that happened was a USB error
    if age is not None and age < 3 * BOARD_EVERY:
        return "ok"
    if BOARD["check"] == "fail" and time.time() - BOARD["at"] < 3 * BOARD_EVERY:
        return "lost"
    return "unknown"


def watch_once():
    if preparing() or MK_LOCK.locked() or not mk_alive():
        return
    info = job_info()
    if info is None:
        return
    busy = info_busy(info)
    track(info, busy)
    if not busy:
        WATCH["seen"] = None
        check_board_idle()
        return
    if PROBLEM["now"] is not None:
        return
    started = TRACK["started"]
    found = check_board(info, time.time() - started if started else None)
    # Act only when the same thing looks wrong two checks in a row: one odd reading
    # (e.g. right as a job starts) is not a frozen board.
    seen, WATCH["seen"] = WATCH["seen"], found
    if not found or found != seen:
        return
    kind, auto_stop = found
    message = MESSAGES[kind]
    if auto_stop:
        note(f"watchdog: {kind}, stopping the job")
        STOPPED[0] = True
        try:
            ok = stop_now()
        except OSError:
            ok = False
        if not ok:
            message += MESSAGES["stop_failed"]
    problem(kind, message)


def note(text):
    """Put a line in the black box log (best effort: never holds anything up)."""
    try:
        mk("blackbox " + re.sub(r"[\r\n]+", " ", text)[:200], settle=0.2, limit=2)
    except OSError:
        pass


def save_incident(kind):
    """Keep a copy of the black box log from the moment something went wrong (the last 10)."""
    try:
        mk(f"blackbox incident: {kind}", settle=0.3, limit=3)  # also makes the plugin write it out now
        src = os.path.join(DIAG_DIR, "blackbox.log")
        if not os.path.exists(src):
            return None
        name = time.strftime("incident-%Y%m%d-%H%M%S-") + kind + ".log"
        shutil.copyfile(src, os.path.join(DIAG_DIR, name))
        for old in sorted(glob.glob(os.path.join(DIAG_DIR, "incident-*.log")))[:-10]:
            os.remove(old)
        return name
    except OSError:
        return None


# START prepares the job in the background: designs with fill can take a minute or more to plan.
START = {"thread": None, "since": 0.0, "error": None, "cancel": False}


def preparing():
    t = START["thread"]
    return t is not None and t.is_alive()


def _prepare_and_burn():
    try:
        with MK_LOCK:
            out = _mk(("element* delete", BASE_OPS, f"load {JOB_FILE}"), 1.0, 120, "File loaded",
                      abort=lambda: START["cancel"])
            if START["cancel"]:
                return
            if "File loaded" not in out:
                START["error"] = "The laser software couldn't read the design. Upload it again."
                return
            _mk(place_cmds(read_place()), 0.4, 15.0, None)
            _apply_settings(START["settings"])
            _enforce_min_speeds()
            out = _mk(("burn",), 1.0, 900, "Spooled Plan", abort=lambda: START["cancel"])
        if START["cancel"]:
            return
        if "Spooled Plan" not in out:
            info = job_info(fresh=True)
            if not (info and info.get("jobs")):
                START["error"] = ("The laser software couldn't prepare this design. "
                                  "Try a simpler design, or export it again.")
    except OSError:
        if not START["cancel"]:
            START["error"] = "The Pi's laser software stopped while preparing the job."
    except Exception as e:  # never let a job silently vanish
        app.logger.exception("prepare failed")
        if not START["cancel"]:
            START["error"] = f"Something went wrong preparing the job ({type(e).__name__}). Try again."


def _jobinfo_direct():
    """jobinfo on its own connection (no waiting for the lock), or None."""
    txt = _mk(("jobinfo",), 0.3, 3, "JOBINFO")
    lines = [l for l in txt.splitlines() if "JOBINFO " in l]
    try:
        info = json.loads(lines[-1].split("JOBINFO ", 1)[1]) if lines else None
    except ValueError:
        return None
    return info if info is not None and isinstance(info.get("jobs"), list) else None


def stop_now():
    """STOP never waits in line behind other work: it gets its own connection.
    Returns True only once the Pi has confirmed nothing is left to laser."""
    STOPPED[0] = True
    if preparing():
        # Nothing is lasering yet. Restarting the laser software is the only sure way to
        # cancel a half-prepared job, so it can't start by itself a minute from now.
        START["cancel"] = True
        try:
            _mk(("estop",), 0.3, 2, None)  # in case the job slipped into the queue just now
        except OSError:
            pass
        subprocess.Popen(["sudo", "-n", "systemctl", "restart", "meerk40t"])
        return True
    _mk(("estop",), 0.5, 5, None)
    for _ in range(8):
        time.sleep(0.3)
        info = _jobinfo_direct()
        if info is not None and not info_busy(info):
            LAST_INFO[0], LAST_BUSY[0] = info, False
            return True
    return False


def preflight():
    """Everything the Pi can check by itself before a job starts. Returns a list of problems."""
    problems = []
    if preparing():
        problems.append("A job is being prepared. Wait for it to start, or press STOP.")
    elif not mk_alive():
        problems.append("The Pi's laser software isn't ready yet. Wait a minute and try again.")
    elif job_running():
        problems.append("A job is already running. Wait for it to finish, or press STOP.")
    if not os.path.exists(JOB_FILE):
        problems.append("Upload a design first.")
    mode = practice_mode()
    if mode is None:
        problems.append("The Pi couldn't tell if it's in Practice or REAL mode. Tap the mode button "
                        "at the top to set it, then try again.")
    elif not mode and not laser_plugged_in():
        problems.append("The laser isn't plugged in to the Pi. Plug in its USB cable, "
                        "or switch to Practice mode.")
    return problems


def busy_reason():
    """Why the laser can't take another command right now, or None."""
    if preparing():
        return "Wait: a job is being prepared. Press STOP to cancel it."
    if job_running():
        return "A job is running. Wait for it to finish, or press STOP."
    return None


def _job_running():
    txt = mk("spool list", settle=0.3, limit=3)
    if "Spooler on device" not in txt:
        return False
    for line in txt.rsplit("Spooler on device", 1)[1].splitlines()[1:]:
        line = line.strip()
        if line.startswith(("Socket", "Listening", "Connection", "spool")):
            break  # console chatter, not part of the job list
        if line and not line.startswith("-"):
            return True
    return False


def laser_plugged_in():
    for d in glob.glob("/sys/bus/usb/devices/*"):
        try:
            with open(os.path.join(d, "idVendor")) as fv, open(os.path.join(d, "idProduct")) as fp:
                v, p = fv.read().strip(), fp.read().strip()
        except OSError:
            continue
        if v == "1a86" and p == "5512":
            return True
    return False


OP_RE = re.compile(r"^(\d+):\s+(?:(\d+)X\s+)?(Cut|Engrave|Raster|Image)\b\S*\s+(\S+?)mm/s.*?(#[0-9a-fA-F]{6})?\s*$")


def parse_operations(text):
    ops = []
    for line in text.splitlines():
        m = OP_RE.match(line.strip())
        if m:
            idx, passes, kind, speed, color = m.groups()
            try:
                speed = float(speed)
            except ValueError:
                speed = None
            ops.append({"index": int(idx), "kind": kind, "passes": int(passes or 1),
                        "speed": speed, "color": color})
    return ops


TREE_OP_RE = re.compile(r"^0\.(\d+)\s*:\s*op\s+(\w+)")
TREE_REF_RE = re.compile(r"^0\.(\d+)\.\d+\s*:\s*reference")


def op_contents(tree_text):
    """How many drawing parts are inside each operation, from MeerK40t's 'tree list'."""
    counts = {}
    for line in tree_text.splitlines():
        line = line.strip()
        m = TREE_OP_RE.match(line)
        if m:
            counts.setdefault(int(m.group(1)), 0)
            continue
        m = TREE_REF_RE.match(line)
        if m:
            i = int(m.group(1))
            counts[i] = counts.get(i, 0) + 1
    return counts


UNIT_MM = {"mm": 1, "cm": 10, "in": 25.4, "pt": 25.4 / 72, "pc": 25.4 / 6, "px": 25.4 / 96, "": 25.4 / 96}


def svg_size_mm(svg_path):
    """Design size in mm, or None if it can't be worked out (the page copes with None)."""
    try:
        return _svg_size_mm(svg_path)
    except (ValueError, ET.ParseError, OSError):
        return None


def _svg_size_mm(svg_path):
    root = ET.parse(svg_path).getroot()
    sizes = []
    for attr in ("width", "height"):
        v = root.get(attr)
        if not v:
            sizes = None
            break
        m = re.match(r"^\s*([0-9.]+)\s*([a-z%]*)\s*$", v)
        if not m or m.group(2) == "%":
            sizes = None
            break
        sizes.append(float(m.group(1)) * UNIT_MM.get(m.group(2), 25.4 / 96))
    if sizes is None:
        vb = root.get("viewBox")
        if vb:
            parts = re.split(r"[ ,]+", vb.strip())
            if len(parts) == 4:
                sizes = [float(parts[2]) * 25.4 / 96, float(parts[3]) * 25.4 / 96]
    return sizes


# ---------------------------------------------------------------- routes
@app.get("/")
def index():
    return send_file(os.path.join(os.path.dirname(__file__), "index.html"))


@app.get("/api/status")
def status():
    alive = mk_alive()
    busy, job = False, None
    if alive:
        try:
            busy = job_running()
            job = track(LAST_INFO[0], busy)
        except OSError:
            alive = False
    prep = preparing()
    mode = practice_mode()
    info = LAST_INFO[0] or {}
    board = info.get("board") or {}
    done = TRACK["done"]
    plugged = laser_plugged_in()
    return jsonify(software=alive, laser=plugged, busy=busy or prep, job=job,
                   board=board_link(info, mode is not False, plugged) if alive else "unknown",
                   preparing=prep, prep_secs=round(time.time() - START["since"]) if prep else None,
                   start_error=START["error"], problem=PROBLEM["now"],
                   done=done if done and time.time() - done["when"] < 600 else None,
                   version=VERSION, fixes=board.get("patched") if info else None,
                   bed=list(bed_size()),
                   has_design=os.path.exists(JOB_FILE), practice=mode is not False, mode_known=mode is not None)


@app.post("/api/problem/clear")
def problem_clear():
    PROBLEM["now"] = None
    return jsonify(ok=True)


@app.post("/api/mode")
def mode():
    """Switch between practice (laser never fires) and real mode."""
    want = bool((request.get_json(silent=True) or {}).get("practice"))
    if not mk_alive():
        return jsonify(error="The laser software is still starting. Try again in a minute."), 503
    if busy_reason():
        return jsonify(error="Wait for the job to finish (or press STOP) before switching."), 409
    _, dev = mk_device()
    mk("usb_disconnect", f"set -p {dev} mock {want}", "flush", settle=0.8)
    job_info(fresh=True)
    now = practice_mode()
    if now != want:
        return jsonify(error="Couldn't switch modes. Try again."), 500
    return jsonify(practice=now)


@app.get("/api/design.svg")
def design():
    return send_file(JOB_FILE, mimetype="image/svg+xml", max_age=0)


@app.post("/api/upload")
def upload():
    reason = busy_reason()
    if reason:
        return jsonify(error=reason), 409
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith(".svg"):
        return jsonify(error="Please choose an SVG file (it should end in .svg)."), 400
    f.save(JOB_FILE)
    clear_place()
    result, error, code = load_design(os.path.basename(f.filename or "design.svg"))
    if error:
        return jsonify(error=error), code
    remember_design(result)
    return jsonify(result)


def load_design(name):
    """Load JOB_FILE into MeerK40t and describe it for the page. Returns (result, error, http_code)."""
    out = mk("element* delete", BASE_OPS, f"load {JOB_FILE}", settle=1.0, limit=45, until="File loaded")
    if "File loaded" not in out:
        return None, ("The laser software could not read this file. "
                      "Try exporting it again as a plain SVG."), 400
    op_text = mk("operations", settle=0.5).split("Operations:")[-1]
    fix = _min_speed_cmds(op_text)
    if fix:
        mk(*fix, settle=0.4)
        op_text = mk("operations", settle=0.5).split("Operations:")[-1]
    ops = parse_operations(op_text)
    counts = op_contents(mk("tree list", settle=0.5))
    listed = [l for l in op_text.splitlines() if re.match(r"^\s*\d+:", l)]
    if (listed and not ops) or (ops and not counts):
        # MeerK40t answered, but not in the format this page understands (e.g. after an update)
        return None, ("The Pi couldn't read the laser software's list of steps. "
                      "The drawing is probably fine: this needs a fix on the Pi."), 500
    for op in ops:
        op["parts"] = counts.get(op["index"], 0)
    ops = [op for op in ops if op["parts"] > 0]
    if not ops:
        return None, ("Nothing in this drawing will be lasered. Make the lines red (cut) "
                      "or blue (engrave lines), or fill shapes with black (engrave fill)."), 400
    odd = sorted({op["color"] for op in ops if op.get("color") and op["color"].lower() not in BASE_COLORS})
    warnings = []
    if odd:
        warnings.append("Some lines aren't pure red, blue or black, so they got their own row in step 2. "
                        "Check its settings, or recolour them in your drawing app.")
    return dict(ops=ops, size=svg_size_mm(JOB_FILE), bbox=drawing_bbox(JOB_FILE), bed=list(bed_size()),
                name=name, warnings=warnings), None, 200


def drawing_bbox(svg_path):
    """Where the drawing itself sits on the bed, [x, y, width, height] in mm, or None.
    Uses the same SVG reader as MeerK40t, so it matches where the laser will go."""
    try:
        from meerk40t.svgelements import SVG
        bb = SVG.parse(svg_path, reify=True, ppi=96).bbox()
    except Exception:
        return None
    if not bb:
        return None
    k = 25.4 / 96
    x0, y0, x1, y1 = (v * k for v in bb)
    return [round(x0, 2), round(y0, 2), round(x1 - x0, 2), round(y1 - y0, 2)]


# ---------------------------------------------------------------- moving / resizing on the bed
def read_place():
    try:
        with open(PLACE_FILE) as fh:
            p = json.load(fh)
        return {"x": float(p["x"]), "y": float(p["y"]), "scale": float(p["scale"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def clear_place():
    try:
        os.remove(PLACE_FILE)
    except OSError:
        pass


def place_cmds(place):
    """MeerK40t commands that resize the freshly loaded drawing, then put its top-left corner at x, y."""
    if not place:
        return ()
    cmds = []
    if abs(place["scale"] - 1) > 1e-4:
        cmds.append(f"element* scale {place['scale']:.5f} {place['scale']:.5f}")
    cmds.append(f"element* position {place['x']:.2f}mm {place['y']:.2f}mm")
    return tuple(cmds)


def clean_place(body):
    """A placement from the page, checked: the drawing has to stay on the bed. Returns (place, error)."""
    try:
        x, y, scale = float(body["x"]), float(body["y"]), float(body["scale"])
        w, h = float(body["w"]), float(body["h"])
    except (KeyError, TypeError, ValueError):
        return None, "The Pi didn't get a size and position it could read."
    if not all(math.isfinite(v) for v in (x, y, scale, w, h)) or not 0.02 <= scale <= 50 or w <= 0 or h <= 0:
        return None, "That size doesn't work. Try again."
    bw, bh = bed_size()
    if x < -0.5 or y < -0.5 or x + w > bw + 0.5 or y + h > bh + 0.5:
        return None, f"That goes past the edge of the bed ({bw} × {bh} mm)."
    return {"x": max(0.0, x), "y": max(0.0, y), "scale": scale}, None


@app.post("/api/place")
def place():
    reason = busy_reason()
    if reason:
        return jsonify(error=reason), 409
    if not os.path.exists(JOB_FILE):
        return jsonify(error="Upload a design first."), 409
    body = request.get_json(silent=True) or {}
    if body.get("reset"):
        clear_place()
        pl = None
    else:
        pl, error = clean_place(body)
        if error:
            return jsonify(error=error), 400
    out = mk("element* delete", BASE_OPS, f"load {JOB_FILE}", *place_cmds(pl),
             settle=1.0, limit=45, until="File loaded")
    if "File loaded" not in out:
        return jsonify(error="The laser software couldn't reload the design. Upload it again."), 500
    if pl:
        with open(PLACE_FILE, "w") as fh:
            json.dump(pl, fh)
    return jsonify(ok=True, place=pl)


def remember_design(result):
    """Keep a copy of a design that loaded fine, newest first; the same file sent again moves to the top."""
    with open(JOB_FILE, "rb") as fh:
        rid = hashlib.sha1(fh.read()).hexdigest()[:12]
    shutil.copyfile(JOB_FILE, os.path.join(RECENT_DIR, rid + ".svg"))
    meta = dict(id=rid, name=result["name"], size=result["size"], when=time.time())
    with open(os.path.join(RECENT_DIR, rid + ".json"), "w") as fh:
        json.dump(meta, fh)
    for old in recent_designs()[RECENT_KEEP:]:
        for ext in (".svg", ".json"):
            try:
                os.remove(os.path.join(RECENT_DIR, old["id"] + ext))
            except OSError:
                pass


def recent_designs():
    items = []
    for path in glob.glob(os.path.join(RECENT_DIR, "*.json")):
        try:
            with open(path) as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        if os.path.exists(os.path.join(RECENT_DIR, meta.get("id", "") + ".svg")):
            items.append(meta)
    return sorted(items, key=lambda m: m.get("when", 0), reverse=True)


@app.get("/api/recent")
def recent_list():
    return jsonify(designs=[dict(m, ago=round(time.time() - m.get("when", 0))) for m in recent_designs()])


@app.post("/api/recent/load")
def recent_load():
    reason = busy_reason()
    if reason:
        return jsonify(error=reason), 409
    rid = str((request.get_json(silent=True) or {}).get("id", ""))
    src = os.path.join(RECENT_DIR, rid + ".svg")
    if not re.fullmatch(r"[0-9a-f]{12}", rid) or not os.path.exists(src):
        return jsonify(error="That design isn't on the Pi anymore."), 404
    with open(os.path.join(RECENT_DIR, rid + ".json")) as fh:
        name = json.load(fh).get("name", "design.svg")
    shutil.copyfile(src, JOB_FILE)
    clear_place()
    result, error, code = load_design(name)
    if error:
        return jsonify(error=error), code
    remember_design(result)
    return jsonify(result)


def apply_settings(settings):
    with MK_LOCK:
        _apply_settings(settings)


def clean_settings(settings):
    """Only well-formed speed/passes entries from the page get through; anything odd is skipped."""
    good = []
    for s in settings if isinstance(settings, list) else []:
        if not isinstance(s, dict):
            continue
        try:
            i = int(s["index"])
            lo, hi = LIMITS.get(s.get("kind"), (1, 100))
            speed = float(s.get("speed", lo))
            passes = int(s.get("passes", 1))
        except (KeyError, TypeError, ValueError):
            continue
        if not 0 <= i < 100 or not math.isfinite(speed):
            continue
        good.append((i, max(lo, min(hi, speed)), max(1, min(5, passes)), s.get("on", True) is not False))
    return good


def _min_speed_cmds(op_text):
    """Commands that raise any too-slow operation up to its safe minimum."""
    cmds = []
    for op in parse_operations(op_text):
        lo = LIMITS.get(op["kind"], (1, 100))[0]
        if op["speed"] is not None and op["speed"] < lo:
            cmds.append(f"operation{op['index']} speed {lo}")
    return cmds


def _enforce_min_speeds():
    """Last check before burning: no operation may be slower than its safe minimum,
    even one the page didn't send a speed for."""
    cmds = _min_speed_cmds(_mk(("operations",), 0.5, 10, None).split("Operations:")[-1])
    if cmds:
        _mk(cmds, 0.4, 15.0, None)


def _apply_settings(settings):
    cmds = []
    for i, speed, passes, on in clean_settings(settings):
        cmds += [f"operation{i} speed {speed}", f"operation{i} passes {passes}"]
        if not on:
            cmds.append(f"operation{i} disable")  # e.g. "cut again only": the other steps are skipped
    if cmds:
        _mk(cmds, 0.4, 15.0, None)


@app.post("/api/outline")
def outline():
    reason = busy_reason()
    if reason:
        return jsonify(error=reason), 409
    mk("element* trace quick", settle=0.5)
    return jsonify(ok=True)


START_LOCK = threading.Lock()


@app.post("/api/start")
def start():
    if not START_LOCK.acquire(blocking=False):
        return jsonify(error="Another START is already being handled."), 409
    try:
        problems = preflight()
        if problems:
            return jsonify(error=problems[0], problems=problems), 409
        settings = (request.get_json(silent=True) or {}).get("settings")
        good = clean_settings(settings)
        if good and not any(on for *_, on in good):
            return jsonify(error="Everything is switched off in step 2. Turn on at least one row."), 409
        WATCH["slowest"] = min([sp for _, sp, _, on in good if on] or [5.0])
        PROBLEM["now"], STOPPED[0] = None, False
        with TRACK_LOCK:
            TRACK.update(name=None, started=None, estimate=None, done=None)
        note("START " + ", ".join(f"op{i} {sp}mm/s x{n}{'' if on else ' OFF'}" for i, sp, n, on in good))
        START.update(settings=settings, since=time.time(), error=None, cancel=False)
        START["thread"] = threading.Thread(target=_prepare_and_burn, daemon=True)
        START["thread"].start()  # preparing() is True from here on, so a second START is refused
        return jsonify(ok=True, preparing=True)
    finally:
        START_LOCK.release()


@app.errorhandler(OSError)
def mk_unreachable(e):
    """MeerK40t went away mid-request: answer in JSON so the page can show a real message."""
    return jsonify(error="The Pi's laser software isn't answering. Wait a minute and try again."), 503


@app.post("/api/stop")
def stop():
    note("STOP pressed")
    if not stop_now():
        return jsonify(error="The Pi couldn't confirm the laser stopped. "
                             "Turn the machine's power switch OFF now."), 500
    return jsonify(ok=True)


@app.post("/api/home")
def home():
    """Back to the corner. During a job the page asks first, then sends stop=true:
    the job is stopped, then the head goes to the corner."""
    reason = busy_reason()
    if reason:
        if not (request.get_json(silent=True) or {}).get("stop"):
            return jsonify(error=reason, busy=True), 409
        note("corner button pressed during a job: stopping it first")
        was_preparing = preparing()
        if not stop_now():
            return jsonify(error="The Pi couldn't stop the job. Turn the machine's power switch OFF now."), 500
        if was_preparing:
            return jsonify(ok=True, note="Stopped. The laser software is restarting: "
                                         "press the corner button again in a few seconds.")
    mk("home", settle=0.5)
    return jsonify(ok=True)


if __name__ == "__main__":
    threading.Thread(target=watchdog, name="watchdog", daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "80")), threaded=True)
