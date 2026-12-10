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
        self.assertEqual(got, [(2, 100, 5)])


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
        self.assertEqual(got, [(4, 5, 1)])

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
