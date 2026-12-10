"""MeerK40t plugin for the laser page.

- 'jobinfo' console command: prints live job progress as one line, "JOBINFO {json}".
- Lets MeerK40t's console server reuse its port right after a restart.
- Keeps the M2 board from freezing mid-job on the Pi (see _patch_lihuiyu).
- Keeps MeerK40t's sender from falling asleep mid-job (see _wake_up_often).
- Watches the laser board's health (last packet it took, its status, USB errors) for 'jobinfo'.
- Black box: keeps a running log of everything sent to the board in ~/diag/blackbox.log,
  so a freeze can be looked at afterwards, even after the machine was switched off.
"""
import collections
import json
import math
import os
import socket
import threading
import time

BOARD_BUSY = 238
MK_TESTED = "0.9.9100"  # the fixes below patch MeerK40t's insides; this is the version they were tested on


def _mk_version():
    try:
        from importlib.metadata import version
        return version("meerk40t")
    except Exception:
        return "unknown"


def _num(v, nd=1):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(v) or math.isinf(v):
        return None
    return round(v, nd)


class _ReusableSocketModule:
    """Stands in for the socket module inside MeerK40t's TCP server so its listening socket
    can reuse the port right after a restart. Without this, a restart can leave the console
    port dead (bind fails once and MeerK40t never retries)."""

    def __getattr__(self, name):
        return getattr(socket, name)

    @staticmethod
    def socket(*args, **kwargs):
        s = socket.socket(*args, **kwargs)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return s


def _patch_tcp_server():
    try:
        from meerk40t.network import tcp_server
    except ImportError:
        return
    if not isinstance(tcp_server.socket, _ReusableSocketModule):
        tcp_server.socket = _ReusableSocketModule()


_ENDS = (b"-", b"*", b"&", b"!", b"#", b"%", b"\x18")
_WAKE_SECS = 0.1


def _wake_up_often(ctrl):
    """MeerK40t's sender checks "is there data?" and then goes to sleep until it's told new data
    arrived. If the data arrives in between, the wake-up call is missed and it sleeps forever,
    with the job frozen halfway (the slow Pi makes this common). Fix: never sleep longer than
    a tenth of a second, so it always looks again."""
    cond = getattr(ctrl, "_loop_cond", None)
    if cond is None or getattr(cond, "_laserpi_timed", False):
        return
    plain_wait = cond.wait

    def wait(timeout=None):
        return plain_wait(_WAKE_SECS if timeout is None else timeout)

    cond.wait = wait
    cond._laserpi_timed = True


_HOLD_SECS = 0.3


class BlackBox:
    """A running log of what went to the laser board, written to disk every second.
    Repeated identical board answers are counted instead of written one by one."""

    def __init__(self, folder, max_bytes=2_000_000):
        self.folder, self.max_bytes = folder, max_bytes
        self.path = os.path.join(folder, "blackbox.log")
        self.lock = threading.Lock()
        self.lines = collections.deque(maxlen=50_000)
        self.last_status, self.repeats = None, 0
        self.thread = None

    def add(self, kind, text=""):
        stamp = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
        with self.lock:
            self._flush_repeats()
            self.lines.append(f"{stamp} {kind} {text}".rstrip())
        self._start()

    def status(self, code):
        with self.lock:
            if code == self.last_status:
                self.repeats += 1
                return
            self._flush_repeats()
            self.last_status = code
            stamp = time.strftime("%H:%M:%S")
            self.lines.append(f"{stamp} board {code} {_STATUS_NAMES.get(code, '')}".rstrip())
        self._start()

    def _flush_repeats(self):
        if self.repeats >= 5:  # a few repeats between packets are normal; long runs of them matter
            self.lines.append(f"{time.strftime('%H:%M:%S')}   (same answer x{self.repeats})")
        self.repeats = 0

    def _start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._writer, name="laserpi-blackbox", daemon=True)
            self.thread.start()

    def write_now(self):
        with self.lock:
            self._flush_repeats()
            lines = list(self.lines)
            self.lines.clear()
        if not lines:
            return
        try:
            os.makedirs(self.folder, exist_ok=True)
            if os.path.exists(self.path) and os.path.getsize(self.path) > self.max_bytes:
                os.replace(self.path, os.path.join(self.folder, "blackbox.1.log"))
            with open(self.path, "a") as f:
                f.write("\n".join(lines) + "\n")
        except OSError:
            pass  # a full or read-only disk must never stop the laser

    def _writer(self):
        while True:
            time.sleep(1.0)
            self.write_now()


_STATUS_NAMES = {206: "ok", 207: "rejected", 236: "finished", 238: "busy", 239: "power"}
BLACKBOX = BlackBox(os.path.expanduser("~/diag"))


def _patch_health():
    """Record when the board last took a packet, what it last answered, and USB errors.
    The laser page uses these to tell a slow job from a frozen board."""
    try:
        from meerk40t.lihuiyu import controller as ctl
    except ImportError:
        return
    cls = ctl.LihuiyuController
    if getattr(cls, "_laserpi_health", False):
        return
    send, update_status, update_state = cls._send_and_confirm_packet, cls.update_status, cls.update_state

    def patched_send(self, packet, default_checksum):
        try:
            ok = send(self, packet, default_checksum)
        except Exception as e:
            _error(self, e)
            raise
        if packet:
            text = packet.decode("latin-1", "replace")
            if ok:
                self._laserpi_last_packet = time.monotonic()
                BLACKBOX.add("sent", text)
            else:
                BLACKBOX.add("NOT TAKEN", text)
        return ok

    def patched_status(self):
        try:
            update_status(self)
        except Exception as e:
            _error(self, e)
            raise
        st = getattr(self, "_status", None)
        code = st[1] if st is not None and len(st) > 1 else None
        now = time.monotonic()
        if code != getattr(self, "_laserpi_status", None):
            self._laserpi_status_since = now
        self._laserpi_status, self._laserpi_status_at = code, now
        BLACKBOX.status(code)

    def patched_state(self, state):
        if state != getattr(self, "state", None):
            BLACKBOX.add("sender", str(state))
        return update_state(self, state)

    cls._send_and_confirm_packet = patched_send
    cls.update_status = patched_status
    cls.update_state = patched_state
    cls._laserpi_health = True


def _error(ctrl, e):
    errors = getattr(ctrl, "_laserpi_errors", None)
    if errors is None:
        errors = ctrl._laserpi_errors = collections.deque(maxlen=50)
    errors.append(time.monotonic())
    BLACKBOX.add("USB ERROR", f"{type(e).__name__}: {e}")


def _board(ctrl):
    """How the laser board is doing, in seconds since things happened (None = never)."""
    now = time.monotonic()

    def ago(attr):
        t = getattr(ctrl, attr, None)
        return None if t is None else round(now - t, 1)
    errors = getattr(ctrl, "_laserpi_errors", None) or ()
    cls = type(ctrl)
    return {
        "since_packet": ago("_laserpi_last_packet"),
        "status": getattr(ctrl, "_laserpi_status", None),
        "status_for": ago("_laserpi_status_since"),
        "status_age": ago("_laserpi_status_at"),
        "errors_10s": sum(1 for t in errors if now - t < 10),
        "since_error": round(now - errors[-1], 1) if errors else None,
        "patched": bool(getattr(cls, "_laserpi_patched", False) and getattr(cls, "_laserpi_health", False)),
    }


def _patch_lihuiyu():
    """On the Pi, MeerK40t writes a job a few bytes at a time, and its sender doesn't wait:
    it pads whatever is there with 'F' to a full 30-byte packet and sends it. That cuts commands
    in half (e.g. 'L', then F padding, then 'a'), and the M2 board freezes on it, saying
    "busy" forever. Fix: while the job is still being written, wait for a full packet.
    Short pieces still go out once nothing new has arrived for a moment (end of a job),
    and anything ending in a line break or a pipe command (STOP, home, ...) goes at once."""
    try:
        from meerk40t.lihuiyu import controller as ctl
    except ImportError:
        return
    cls = ctl.LihuiyuController
    if getattr(cls, "_laserpi_patched", False):
        return
    write, extract = cls.write, cls._extract_packet_from_buffer
    realtime_write = cls.realtime_write
    size = getattr(ctl, "PACKET_SIZE", 30)

    def patched_write(self, data):
        self._laserpi_last_write = time.monotonic()
        _wake_up_often(self)
        return write(self, data)

    def patched_realtime_write(self, data):
        _wake_up_often(self)
        return realtime_write(self, data)

    def patched_extract(self, buffer):
        if (len(buffer) < size and b"\n" not in buffer and not buffer.endswith(_ENDS)
                and time.monotonic() - getattr(self, "_laserpi_last_write", 0) < _HOLD_SECS):
            time.sleep(0.005)
            return b"", 0, None, True  # send nothing yet; the rest of this command is coming
        return extract(self, buffer)

    cls.write, cls._extract_packet_from_buffer = patched_write, patched_extract
    cls.realtime_write = patched_realtime_write
    cls._laserpi_patched = True


def _patches_on():
    try:
        from meerk40t.lihuiyu import controller as ctl
    except ImportError:
        return False
    cls = ctl.LihuiyuController
    return bool(getattr(cls, "_laserpi_patched", False) and getattr(cls, "_laserpi_health", False))


def _job(job):
    loops = getattr(job, "loops", 1)
    item = {
        "label": str(getattr(job, "label", "") or ""),
        "status": str(getattr(job, "status", "")),
        "steps_done": int(getattr(job, "steps_done", 0) or 0),
        "steps_total": int(getattr(job, "steps_total", 0) or 0),
        "pass_done": int(getattr(job, "loops_executed", 0) or 0),
        "passes": -1 if isinstance(loops, float) and math.isinf(loops) else int(loops or 1),
    }
    try:
        item["elapsed"] = _num(job.elapsed_time())
    except Exception:
        item["elapsed"] = None
    try:
        item["estimate"] = _num(job.estimate_time())
    except Exception:
        item["estimate"] = None
    return item


def _board_check(ctrl):
    """Ask the laser board how it is, when nothing else is talking to it.
    MeerK40t only talks to the board during jobs, so without this the Pi can't tell
    a healthy idle board from a dead one. Returns "ok", "busy" (a job is using the USB), or "fail"."""
    cond = getattr(ctrl, "_loop_cond", None)
    if cond is None:
        return "fail"
    with cond:  # the sender can't start sending while we hold this
        waiting = sum(len(getattr(ctrl, n, b"")) for n in ("_buffer", "_realtime_buffer", "_queue", "_preempt"))
        # Data waiting = a job is using the board. "wait" = the sender is asking the board itself
        # (end of a job). Otherwise the sender is idle: it only ever sends from those buffers.
        if waiting or str(getattr(ctrl, "state", "")) == "wait":
            return "busy"
        try:
            ctrl.open()
            ctrl.update_status()
        except Exception as e:
            if not getattr(type(ctrl), "_laserpi_health", False):
                _error(ctrl, e)  # (the patched update_status records it itself)
            return "fail"
    return "ok"


def _jobinfo(kernel):
    device = kernel.device
    ctrl = getattr(device, "controller", None)
    try:
        buffered = len(ctrl)  # bytes still waiting to go to the laser board
    except Exception:
        buffered = None
    try:
        board = _board(ctrl) if ctrl is not None else None
    except Exception:
        board = None
    return {
        "jobs": [_job(job) for job in list(device.spooler.queue)],
        "buffered": buffered,
        "mock": bool(getattr(device, "mock", False)),
        "controller": str(getattr(ctrl, "state", "")),
        "laser_status": str(getattr(device, "laser_status", "")),
        "board": board,
    }


def plugin(kernel, lifecycle=None):
    if lifecycle == "preregister":
        _patch_tcp_server()
    if lifecycle != "register":
        return
    _patch_tcp_server()
    _patch_lihuiyu()
    _patch_health()
    BLACKBOX.add("start", f"MeerK40t {_mk_version()} started, laserpi fixes " +
                 ("on" if _patches_on() else "MISSING") +
                 ("" if _mk_version() == MK_TESTED else f" (WARNING: fixes were tested on {MK_TESTED})"))

    @kernel.console_command("blackbox", help="blackbox <note> : add a note to the black box log")
    def blackbox(channel, _, remainder=None, **kwargs):
        note = (remainder or "").strip()
        if note:
            BLACKBOX.add("note", note)
        BLACKBOX.write_now()
        channel("BLACKBOX " + BLACKBOX.path)

    @kernel.console_command("boardcheck", help="boardcheck : ask the laser board how it is (only when idle)")
    def boardcheck(channel, _, **kwargs):
        try:
            ctrl = getattr(kernel.device, "controller", None)
            result = _board_check(ctrl) if ctrl is not None else "fail"
        except Exception as e:
            result = f"fail {type(e).__name__}"
        channel("BOARDCHECK " + result)

    @kernel.console_command("jobinfo", help="jobinfo : live job progress as JSON")
    def jobinfo(channel, _, **kwargs):
        try:
            channel("JOBINFO " + json.dumps(_jobinfo(kernel)))
        except Exception as e:  # always answer, so the laser page knows the info is missing
            channel("JOBINFO " + json.dumps({"jobs": None, "error": f"{type(e).__name__}: {e}"}))
