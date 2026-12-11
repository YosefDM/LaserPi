"""MeerK40t plugin for the laser page.

- 'jobinfo' console command: prints live job progress as one line, "JOBINFO {json}".
- Lets MeerK40t's console server reuse its port right after a restart.
- Keeps the M2 board from freezing mid-job on the Pi (see _patch_lihuiyu).
- Keeps MeerK40t's sender from falling asleep mid-job (see _wake_up_often).
- Watches the laser board's health (last packet it took, its status, USB errors) for 'jobinfo'.
- Black box: keeps a running log of everything sent to the board in ~/diag/blackbox.log,
  so a freeze can be looked at afterwards, even after the machine was switched off.
- Headless rasterizer ('render-op/make_raster'): MeerK40t's built-in rasterizer only loads
  with wxPython, so headless installs silently dropped black-fill (Raster) operations.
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


_MAX_RASTER_PIXELS = 100_000_000


def _color_gray_alpha(color):
    """Return (lum_0_255, alpha_0_255) for a visible MeerK40t Color, or None."""
    if color is None or getattr(color, "value", None) is None:
        return None
    alpha = getattr(color, "alpha", 255)
    if alpha is None or alpha <= 0:
        return None
    lum = int(round(0.299 * int(color.red) + 0.587 * int(color.green) + 0.114 * int(color.blue)))
    lum = max(0, min(255, lum))
    return lum, max(0, min(255, int(alpha)))


def _signed_area(xs, ys):
    n = len(xs)
    s = 0.0
    for i in range(n):
        j = (i + 1) % n
        s += xs[i] * ys[j] - xs[j] * ys[i]
    return 0.5 * s


def _make_raster(
    nodes,
    bounds,
    width=None,
    height=None,
    bitmap=False,
    step_x=1,
    step_y=1,
    keep_ratio=False,
):
    """Headless replacement for MeerK40t's wxPython LaserRender.make_raster.

    Renders vector shapes (with even-odd and non-zero fill rules, plus strokes)
    and embedded images directly to a Pillow grayscale ("L") Image on a white
    background using per-node bounding boxes so large or many-path designs stay
    fast and within a 1 GB Raspberry Pi's RAM.
    """
    if bounds is None:
        return None
    import numpy as np
    from PIL import Image, ImageDraw
    from meerk40t.svgelements import Matrix

    if step_x == 0:
        step_x = 1
    if step_y == 0:
        step_y = 1

    _nodes = [nodes] if not isinstance(nodes, (tuple, list)) else list(nodes)
    x_min = float("inf")
    y_min = float("inf")
    x_max = -float("inf")
    y_max = -float("inf")
    for item in _nodes:
        bb = getattr(item, "paint_bounds", None)
        if bb is None:
            bb = getattr(item, "bounds", None)
        if bb is None:
            continue
        if bb[0] < x_min:
            x_min = bb[0]
        if bb[1] < y_min:
            y_min = bb[1]
        if bb[2] > x_max:
            x_max = bb[2]
        if bb[3] > y_max:
            y_max = bb[3]
    if not (math.isfinite(x_min) and math.isfinite(y_min) and math.isfinite(x_max) and math.isfinite(y_max)):
        x_min, y_min, x_max, y_max = bounds

    raster_width = max(x_max - x_min, 1.0)
    raster_height = max(y_max - y_min, 1.0)
    if width is None:
        width = raster_width / step_x
    if height is None:
        height = raster_height / step_y
    width = max(abs(width), 1.0) * (-1.0 if width < 0 else 1.0)
    height = max(abs(height), 1.0) * (-1.0 if height < 0 else 1.0)
    w = max(int(math.ceil(abs(width))), 1)
    h = max(int(math.ceil(abs(height))), 1)
    if w * h > _MAX_RASTER_PIXELS:
        raise MemoryError("Raster too large.")

    scale_x = width / raster_width if raster_width else 1.0
    scale_y = height / raster_height if raster_height else 1.0
    if keep_ratio:
        scale_x = min(scale_x, scale_y)
        scale_y = scale_x

    matrix = Matrix()
    matrix.post_translate(-x_min, -y_min)
    matrix.post_scale(scale_x, scale_y)
    if scale_y < 0:
        matrix.pre_translate(0, -raster_height)
    if scale_x < 0:
        matrix.pre_translate(-raster_width, 0)

    canvas = Image.new("L", (w, h), 255)
    draw = ImageDraw.Draw(canvas)
    avg_scale = 0.5 * (abs(scale_x) + abs(scale_y))

    for node in _nodes:
        ntype = getattr(node, "type", "")
        if ntype in ("elem image", "image raster"):
            src = getattr(node, "active_image", None) or getattr(node, "image", None)
            if src is None:
                continue
            total = Matrix(getattr(node, "matrix", Matrix()))
            total.post_cat(matrix)
            sw_src, sh_src = src.size
            corners = [
                total.point_in_matrix_space((0, 0)),
                total.point_in_matrix_space((sw_src, 0)),
                total.point_in_matrix_space((sw_src, sh_src)),
                total.point_in_matrix_space((0, sh_src)),
            ]
            ix0 = max(0, int(math.floor(min(c.x for c in corners))))
            iy0 = max(0, int(math.floor(min(c.y for c in corners))))
            ix1 = min(w, int(math.ceil(max(c.x for c in corners))))
            iy1 = min(h, int(math.ceil(max(c.y for c in corners))))
            if ix1 <= ix0 or iy1 <= iy0:
                continue
            local = Matrix(total)
            local.post_translate(-ix0, -iy0)
            try:
                inv = Matrix(local)
                inv.inverse()
            except Exception:
                continue
            warped = src.convert("LA").transform(
                (ix1 - ix0, iy1 - iy0),
                Image.Transform.AFFINE,
                (inv.a, inv.c, inv.e, inv.b, inv.d, inv.f),
                resample=Image.Resampling.BILINEAR,
            )
            wl, wa = warped.split()
            canvas.paste(wl, (ix0, iy0), wa)
            continue

        as_geom = getattr(node, "as_geometry", None)
        if as_geom is None:
            continue
        geom = as_geom()
        if geom is None or len(geom) == 0:
            continue
        geom = geom.as_transformed(matrix)
        subpaths = []
        nx0, ny0, nx1, ny1 = w, h, 0, 0
        for sub in geom.as_contiguous():
            pts_c = list(sub.as_equal_interpolated_points(distance=1.5))
            if len(pts_c) >= 2:
                xs = [p.real for p in pts_c]
                ys = [p.imag for p in pts_c]
                subpaths.append((xs, ys))
                nx0 = min(nx0, int(math.floor(min(xs))) - 1)
                ny0 = min(ny0, int(math.floor(min(ys))) - 1)
                nx1 = max(nx1, int(math.ceil(max(xs))) + 2)
                ny1 = max(ny1, int(math.ceil(max(ys))) + 2)
        if not subpaths:
            continue
        nx0 = max(0, nx0)
        ny0 = max(0, ny0)
        nx1 = min(w, nx1)
        ny1 = min(h, ny1)
        if nx1 <= nx0 or ny1 <= ny0:
            continue

        fill_info = _color_gray_alpha(getattr(node, "fill", None))
        if fill_info is not None:
            lum, alpha = fill_info
            if len(subpaths) == 1 and alpha >= 255:
                xs, ys = subpaths[0]
                if len(xs) >= 3:
                    draw.polygon(list(zip(xs, ys)), fill=lum)
            else:
                evenodd = getattr(node, "fillrule", 1) == 1
                nw, nh = nx1 - nx0, ny1 - ny0
                acc = np.zeros((nh, nw), dtype=np.uint8 if evenodd else np.int16)
                for xs, ys in subpaths:
                    if len(xs) < 3:
                        continue
                    bx0 = max(nx0, int(math.floor(min(xs))) - 1)
                    by0 = max(ny0, int(math.floor(min(ys))) - 1)
                    bx1 = min(nx1, int(math.ceil(max(xs))) + 2)
                    by1 = min(ny1, int(math.ceil(max(ys))) + 2)
                    if bx1 <= bx0 or by1 <= by0:
                        continue
                    sub_img = Image.new("L", (bx1 - bx0, by1 - by0), 0)
                    ImageDraw.Draw(sub_img).polygon(
                        [(x - bx0, y - by0) for x, y in zip(xs, ys)], fill=1
                    )
                    sub_arr = np.asarray(sub_img, dtype=np.uint8)
                    sy0, sy1 = by0 - ny0, by1 - ny0
                    sx0, sx1 = bx0 - nx0, bx1 - nx0
                    if evenodd:
                        acc[sy0:sy1, sx0:sx1] ^= sub_arr
                    else:
                        sign = 1 if _signed_area(xs, ys) >= 0 else -1
                        acc[sy0:sy1, sx0:sx1] += sign * sub_arr.astype(np.int16)
                mask_arr = (acc != 0).astype(np.uint8)
                if alpha >= 255:
                    mask_arr *= 255
                else:
                    mask_arr *= alpha
                canvas.paste(lum, (nx0, ny0), Image.fromarray(mask_arr, mode="L"))

        stroke_info = _color_gray_alpha(getattr(node, "stroke", None))
        if stroke_info is not None:
            lum, alpha = stroke_info
            raw_sw = getattr(node, "implied_stroke_width", None)
            if raw_sw is None:
                raw_sw = getattr(node, "stroke_width", 0) or 0
            sw = max(1, int(round(float(raw_sw) * avg_scale)))
            if alpha >= 255:
                for xs, ys in subpaths:
                    draw.line(list(zip(xs, ys)), fill=lum, width=sw, joint="curve")
            else:
                pad = sw + 2
                sx0 = max(0, nx0 - pad)
                sy0 = max(0, ny0 - pad)
                sx1 = min(w, nx1 + pad)
                sy1 = min(h, ny1 + pad)
                if sx1 > sx0 and sy1 > sy0:
                    smask = Image.new("L", (sx1 - sx0, sy1 - sy0), 0)
                    sdraw = ImageDraw.Draw(smask)
                    for xs, ys in subpaths:
                        sdraw.line(
                            [(x - sx0, y - sy0) for x, y in zip(xs, ys)],
                            fill=alpha,
                            width=sw,
                            joint="curve",
                        )
                    canvas.paste(lum, (sx0, sy0), smask)

    return canvas


def _cubic_1d_bounds(c0, c1, c2, c3):
    """Exact O(N) min/max of N 1D cubic Beziers on t in [0, 1]."""
    import numpy as np

    lo = np.minimum(c0, c3).copy()
    hi = np.maximum(c0, c3).copy()

    def _apply(idx, t):
        valid = (t > 0.0) & (t < 1.0) & np.isfinite(t)
        if not np.any(valid):
            return
        i = idx[valid]
        tv = t[valid]
        u = 1.0 - tv
        val = (
            (u * u * u) * c0[i]
            + 3.0 * tv * (u * u) * c1[i]
            + 3.0 * (tv * tv) * u * c2[i]
            + (tv * tv * tv) * c3[i]
        )
        lo[i] = np.minimum(lo[i], val)
        hi[i] = np.maximum(hi[i], val)

    a = 3.0 * (c3 - 3.0 * c2 + 3.0 * c1 - c0)
    b = 6.0 * (c0 - 2.0 * c1 + c2)
    c = 3.0 * (c1 - c0)

    linear = np.abs(a) < 1e-10
    if np.any(linear):
        lin_idx = np.flatnonzero(linear)
        bl = b[lin_idx]
        cl = c[lin_idx]
        with np.errstate(divide="ignore", invalid="ignore"):
            t_lin = np.where(np.abs(bl) > 1e-10, -cl / bl, -1.0)
        _apply(lin_idx, t_lin)

    quad = ~linear
    if np.any(quad):
        q_idx = np.flatnonzero(quad)
        aq = a[q_idx]
        bq = b[q_idx]
        cq = c[q_idx]
        disc = bq * bq - 4.0 * aq * cq
        ok = disc >= 0.0
        if np.any(ok):
            ok_idx = q_idx[ok]
            denom = 2.0 * aq[ok]
            sqrt_d = np.sqrt(disc[ok])
            with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
                t1 = (-bq[ok] + sqrt_d) / denom
                t2 = (-bq[ok] - sqrt_d) / denom
            _apply(ok_idx, t1)
            _apply(ok_idx, t2)

    return lo, hi


def _bbox_cubics_linear(self, cubic_segments):
    """O(N) replacement for MeerK40t's Geomstr._bbox_cubics_vectorized.

    MeerK40t 0.9.9100 concatenates every cubic's extrema t values into one flat
    array and broadcasts it against all N cubics (an N x 2N float64 matrix),
    which OOM-kills a 1 GB Raspberry Pi on Potrace / high-curve SVGs.
    """
    import numpy as np

    if len(cubic_segments) == 0:
        return np.array([]).reshape(0, 4)

    p0 = cubic_segments[:, 0]
    p1 = cubic_segments[:, 1]
    p2 = cubic_segments[:, 3]
    p3 = cubic_segments[:, 4]

    min_x, max_x = _cubic_1d_bounds(p0.real, p1.real, p2.real, p3.real)
    min_y, max_y = _cubic_1d_bounds(p0.imag, p1.imag, p2.imag, p3.imag)
    return np.column_stack([min_x, min_y, max_x, max_y])


def _patch_geomstr():
    """Replace MeerK40t's O(N^2) cubic bbox helper with the O(N) version."""
    from meerk40t.core.geomstr import Geomstr

    if getattr(Geomstr._bbox_cubics_vectorized, "_laserpi_patched", False):
        return
    _bbox_cubics_linear._laserpi_patched = True
    Geomstr._bbox_cubics_vectorized = _bbox_cubics_linear


def plugin(kernel, lifecycle=None):
    if lifecycle == "preregister":
        _patch_tcp_server()
    if lifecycle != "register":
        return
    _patch_tcp_server()
    _patch_lihuiyu()
    _patch_health()
    _patch_geomstr()
    raster_added = False
    if kernel.root.lookup("render-op/make_raster") is None:
        kernel.root.register("render-op/make_raster", _make_raster)
        raster_added = True
    BLACKBOX.add("start", f"MeerK40t {_mk_version()} started, laserpi fixes " +
                 ("on" if _patches_on() else "MISSING") +
                 (", headless raster on" if raster_added else "") +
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
