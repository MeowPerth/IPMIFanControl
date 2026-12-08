#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ipmfan-daemon.py 纯函数测试（不需要 NAS / IPMI / sysfs）。

运行：python3 -m unittest discover -s tests -v
"""
import importlib.util
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DAEMON = os.path.join(ROOT, "src", "bin", "ipmfan-daemon.py")


def load_daemon():
    spec = importlib.util.spec_from_file_location("ipmfan_daemon", DAEMON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


D = load_daemon()


class InterpTest(unittest.TestCase):
    CURVE = [[30, 30], [40, 40], [50, 55], [60, 65], [70, 85], [80, 100]]

    def test_below_first_point_clamps(self):
        self.assertEqual(D.interp_duty(self.CURVE, 10), 30)
        self.assertEqual(D.interp_duty(self.CURVE, 29.9), 30)

    def test_above_last_point_clamps(self):
        self.assertEqual(D.interp_duty(self.CURVE, 95), 100)

    def test_exact_point(self):
        self.assertEqual(D.interp_duty(self.CURVE, 50), 55)
        self.assertEqual(D.interp_duty(self.CURVE, 80), 100)

    def test_midpoint_interpolation(self):
        # 45°C 在 40→50 之间：40 + (55-40)*(5/10) = 47.5
        self.assertAlmostEqual(D.interp_duty(self.CURVE, 45), 47.5)

    def test_empty_curve(self):
        self.assertIsNone(D.interp_duty([], 50))

    def test_single_point(self):
        self.assertEqual(D.interp_duty([[60, 80]], 10), 80)
        self.assertEqual(D.interp_duty([[60, 80]], 90), 80)


class ValidateCurveTest(unittest.TestCase):
    def test_valid_sorted_and_clamped(self):
        pts = D.validate_curve([[50, 55], [30, 30], [40, 40]])
        self.assertEqual(pts, [[30, 30], [40, 40], [50, 55]])

    def test_monotonic_violation_rejected(self):
        with self.assertRaises(ValueError):
            D.validate_curve([[40, 60], [50, 40]])     # 温度升、duty 降

    def test_out_of_range_rejected(self):
        with self.assertRaises(ValueError):
            D.validate_curve([[130, 50]])               # 温度 >120
        with self.assertRaises(ValueError):
            D.validate_curve([[40, 150]])               # duty >100

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            D.validate_curve([])

    def test_bad_shape_rejected(self):
        with self.assertRaises(ValueError):
            D.validate_curve([[30]])                    # 缺 duty
        with self.assertRaises(ValueError):
            D.validate_curve("nope")


class SataTempTest(unittest.TestCase):
    """smartctl attr194 行解析：Seagate 的 VALUE 是归一化值，RAW 才是真温度。"""

    SEAGATE = ("194 Temperature_Celsius 0x0002 162 162 000 Old_age "
               "Always - 37 (Min/Max 14/62)")
    PLAIN = ("194 Temperature_Celsius 0x0022 037 059 000 Old_age "
             "Always - 37 (0 15 0 0 0)")

    def test_raw_preferred_over_normalized_value(self):
        self.assertEqual(D._parse_sata_temp(self.SEAGATE), 37.0)

    def test_plain_line(self):
        self.assertEqual(D._parse_sata_temp(self.PLAIN), 37.0)

    def test_unreasonable_values_rejected(self):
        self.assertIsNone(D._parse_sata_temp(
            "194 Temperature_Celsius 0x0002 999 999 000 Old_age Always - -"))

    def test_short_line_falls_back_to_value(self):
        # 只有 VALUE 列（无 RAW）时取 VALUE
        self.assertEqual(D._parse_sata_temp("194 T 0x1 042 042 000 a b -"), 42.0)


class VrmParseTest(unittest.TestCase):
    """BMC SDR 的 VRM 温度解析（sysfs 看不到，只能走 ipmitool sdr）。"""

    SDR = ("VRMCpu Temp      | 10h | ok  |  3.1 | 37 degrees C\n"
           "VRMAB Temp      | 12h | ok  |  7.18 | 40 degrees C\n"
           "VRMCD Temp      | 13h | ok  |  7.19 | 23 degrees C\n")

    def test_parses_all_three(self):
        out = D._parse_vrm(self.SDR)
        self.assertEqual(out, {"vrmcpu": 37.0, "vrmab": 40.0, "vrmcd": 23.0})

    def test_missing_lines_ignored(self):
        self.assertEqual(D._parse_vrm("VRMCpu Temp | 10h | ok | 3.1 | 37 degrees C"),
                         {"vrmcpu": 37.0})

    def test_garbage_ignored(self):
        self.assertEqual(D._parse_vrm("no pipe here\nVRMAB Temp | x"), {})

    def test_vrm_temps_shape(self):
        out = D._vrm_temps({"vrmcpu": 37.0})
        self.assertEqual(out, [{"id": "vrmcpu", "name": "VRMCpu Temp", "value": 37.0}])


class DiskAggregateTest(unittest.TestCase):
    """SATA 最高/平均温度汇总。"""

    TEMPS = [{"id": "disk_sata1", "name": "a", "value": 37.0},
             {"id": "disk_sata2", "name": "b", "value": 35.0},
             {"id": "disk_nvme0", "name": "c", "value": 30.0},
             {"id": "pkg", "name": "d", "value": None}]

    def test_max_and_avg(self):
        out = D._disk_aggregates(self.TEMPS)
        self.assertEqual(out[0], {"id": "sata_max", "name": "SATA max temp", "value": 37.0})
        self.assertEqual(out[1]["id"], "sata_avg")
        self.assertAlmostEqual(out[1]["value"], 36.0)

    def test_no_sata_empty(self):
        self.assertEqual(D._disk_aggregates([self.TEMPS[2], self.TEMPS[3]]), [])

    def test_null_values_ignored(self):
        t = [{"id": "disk_sata1", "name": "a", "value": None},
             {"id": "disk_sata2", "name": "b", "value": 40.0}]
        out = D._disk_aggregates(t)
        self.assertEqual(out[0]["value"], 40.0)
        self.assertEqual(out[1]["value"], 40.0)


class PollSmokeTest(unittest.TestCase):
    """poll_once 全链路冒烟（sysfs/盘/IPMI 缓存分层）——捕获装配期 NameError。"""

    def test_poll_once_runs_and_publishes(self):
        temps = D.poll_once()
        self.assertIsInstance(temps, list)
        with D.STATE_LOCK:
            self.assertIsNotNone(D.STATE["status"])
            self.assertIn("temps", D.STATE["status"])

    def test_read_ipmi_tick_degrades_without_bmc(self):
        mode, duties, vrm, err = D.read_ipmi_tick()
        self.assertIsInstance(duties, list)
        self.assertIsInstance(vrm, dict)

    def test_read_ipmi_tick_parses_vrm_sections(self):
        """==VVRM*== 分节按 raw 字节解析（回归：section tag 带 V 前缀）。"""
        import time as _t
        orig = D._run_script
        D._run_script = lambda script, what="": (
            "==M==\n 01\n==D0==\n 2b\n==D1==\n 24\n"
            "==VVRMCPU==\n 25 00 40\n==VVRMAB==\n 28 00 40\n==VVRMCD==\n 1e 00 40\n")
        D._MODE_CACHE.update({"ts": -1e9, "value": None})
        D._DUTY_CACHE.update({"ts": -1e9, "value": [None, None]})
        D._VRM_NUMS.update({"nums": {"vrmcpu": 0x10, "vrmab": 0x12, "vrmcd": 0x13},
                            "ts": _t.time()})
        try:
            mode, duties, vrm, err = D.read_ipmi_tick()
        finally:
            D._run_script = orig
        self.assertEqual(mode, 0x01)
        self.assertEqual(duties, [0x2B, 0x24])
        self.assertEqual(vrm, {"vrmcpu": 37.0, "vrmab": 40.0, "vrmcd": 30.0})


class SlugTest(unittest.TestCase):
    def test_special_labels(self):
        self.assertEqual(D._slug("Package id 0"), "pkg")
        self.assertEqual(D._slug("PECI Agent 0"), "peci")

    def test_core_labels(self):
        self.assertEqual(D._slug("Core 3"), "core3")

    def test_generic_labels(self):
        self.assertEqual(D._slug("SYSTIN"), "systin")
        self.assertEqual(D._slug("MAC Temperature"), "eth1")   # 特判
        self.assertEqual(D._slug("Some Sensor"), "somesensor")

    def test_fallback_when_empty(self):
        self.assertEqual(D._slug("!!!"), "temp")


if __name__ == "__main__":
    unittest.main()
