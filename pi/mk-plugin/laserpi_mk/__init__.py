"""MeerK40t plugin for the laser page.

- 'jobinfo' console command: prints live job progress as one line, "JOBINFO {json}".
- Lets MeerK40t's console server reuse its port right after a restart.
- Keeps the M2 board from freezing mid-job on the Pi (see _patch_lihuiyu).
- Keeps MeerK40t's sender from falling asleep mid-job (see _wake_up_often).
"""
import json
import math
import socket
import time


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


def _jobinfo(kernel):
    device = kernel.device
    ctrl = getattr(device, "controller", None)
    try:
        buffered = len(ctrl)  # bytes still waiting to go to the laser board
    except Exception:
        buffered = None
    return {
        "jobs": [_job(job) for job in list(device.spooler.queue)],
        "buffered": buffered,
        "mock": bool(getattr(device, "mock", False)),
        "controller": str(getattr(ctrl, "state", "")),
        "laser_status": str(getattr(device, "laser_status", "")),
    }


def plugin(kernel, lifecycle=None):
    if lifecycle == "preregister":
        _patch_tcp_server()
    if lifecycle != "register":
        return
    _patch_tcp_server()
    _patch_lihuiyu()

    @kernel.console_command("jobinfo", help="jobinfo : live job progress as JSON")
    def jobinfo(channel, _, **kwargs):
        try:
            channel("JOBINFO " + json.dumps(_jobinfo(kernel)))
        except Exception as e:  # always answer, so the laser page knows the info is missing
            channel("JOBINFO " + json.dumps({"jobs": None, "error": f"{type(e).__name__}: {e}"}))
