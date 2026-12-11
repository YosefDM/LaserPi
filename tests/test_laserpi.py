"""Edge-case tests for the Pi web app (run: python3 -m unittest discover -s tests)."""
import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "pi", "laserweb"))
import app  # noqa: E402


class PracticeMode(unittest.TestCase):
    """The laser must never be treated as REAL unless 'mock = False' was positively read."""

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".cfg", delete=False)
        self.old_cfg, app.MK_CFG = app.MK_CFG, self.tmp.name
        self.old_info, app.LAST_INFO[0] = app.LAST_INFO[0], None

    def tearDown(self):
        app.MK_CFG, app.LAST_INFO[0] = self.old_cfg, self.old_info
        os.unlink(self.tmp.name)

    def write(self, text):
        with open(self.tmp.name, "w") as f:
            f.write(text)

    def test_missing_file_is_unknown_not_real(self):
        os.unlink(self.tmp.name); open(self.tmp.name, "w").close()
        self.assertIsNone(app.practice_mode())

    def test_missing_section_is_unknown(self):
        self.write("[/]\nactivated_device = lhystudios1\n")
        self.assertIsNone(app.practice_mode())

    def test_missing_option_is_unknown(self):
        self.write("[/]\nactivated_device = lhystudios1\n[lhystudios1]\nlabel = M2\n")
        self.assertIsNone(app.practice_mode())

    def test_explicit_values(self):
        self.write("[/]\nactivated_device = d\n[d]\nmock = True\n")
        self.assertIs(app.practice_mode(), True)
        self.write("[/]\nactivated_device = d\n[d]\nmock = False\n")
        self.assertIs(app.practice_mode(), False)

    def test_live_value_wins(self):
        self.write("[/]\nactivated_device = d\n[d]\nmock = False\n")
        app.LAST_INFO[0] = {"jobs": [], "mock": True}
        self.assertIs(app.practice_mode(), True)


class SvgSize(unittest.TestCase):
    def size(self, attrs):
        with tempfile.NamedTemporaryFile("w", suffix=".svg", delete=False) as f:
            f.write(f'<svg xmlns="http://www.w3.org/2000/svg" {attrs}></svg>')
        try:
            return app.svg_size_mm(f.name)
        finally:
            os.unlink(f.name)

    def test_normal(self):
        self.assertEqual(self.size('width="100mm" height="50mm"'), [100.0, 50.0])

    def test_bad_numbers_dont_crash(self):
        self.assertIsNone(self.size('width="1.2.3mm" height="5mm"'))
        self.assertIsNone(self.size('viewBox="0 0 a b"'))

    def test_not_xml(self):
        with tempfile.NamedTemporaryFile("w", suffix=".svg", delete=False) as f:
            f.write("not xml at all")
        try:
            self.assertIsNone(app.svg_size_mm(f.name))
        finally:
            os.unlink(f.name)


class Settings(unittest.TestCase):
    def test_garbage_is_skipped(self):
        bad = [None, "x", {}, {"index": "a"}, {"index": 1, "speed": "fast"},
               {"index": 1, "speed": float("nan")}, {"index": 500, "speed": 10}]
        self.assertEqual(app.clean_settings(bad), [])
        self.assertEqual(app.clean_settings("not a list"), [])

    def test_limits_applied(self):
        got = app.clean_settings([{"index": 2, "kind": "Cut", "speed": 1000, "passes": 99}])
        self.assertEqual(got, [(2, 100, 5, True)])


class Watchdog(unittest.TestCase):
    """Tells a slow job from a frozen board, and never stops a healthy one."""

    def setUp(self):
        app.WATCH["slowest"] = 10.0

    def info(self, **board):
        return {"jobs": [], "buffered": 0, "laser_status": "active", "board": board}

    def test_healthy_job_is_left_alone(self):
        self.assertIsNone(app.check_board(self.info(since_packet=0.5, status=206, status_for=1, status_age=0.1), 30))

    def test_long_slow_move_is_not_a_freeze(self):
        # busy for a minute at 10 mm/s: one long line could honestly take that long
        self.assertIsNone(app.check_board(self.info(since_packet=60, status=238, status_for=60, status_age=0.1), 90))

    def test_board_busy_far_too_long_is_a_freeze(self):
        self.assertEqual(app.check_board(self.info(since_packet=200, status=238, status_for=200, status_age=0.1), 300),
                         ("frozen", True))

    def test_usb_errors_mean_board_lost(self):
        self.assertEqual(app.check_board(self.info(since_packet=15, status=238, errors_10s=6), 20), ("board_lost", False))
        # a few hiccups while packets still get through are normal
        self.assertIsNone(app.check_board(self.info(since_packet=1, status=206, status_age=0.1, errors_10s=6), 20))

    def test_sender_asleep_with_data_waiting(self):
        i = self.info(since_packet=40, status=206, status_for=40, status_age=40)
        i["buffered"] = 901
        self.assertEqual(app.check_board(i, 60), ("stalled", True))

    def test_limit_grows_for_slow_jobs(self):
        app.WATCH["slowest"] = 5.0
        slow = app.stuck_limit()
        app.WATCH["slowest"] = 50.0
        self.assertGreater(slow, app.stuck_limit())
        self.assertGreaterEqual(app.stuck_limit(), 45)


class BoardLight(unittest.TestCase):
    """The 'board talking' light at the top of the page."""

    def setUp(self):
        app.BOARD.update(check=None, at=0.0)

    def link(self, **board):
        return app.board_link({"board": board}, False, True)

    def test_recent_answer_is_ok(self):
        self.assertEqual(self.link(status_age=2, since_error=None), "ok")

    def test_error_after_last_answer_is_lost(self):
        self.assertEqual(self.link(status_age=20, since_error=3), "lost")

    def test_old_error_then_answers_is_ok(self):
        self.assertEqual(self.link(status_age=1, since_error=12), "ok")

    def test_never_heard(self):
        self.assertEqual(self.link(), "unknown")

    def test_practice_and_unplugged(self):
        self.assertEqual(app.board_link({}, True, True), "practice")
        self.assertEqual(app.board_link({}, False, False), "no_usb")


class Tracking(unittest.TestCase):
    """Progress keeps going after MeerK40t drops the job from its list, until the laser is done."""

    def setUp(self):
        app.TRACK.update(name=None, started=None, estimate=None, done=None)
        app.STOPPED[0] = False

    def test_finishing_then_done(self):
        job = {"label": "a.svg", "status": "Running", "elapsed": 10, "estimate": 100, "pass_done": 0, "passes": 1}
        self.assertEqual(app.track({"jobs": [job]}, True)["name"], "a.svg")
        fin = app.track({"jobs": []}, True)
        self.assertEqual(fin["status"], "Finishing")
        self.assertGreater(fin["left"], 80)
        self.assertIsNone(app.track({"jobs": []}, False))
        self.assertEqual(app.TRACK["done"]["name"], "a.svg")
        self.assertFalse(app.TRACK["done"]["stopped"])


class Placement(unittest.TestCase):
    def test_must_stay_on_the_bed(self):
        ok, err = app.clean_place({"x": 10, "y": 10, "scale": 2, "w": 100, "h": 50})
        self.assertIsNone(err)
        self.assertEqual(app.place_cmds(ok), ("element* scale 2.00000 2.00000", "element* position 10.00mm 10.00mm"))
        self.assertIsNotNone(app.clean_place({"x": 550, "y": 10, "scale": 1, "w": 100, "h": 50})[1])
        self.assertIsNotNone(app.clean_place({"x": 1, "y": 1, "scale": 0, "w": 1, "h": 1})[1])
        self.assertIsNotNone(app.clean_place({"x": "a"})[1])

    def test_no_scale_command_at_normal_size(self):
        self.assertEqual(app.place_cmds({"x": 0, "y": 0, "scale": 1}), ("element* position 0.00mm 0.00mm",))
        self.assertEqual(app.place_cmds(None), ())

    def test_rows_can_be_switched_off(self):
        got = app.clean_settings([{"index": 1, "kind": "Engrave", "speed": 40, "passes": 1, "on": False}])
        self.assertEqual(got, [(1, 40, 1, False)])


class Operations(unittest.TestCase):
    def test_parse(self):
        text = ("0: Raster=B2T 150.0mm/s @default #000000\n"
                "1: Engrave 30.0mm/s @1000 #0000ff\n"
                "2: 2X Cut 7.0mm/s @1000 #ff0000\n")
        ops = app.parse_operations(text)
        self.assertEqual([(o["index"], o["kind"], o["passes"]) for o in ops],
                         [(0, "Raster", 1), (1, "Engrave", 1), (2, "Cut", 2)])

    def test_too_slow_ops_are_raised(self):
        text = ("0: Raster=B2T 150.0mm/s @default #000000\n"
                "3: 2X Cut 7.0mm/s @1000 #ff0000\n"
                "4: Cut 1mm/s @1000 #ff0000\n")
        self.assertEqual(app._min_speed_cmds(text), ["operation4 speed 5"])

    def test_slow_speed_from_page_is_raised(self):
        got = app.clean_settings([{"index": 4, "kind": "Cut", "speed": 1, "passes": 1}])
        self.assertEqual(got, [(4, 5, 1, True)])

    def test_busy_until_board_has_everything(self):
        self.assertTrue(app.info_busy({"jobs": [], "buffered": 813, "laser_status": "idle"}))
        self.assertTrue(app.info_busy({"jobs": [], "buffered": 0, "laser_status": "active"}))
        self.assertFalse(app.info_busy({"jobs": [], "buffered": 0, "laser_status": "idle"}))


class SetupFiles(unittest.TestCase):
    def test_sd_card_copy_of_webcmd_matches(self):
        t = open(os.path.join(ROOT, "sd-card", "user-data.template")).read()
        m = re.search(r"  - path: /usr/local/bin/webcmd.py\n    permissions: '0755'\n    content: \|\n"
                      r"((?:      .*\n|\n)+?)  - path:", t)
        embedded = "\n".join(l[6:] if l.startswith("      ") else l
                             for l in m.group(1).rstrip("\n").split("\n")) + "\n"
        self.assertEqual(embedded, open(os.path.join(ROOT, "pi", "webcmd", "webcmd.py")).read())


if __name__ == "__main__":
    unittest.main()


class BoardPackets(unittest.TestCase):
    """The plugin must not send half-written commands padded with F while a job is being written."""

    def setUp(self):
        import types
        self.mods = {k: sys.modules.get(k) for k in ("meerk40t", "meerk40t.lihuiyu", "meerk40t.lihuiyu.controller")}
        ctl = types.ModuleType("meerk40t.lihuiyu.controller")
        ctl.PACKET_SIZE = 30

        class LihuiyuController:
            def __init__(self):
                import threading
                self._loop_cond = threading.Condition()

            def write(self, data):
                return self

            def realtime_write(self, data):
                return self

            def _send_and_confirm_packet(self, packet, default_checksum):
                if packet == b"boom":
                    raise ConnectionError("Operation timed out")
                return packet != b"refused"

            def update_status(self):
                self._status = [255, self.next_status]

            def update_state(self, state):
                self.state = state

            def open(self):
                if getattr(self, "unplugged", False):
                    raise ConnectionRefusedError("no board")

            def _extract_packet_from_buffer(self, buffer):
                n = min(30, len(buffer))
                return buffer[:n] + b"F" * (30 - n), n, None, True
        ctl.LihuiyuController = LihuiyuController
        sys.modules["meerk40t"] = types.ModuleType("meerk40t")
        sys.modules["meerk40t.lihuiyu"] = types.ModuleType("meerk40t.lihuiyu")
        sys.modules["meerk40t.lihuiyu"].controller = ctl
        sys.modules["meerk40t.lihuiyu.controller"] = ctl
        sys.path.insert(0, os.path.join(ROOT, "pi", "mk-plugin"))
        import laserpi_mk
        laserpi_mk._patch_lihuiyu()
        self.c = LihuiyuController()

    def tearDown(self):
        for k, v in self.mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    def test_holds_short_piece_while_writing(self):
        self.c.write(b"LaMd")
        self.assertEqual(self.c._extract_packet_from_buffer(b"LaMd")[:2], (b"", 0))

    def test_full_packet_goes_at_once(self):
        self.c.write(b"x")
        self.assertEqual(self.c._extract_packet_from_buffer(b"a" * 40)[1], 30)

    def test_stop_and_line_ends_go_at_once(self):
        self.c.write(b"x")
        self.assertEqual(self.c._extract_packet_from_buffer(b"I*\n")[1], 3)
        self.assertEqual(self.c._extract_packet_from_buffer(b"FNSE-")[1], 5)

    def test_short_piece_goes_once_writing_stops(self):
        import laserpi_mk
        self.c._laserpi_last_write = 0
        self.assertEqual(self.c._extract_packet_from_buffer(b"LaMd")[1], 4)
        self.assertTrue(laserpi_mk._HOLD_SECS < 1)

    def test_sender_never_sleeps_forever(self):
        import time as _t
        self.c.write(b"x")
        start = _t.monotonic()
        with self.c._loop_cond:
            self.c._loop_cond.wait()  # nobody wakes it up: it must look again by itself
        self.assertLess(_t.monotonic() - start, 1.0)

    def _health(self):
        import tempfile
        import laserpi_mk
        laserpi_mk.BLACKBOX = laserpi_mk.BlackBox(tempfile.mkdtemp())
        laserpi_mk._patch_health()
        return laserpi_mk

    def test_board_health_tracks_packets_status_and_errors(self):
        lp = self._health()
        self.assertIsNone(lp._board(self.c)["since_packet"])
        self.assertTrue(self.c._send_and_confirm_packet(b"a" * 30, True))
        self.c.next_status = 238
        self.c.update_status()
        self.c.update_status()
        with self.assertRaises(ConnectionError):
            self.c._send_and_confirm_packet(b"boom", True)
        b = lp._board(self.c)
        self.assertEqual(b["status"], 238)
        self.assertLess(b["since_packet"], 1)
        self.assertEqual(b["errors_10s"], 1)

    def test_black_box_writes_a_readable_log(self):
        lp = self._health()
        self.c._send_and_confirm_packet(b"IPP" + b"F" * 27, True)
        self.c._send_and_confirm_packet(b"refused", True)
        self.c.next_status = 238
        for _ in range(8):
            self.c.update_status()
        self.c.update_state("wait")
        lp.BLACKBOX.write_now()
        text = open(lp.BLACKBOX.path).read()
        self.assertIn("sent IPPF", text)
        self.assertIn("NOT TAKEN refused", text)
        self.assertIn("board 238 busy", text)
        self.assertIn("(same answer x7)", text)
        self.assertIn("sender wait", text)

    def test_board_check_when_idle(self):
        lp = self._health()
        self.c._buffer = b""
        self.c.state = "idle"
        self.c.next_status = 206
        self.assertEqual(lp._board_check(self.c), "ok")
        self.assertEqual(lp._board(self.c)["status"], 206)
        self.c._buffer = b"abc"  # a job is using the board: leave it alone
        self.assertEqual(lp._board_check(self.c), "busy")
        self.c._buffer, self.c.unplugged = b"", True
        self.assertEqual(lp._board_check(self.c), "fail")


class WatchdogActs(unittest.TestCase):
    """When the board is stuck mid-job, the Pi stops it and tells the page why."""

    def setUp(self):
        self.saved = {k: getattr(app, k) for k in ("preparing", "mk_alive", "job_info", "stop_now", "save_incident", "note")}
        app.preparing, app.mk_alive = (lambda: False), (lambda: True)
        app.save_incident, app.note = (lambda kind: "incident.log"), (lambda text: None)
        self.stops = []
        app.stop_now = lambda: self.stops.append(1) or True
        app.PROBLEM["now"], app.WATCH["seen"] = None, None
        app.TRACK.update(name="a.svg", started=__import__("time").time() - 100, estimate=50, done=None)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(app, k, v)
        app.PROBLEM["now"] = None
        app.TRACK.update(name=None, started=None, estimate=None, done=None)

    def test_stalled_job_is_stopped_and_reported(self):
        app.job_info = lambda fresh=False: {"jobs": [], "buffered": 900, "laser_status": "idle",
                                            "board": {"since_packet": 60, "status": 206, "status_age": 60}}
        app.watch_once()
        self.assertEqual(self.stops, [])  # one odd reading isn't enough
        app.watch_once()
        self.assertEqual(self.stops, [1])
        self.assertEqual(app.PROBLEM["now"]["kind"], "stalled")
        app.watch_once()  # already reported: don't stop again
        self.assertEqual(self.stops, [1])

    def test_healthy_job_left_alone(self):
        app.job_info = lambda fresh=False: {"jobs": [], "buffered": 900, "laser_status": "active",
                                            "board": {"since_packet": 0.4, "status": 206, "status_age": 0.1}}
        app.watch_once()
        self.assertEqual(self.stops, [])
        self.assertIsNone(app.PROBLEM["now"])


class HeadlessRaster(unittest.TestCase):
    """Black-fill (Raster) operations render without wxPython, preserving holes and strokes."""

    def setUp(self):
        try:
            import numpy  # noqa: F401
            from PIL import Image  # noqa: F401
            from meerk40t.core.geomstr import Geomstr  # noqa: F401
            from meerk40t.svgelements import Color, Path  # noqa: F401
        except ImportError:
            self.skipTest("meerk40t/PIL/numpy not installed")
        sys.path.insert(0, os.path.join(ROOT, "pi", "mk-plugin"))

    def _node(self, d, fill="#000000", stroke=None, fillrule=1, stroke_width=2):
        from meerk40t.core.geomstr import Geomstr
        from meerk40t.svgelements import Color, Path

        geom = Geomstr.svg(Path(d))
        bb = geom.bbox()

        class FakeNode:
            type = "elem path"
            bounds = bb
            paint_bounds = bb

            def as_geometry(self_inner):
                return geom

        n = FakeNode()
        n.fill = Color(fill) if fill else None
        n.stroke = Color(stroke) if stroke else None
        n.fillrule = fillrule
        n.stroke_width = stroke_width
        return n

    def test_evenodd_preserves_inner_hole(self):
        import laserpi_mk

        # 100x100 square with a 40x40 hole in the middle
        n = self._node("M0,0 L100,0 L100,100 L0,100 Z M30,30 L70,30 L70,70 L30,70 Z", fillrule=1)
        img = laserpi_mk._make_raster([n], n.bounds, step_x=1, step_y=1)
        self.assertEqual(img.mode, "L")
        self.assertEqual(img.size, (100, 100))
        self.assertEqual(img.getpixel((10, 10)), 0)    # filled ring
        self.assertEqual(img.getpixel((50, 50)), 255)  # white hole

    def test_nonzero_opposite_winding_hole(self):
        import laserpi_mk

        # Outer CW, inner CCW -> hole under nonzero rule
        n = self._node("M0,0 L100,0 L100,100 L0,100 Z M30,30 L30,70 L70,70 L70,30 Z", fillrule=0)
        img = laserpi_mk._make_raster([n], n.bounds, step_x=1, step_y=1)
        self.assertEqual(img.getpixel((10, 10)), 0)
        self.assertEqual(img.getpixel((50, 50)), 255)

    def test_stroke_only_renders(self):
        import laserpi_mk

        n = self._node("M0,0 L100,0 L100,100 L0,100 Z", fill=None, stroke="#000000", stroke_width=4)
        img = laserpi_mk._make_raster([n], n.bounds, step_x=1, step_y=1)
        self.assertEqual(img.getpixel((50, 1)), 0)     # stroked edge
        self.assertEqual(img.getpixel((50, 50)), 255)  # unfilled center

    def test_many_paths_renders_all(self):
        import laserpi_mk

        # Regression test: SVGs with hundreds/thousands of paths must render quickly
        # without allocating full-canvas buffers per path.
        nodes = [
            self._node(f"M{i*10},0 L{i*10+6},0 L{i*10+6},6 L{i*10},6 Z", fillrule=0)
            for i in range(100)
        ]
        img = laserpi_mk._make_raster(nodes, (0, 0, 1000, 6), step_x=1, step_y=1)
        self.assertEqual(img.getpixel((3, 3)), 0)
        self.assertEqual(img.getpixel((8, 3)), 255)
        self.assertEqual(img.getpixel((993, 3)), 0)

    def test_cubic_bbox_matches_reference_and_scales(self):
        import time
        import numpy as np
        import laserpi_mk
        from meerk40t.core.geomstr import Geomstr

        g = Geomstr()
        # S-curve, overshoot loop, linear-degenerate cubic, and flat cubic
        g.cubic(0 + 0j, 10 + 50j, 20 - 40j, 30 + 10j)
        g.cubic(0 + 0j, -25 + 30j, 55 + 30j, 30 + 0j)
        g.cubic(0 + 0j, 10 + 10j, 20 + 20j, 30 + 30j)
        g.cubic(5 + 5j, 5 + 5j, 5 + 5j, 5 + 5j)

        ref = np.array([g._bbox_segment(seg) for seg in g.segments[: g.index]])
        got = laserpi_mk._bbox_cubics_linear(g, g.segments[: g.index])
        np.testing.assert_allclose(got, ref, atol=1e-9)

        # 10,000 cubics in one path: MeerK40t's unpatched O(N^2) method allocates
        # ~3 GB here and OOMs a 1 GB Pi; the patched O(N) method must finish fast.
        laserpi_mk._patch_geomstr()
        big = Geomstr()
        for i in range(10000):
            x = float(i)
            big.cubic(x + 0j, x + 0.3 + 5j, x + 0.7 - 5j, x + 1.0 + 0j)
        t0 = time.monotonic()
        bb = big.bbox()
        dt = time.monotonic() - t0
        self.assertLess(dt, 2.0)
        self.assertAlmostEqual(bb[0], 0.0, places=5)
        self.assertAlmostEqual(bb[2], 10000.0, places=5)
        self.assertLess(bb[1], -1.0)
        self.assertGreater(bb[3], 1.0)

    def test_bed_size_from_cfg(self):
        old_cfg = app.MK_CFG
        try:
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "MeerK40t.cfg")
                open(p, "w").write("[/]\nactivated_device = lhystudios1\n[lhystudios1]\nbedwidth = 320mm\nbedheight = 200mm\n")
                app.MK_CFG = p
                self.assertEqual(app.bed_size(), (320, 200))
                app.MK_CFG = os.path.join(d, "missing.cfg")
                self.assertEqual(app.bed_size(), (300, 200))
        finally:
            app.MK_CFG = old_cfg



