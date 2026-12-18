"""Тести логіки обробки без бази. Запуск з lab3/functions:  python -m unittest discover -s tests -v"""
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "processor"))
import processing as p  # noqa: E402

T0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)


def body(**kw):
    d = {"sensor_id": "temp-01", "sensor_type": "temperature", "value": 21.0, "unit": "°C",
         "location": {"lat": 49.8, "lon": 24.0}, "measured_at": "2026-12-14T10:00:00.000Z",
         "received_at": "2026-12-14T10:00:00.050Z"}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False)


def meas(sensor_id="temp-01", t="temperature", value=20.0, offset_ms=0, unit=None):
    m = p.parse(body(sensor_id=sensor_id, sensor_type=t, value=value, unit=unit or p.CANONICAL_UNIT[t],
                     measured_at=(T0 + timedelta(milliseconds=offset_ms)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"))
    return m


class ConvertTest(unittest.TestCase):
    def test_temperature_units(self):
        self.assertEqual(p.to_canonical("temperature", 212, "°F"), 100.0)
        self.assertEqual(p.to_canonical("temperature", 32, "°F"), 0.0)
        self.assertEqual(p.to_canonical("temperature", 273.15, "K"), 0.0)
        self.assertEqual(p.to_canonical("temperature", 21.37, "°C"), 21.37)

    def test_illuminance_units(self):
        self.assertEqual(p.to_canonical("illuminance", 2.5, "klx"), 2500.0)
        self.assertEqual(p.to_canonical("illuminance", 800, "lx"), 800.0)

    def test_unsupported_unit_or_type_is_poison(self):
        for args in (("temperature", 1, "bar"), ("humidity", 1, "ratio"), ("illuminance", 1, "fc"),
                     ("wind", 1, "m/s"), ("temperature", 1, "")):
            with self.assertRaises(p.PoisonMessage, msg=args):
                p.to_canonical(*args)


class ParseTest(unittest.TestCase):
    def test_valid(self):
        m = p.parse(body())
        self.assertEqual((m.sensor_id, m.value, m.unit, m.status), ("temp-01", 21.0, "°C", "ok"))
        self.assertEqual(m.measured_at, T0)
        self.assertEqual(m.received_at, T0 + timedelta(milliseconds=50))

    def test_normalizes_fahrenheit_and_keeps_raw(self):
        m = p.parse(body(value=70.0, unit="°F"))
        self.assertAlmostEqual(m.value, 21.1111, places=4)
        self.assertEqual((m.value_raw, m.unit_raw, m.unit), (70.0, "°F", "°C"))

    def test_offset_form_of_utc_is_normalized(self):
        m = p.parse(body(measured_at="2026-12-14T10:00:00+00:00"))
        self.assertEqual(m.measured_at, T0)

    def test_poison_variants(self):
        bad_bodies = [
            "", "не json", "{", "[1]", "null", '"x"',
            body().replace("21.0", "NaN"), body().replace("21.0", "Infinity"),
            body(value="21"), body(value=True), body(value=None), body(value=10 ** 400),
            body(measured_at="2026-12-14T10:00:00"), body(measured_at="2026-12-14T10:00:00+02:00"),
            body(measured_at="вчора"), body(measured_at=None),
            body(sensor_id=""), body(sensor_id=5), body(unit=""), body(unit="bar"), body(sensor_type="wind"),
            body(location=None), body(location={"lat": 1}), body(location={"lat": "1", "lon": 2}),
            json.dumps({"sensor_id": "x"}),
        ]
        for b in bad_bodies:
            with self.assertRaises(p.PoisonMessage, msg=b[:60]):
                p.parse(b)

    def test_garbage_received_at_is_ignored_not_fatal(self):
        self.assertIsNone(p.parse(body(received_at="давно")).received_at)

    def test_range_check_per_type(self):
        cases = [("temperature", -50, "ok"), ("temperature", 60, "ok"), ("temperature", -50.01, "out_of_range"),
                 ("temperature", 60.01, "out_of_range"), ("humidity", 0, "ok"), ("humidity", 100, "ok"),
                 ("humidity", 103.87, "out_of_range"), ("humidity", -0.1, "out_of_range"),
                 ("illuminance", 0, "ok"), ("illuminance", 120000, "ok"), ("illuminance", 130000, "out_of_range")]
        for t, v, status in cases:
            self.assertEqual(meas(t=t, value=v).status, status, (t, v))

    def test_range_checked_after_unit_conversion(self):
        self.assertEqual(p.parse(body(value=200, unit="°F")).status, "out_of_range")  # 93 °C
        self.assertEqual(p.parse(body(value=100, unit="°F")).status, "ok")  # 37.8 °C

    def test_light_category(self):
        for lux, cat in ((0, "dark"), (9.9, "dark"), (10, "dim"), (999, "dim"), (1000, "bright"),
                         (24999, "bright"), (25000, "very_bright")):
            self.assertEqual(p.light_category(lux), cat, lux)
        self.assertEqual(meas(t="illuminance", value=500).category, "dim")
        self.assertIsNone(meas(t="temperature").category)
        self.assertIsNone(meas(t="illuminance", value=130000).category)


class AssessTest(unittest.TestCase):
    def run_batch(self, ms, stored=None):
        ordered, dups = p.assess_batch(ms, stored or {})
        return ordered, dups

    def test_first_measurement_has_no_deviation(self):
        (m,), _ = self.run_batch([meas()])
        self.assertEqual((m.prev_value, m.deviation, m.anomaly), (None, None, False))

    def test_deviation_from_stored_previous(self):
        m = meas(value=24.0, offset_ms=100)
        (r,), _ = self.run_batch([m], {m.key: (T0, 21.5)})
        self.assertEqual((r.prev_value, r.deviation, r.anomaly), (21.5, 2.5, False))

    def test_jump_thresholds_are_strict_per_type(self):
        for t, prev, ok_val, jump_val in (("temperature", 20, 25.0, 25.01), ("humidity", 50, 65.0, 65.01),
                                          ("illuminance", 1000, 2000, 2001)):
            for val, expect in ((ok_val, False), (jump_val, True)):
                m = meas(t=t, value=val, offset_ms=100)
                (r,), _ = self.run_batch([m], {m.key: (T0, prev)})
                self.assertEqual(r.anomaly, expect, (t, val))
                if expect:
                    self.assertEqual(r.anomaly_reason, "jump")

    def test_negative_jump_is_also_anomaly(self):
        m = meas(value=10.0, offset_ms=100)
        (r,), _ = self.run_batch([m], {m.key: (T0, 21.0)})
        self.assertEqual((r.anomaly, r.deviation), (True, -11.0))

    def test_illuminance_relative_jump_from_dark(self):
        m = meas(t="illuminance", value=500, offset_ms=100)
        (r,), _ = self.run_batch([m], {m.key: (T0, 0.0)})
        self.assertTrue(r.anomaly)

    def test_chain_inside_batch(self):
        batch = [meas(value=20.0, offset_ms=0), meas(value=20.5, offset_ms=50), meas(value=30.0, offset_ms=100)]
        ordered, _ = self.run_batch(batch)
        self.assertEqual([m.deviation for m in ordered], [None, 0.5, 9.5])
        self.assertEqual([m.anomaly for m in ordered], [False, False, True])

    def test_input_order_does_not_matter(self):
        batch = [meas(value=30.0, offset_ms=100), meas(value=20.0, offset_ms=0), meas(value=20.5, offset_ms=50)]
        ordered, _ = self.run_batch(batch)
        self.assertEqual([m.value for m in ordered], [20.0, 20.5, 30.0])
        self.assertEqual([m.deviation for m in ordered], [None, 0.5, 9.5])

    def test_later_of_stored_and_in_batch_is_used(self):
        a, b = meas(value=22.0, offset_ms=50), meas(value=23.0, offset_ms=100)
        ordered, _ = self.run_batch([a, b], {a.key: (T0, 20.0), b.key: (T0, 20.0)})
        self.assertEqual(ordered[1].prev_value, 22.0)

    def test_out_of_range_flagged_and_not_used_as_baseline(self):
        batch = [meas(value=20.0, offset_ms=0), meas(value=99.0, offset_ms=50), meas(value=21.0, offset_ms=100)]
        ordered, _ = self.run_batch(batch)
        bad = ordered[1]
        self.assertEqual((bad.status, bad.anomaly, bad.anomaly_reason, bad.deviation),
                         ("out_of_range", True, "out_of_range", None))
        self.assertEqual((ordered[2].prev_value, ordered[2].deviation, ordered[2].anomaly), (20.0, 1.0, False))

    def test_sensors_are_independent(self):
        batch = [meas("a", value=20.0), meas("b", value=40.0), meas("a", value=20.2, offset_ms=50)]
        ordered, _ = self.run_batch(batch)
        got = {(m.sensor_id, m.measured_at): m.deviation for m in ordered}
        self.assertEqual(got[("a", T0 + timedelta(milliseconds=50))], 0.2)
        self.assertIsNone(got[("b", T0)])

    def test_duplicates_in_batch_removed_and_counted(self):
        batch = [meas(value=20.0), meas(value=20.0), meas(value=21.0, offset_ms=50)]
        ordered, dups = self.run_batch(batch)
        self.assertEqual((len(ordered), dups), (2, 1))


if __name__ == "__main__":
    unittest.main()
