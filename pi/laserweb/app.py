#!/usr/bin/env python3
"""Laser control page for the K40-style laser (M2 Nano board) via MeerK40t.

MeerK40t runs as a separate background service with its console server on
127.0.0.1:2323. This page sends it plain console commands.
"""
import configparser
import glob
import json
import os
import re
import socket
import subprocess
import threading
import time
import xml.etree.ElementTree as ET

from flask import Flask, jsonify, request, send_file

MK_HOST, MK_PORT = "127.0.0.1", 2323
JOB_DIR = os.path.expanduser("~/jobs")
JOB_FILE = os.path.join(JOB_DIR, "current.svg")
BED_W, BED_H = 600, 400  # mm
MK_CFG = os.path.expanduser("~/.config/MeerK40t/MeerK40t.cfg")

# Safe limits for the speed boxes (mm/s)
LIMITS = {
    "Cut": (1, 100),
    "Engrave": (1, 140),
    "Raster": (10, 500),
    "Image": (10, 500),
}

app = Flask(__name__)
os.makedirs(JOB_DIR, exist_ok=True)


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


def practice_mode():
    """True when MeerK40t pretends to send jobs (the laser never fires)."""
    c, dev = mk_device()
    return c.get(dev, "mock", fallback="False") == "True"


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


def job_running():
    if MK_LOCK.locked():
        info = LAST_INFO[0]  # never wait behind an upload: answer from the last check
        return bool(info["jobs"]) if info is not None else LAST_BUSY[0]
    info = job_info()
    LAST_BUSY[0] = bool(info["jobs"]) if info is not None else _job_running()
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


# START prepares the job in the background: designs with fill can take a minute or more to plan.
START = {"thread": None, "since": 0.0, "error": None, "cancel": False}


def preparing():
    t = START["thread"]
    return t is not None and t.is_alive()


def _prepare_and_burn():
    try:
        with MK_LOCK:
            out = _mk(("element* delete", f"load {JOB_FILE}"), 1.0, 120, "File loaded",
                      abort=lambda: START["cancel"])
            if START["cancel"]:
                return
            if "File loaded" not in out:
                START["error"] = "The laser software couldn't read the design. Upload it again."
                return
            _apply_settings(START["settings"])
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


def stop_now():
    """STOP never waits in line behind other work: it gets its own connection."""
    if preparing():
        # Nothing is lasering yet. Restarting the laser software is the only sure way to
        # cancel a half-prepared job, so it can't start by itself a minute from now.
        START["cancel"] = True
        try:
            _mk(("estop",), 0.3, 2, None)  # in case the job slipped into the queue just now
        except OSError:
            pass
        subprocess.Popen(["sudo", "-n", "systemctl", "restart", "meerk40t"])
        return
    _mk(("estop",), 0.5, 5, None)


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
    if not practice_mode() and not laser_plugged_in():
        problems.append("The laser isn't plugged in to the Pi. Plug in its USB cable, "
                        "or switch to Practice mode.")
    return problems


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
            v = open(os.path.join(d, "idVendor")).read().strip()
            p = open(os.path.join(d, "idProduct")).read().strip()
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
    try:
        root = ET.parse(svg_path).getroot()
    except ET.ParseError:
        return None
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
            job = job_progress(LAST_INFO[0]) if busy else None
        except OSError:
            alive = False
    prep = preparing()
    return jsonify(software=alive, laser=laser_plugged_in(), busy=busy or prep, job=job,
                   preparing=prep, prep_secs=round(time.time() - START["since"]) if prep else None,
                   start_error=START["error"],
                   has_design=os.path.exists(JOB_FILE), practice=practice_mode())


@app.post("/api/mode")
def mode():
    """Switch between practice (laser never fires) and real mode."""
    want = bool((request.get_json(silent=True) or {}).get("practice"))
    if not mk_alive():
        return jsonify(error="The laser software is still starting. Try again in a minute."), 503
    if job_running():
        return jsonify(error="Wait for the job to finish (or press STOP) before switching."), 409
    _, dev = mk_device()
    mk("usb_disconnect", f"set -p {dev} mock {want}", "flush", settle=0.8)
    now = practice_mode()
    if now != want:
        return jsonify(error="Couldn't switch modes. Try again."), 500
    return jsonify(practice=now)


@app.get("/api/design.svg")
def design():
    return send_file(JOB_FILE, mimetype="image/svg+xml", max_age=0)


@app.post("/api/upload")
def upload():
    if preparing():
        return jsonify(error="Wait: a job is being prepared. Press STOP to cancel it."), 409
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith(".svg"):
        return jsonify(error="Please choose an SVG file (it should end in .svg)."), 400
    f.save(JOB_FILE)
    out = mk("element* delete", f"load {JOB_FILE}", settle=1.0, limit=60, until="File loaded")
    if "File loaded" not in out:
        return jsonify(error="The laser software could not read this file. "
                             "Try exporting it again as a plain SVG."), 400
    ops = parse_operations(mk("operations", settle=0.5).split("Operations:")[-1])
    counts = op_contents(mk("tree list", settle=0.5))
    for op in ops:
        op["parts"] = counts.get(op["index"], 0)
    ops = [op for op in ops if op["parts"] > 0]
    if not ops:
        return jsonify(error="Nothing in this drawing will be lasered. Make the lines red (cut) "
                             "or blue (engrave lines), or fill shapes with black (engrave fill)."), 400
    size = svg_size_mm(JOB_FILE)
    return jsonify(ops=ops, size=size, bed=[BED_W, BED_H])


def apply_settings(settings):
    with MK_LOCK:
        _apply_settings(settings)


def _apply_settings(settings):
    cmds = []
    for s in settings or []:
        kind = s.get("kind")
        lo, hi = LIMITS.get(kind, (1, 100))
        speed = max(lo, min(hi, float(s.get("speed", lo))))
        passes = max(1, min(5, int(s.get("passes", 1))))
        i = int(s["index"])
        cmds += [f"operation{i} speed {speed}", f"operation{i} passes {passes}"]
    if cmds:
        _mk(cmds, 0.4, 15.0, None)


@app.post("/api/outline")
def outline():
    if preparing():
        return jsonify(error="Wait: a job is being prepared. Press STOP to cancel it."), 409
    mk("element* trace quick", settle=0.5)
    return jsonify(ok=True)


@app.post("/api/start")
def start():
    problems = preflight()
    if problems:
        return jsonify(error=problems[0], problems=problems), 409
    START.update(settings=(request.get_json(silent=True) or {}).get("settings"),
                 since=time.time(), error=None, cancel=False)
    START["thread"] = threading.Thread(target=_prepare_and_burn, daemon=True)
    START["thread"].start()
    return jsonify(ok=True, preparing=True)


@app.errorhandler(OSError)
def mk_unreachable(e):
    """MeerK40t went away mid-request: answer in JSON so the page can show a real message."""
    return jsonify(error="The Pi's laser software isn't answering. Wait a minute and try again."), 503


@app.post("/api/stop")
def stop():
    stop_now()
    return jsonify(ok=True)


@app.post("/api/home")
def home():
    if preparing():
        return jsonify(error="Wait: a job is being prepared. Press STOP to cancel it."), 409
    mk("home", settle=0.5)
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "80")), threaded=True)
