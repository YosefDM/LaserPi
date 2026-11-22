"""MeerK40t plugin for the laser page.

- 'jobinfo' console command: prints live job progress as one line, "JOBINFO {json}".
- Lets MeerK40t's console server reuse its port right after a restart.
"""
import json
import math
import socket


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

    @kernel.console_command("jobinfo", help="jobinfo : live job progress as JSON")
    def jobinfo(channel, _, **kwargs):
        try:
            channel("JOBINFO " + json.dumps(_jobinfo(kernel)))
        except Exception as e:  # always answer, so the laser page knows the info is missing
            channel("JOBINFO " + json.dumps({"jobs": None, "error": f"{type(e).__name__}: {e}"}))
