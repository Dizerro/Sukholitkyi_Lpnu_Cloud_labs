"""Інтеграційні тести обробника на справжньому PostgreSQL (пакет pgserver, без Docker).
Запуск з lab3/functions:  python -m unittest tests.test_processor_db -v
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pgserver

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "processor"))
sys.path.insert(0, str(ROOT / "common"))


def load_processor():
    """Приймач і обробник мають однакову назву файла app.py, тому завантажуємо під унікальною назвою."""
    spec = importlib.util.spec_from_file_location("processor_app", ROOT / "processor" / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

T0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)


def ts(offset_ms):
    return (T0 + timedelta(milliseconds=offset_ms)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def msg(sensor_id="temp-01", t="temperature", value=21.0, unit=None, offset_ms=0):
    units = {"temperature": "°C", "humidity": "%", "illuminance": "lx"}
    return {"sensor_id": sensor_id, "sensor_type": t, "value": value, "unit": unit or units[t],
            "location": {"lat": 49.8, "lon": 24.0}, "measured_at": ts(offset_ms),
            "received_at": ts(offset_ms + 40)}


def event(*bodies, raw=()):
    records = []
    for i, b in enumerate(bodies):
        records.append({"messageId": f"id-{i}", "body": json.dumps(b, ensure_ascii=False),
                        "attributes": {"ApproximateReceiveCount": "1"}})
    for j, text in enumerate(raw):
        records.append({"messageId": f"raw-{j}", "body": text, "attributes": {"ApproximateReceiveCount": "1"}})
    return {"Records": records}


class DbCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="pgtest")
        cls.server = pgserver.get_server(cls.dir)
        os.environ.update(DB_HOST=cls.dir, DB_USER="postgres", DB_NAME="postgres", DB_PASSWORD="", DB_SSLMODE="disable")
        import store
        from iot_common import db
        cls.app, cls.db, cls.store = load_processor(), db, store

    @classmethod
    def tearDownClass(cls):
        cls.db.reset()
        cls.server.cleanup()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        os.environ.update(DB_HOST=self.dir)
        self.db.reset()
        self.db.run(lambda c: c.cursor().execute("DROP TABLE IF EXISTS measurements"))
        self.db.reset()

    def query(self, sql, params=()):
        conn = self.db._connect()
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            rows = [tuple(r) for r in cur.fetchall()]
            conn.commit()
            return rows
        finally:
            conn.close()

    def count(self):
        return self.query("SELECT count(*) FROM measurements")[0][0]


class SchemaTest(DbCase):
    def test_schema_created_on_first_use_and_is_idempotent(self):
        self.app.handler(event(msg()), None)
        self.db.reset()
        self.app.handler(event(msg(offset_ms=50)), None)
        self.assertEqual(self.count(), 2)

    def test_primary_key_is_the_idempotency_and_history_index(self):
        self.app.handler(event(msg()), None)
        cols = self.query("""SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid
                             AND a.attnum = ANY(i.indkey) WHERE i.indrelid = 'measurements'::regclass AND i.indisprimary
                             ORDER BY array_position(i.indkey::int[], a.attnum::int)""")
        self.assertEqual([c[0] for c in cols], ["sensor_id", "measured_at"])

    def test_concurrent_schema_creation_has_no_race(self):
        errors = []

        def worker():
            try:
                conn = self.db._connect()
                self.db.ensure_schema(conn)
                conn.close()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])


class ProcessingTest(DbCase):
    def test_batch_is_stored_normalized(self):
        r = self.app.handler(event(msg(value=70.0, unit="°F"), msg("hum-01", "humidity", 55.5),
                                   msg("lux-01", "illuminance", 2.0, unit="klx")), None)
        self.assertEqual(r, {"batchItemFailures": []})
        rows = {x[0]: x for x in self.query(
            "SELECT sensor_id, value, unit, value_raw, unit_raw, status, category, received_at IS NOT NULL "
            "FROM measurements")}
        self.assertAlmostEqual(rows["temp-01"][1], 21.1111, places=4)
        self.assertEqual(rows["temp-01"][2:5], ("°C", 70.0, "°F"))
        self.assertEqual(rows["lux-01"][1:3], (2000.0, "lx"))
        self.assertEqual(rows["lux-01"][6], "bright")
        self.assertTrue(all(r[7] for r in rows.values()))

    def test_redelivery_does_not_create_duplicates(self):
        ev = event(msg(offset_ms=0), msg(offset_ms=50, value=21.2), msg("hum-01", "humidity", 50, offset_ms=0))
        for _ in range(3):
            self.assertEqual(self.app.handler(ev, None), {"batchItemFailures": []})
        self.assertEqual(self.count(), 3)

    def test_redelivery_keeps_the_first_stored_computation(self):
        self.app.handler(event(msg(value=20.0), msg(value=30.0, offset_ms=50)), None)
        first = self.query("SELECT value, deviation, anomaly FROM measurements ORDER BY measured_at")
        self.app.handler(event(msg(value=20.0), msg(value=30.0, offset_ms=50)), None)
        self.assertEqual(self.query("SELECT value, deviation, anomaly FROM measurements ORDER BY measured_at"), first)

    def test_duplicates_inside_one_batch(self):
        self.app.handler(event(msg(), msg(), msg(offset_ms=50)), None)
        self.assertEqual(self.count(), 2)

    def test_deviation_uses_previously_stored_row(self):
        self.app.handler(event(msg(value=20.0)), None)
        self.app.handler(event(msg(value=29.0, offset_ms=100)), None)
        row = self.query("SELECT prev_value, deviation, anomaly, anomaly_reason FROM measurements "
                         "ORDER BY measured_at DESC LIMIT 1")[0]
        self.assertEqual(row, (20.0, 9.0, True, "jump"))

    def test_chain_inside_one_batch(self):
        self.app.handler(event(msg(value=20.0), msg(value=20.4, offset_ms=50), msg(value=31.0, offset_ms=100)), None)
        rows = self.query("SELECT deviation, anomaly FROM measurements ORDER BY measured_at")
        self.assertEqual(rows, [(None, False), (0.4, False), (10.6, True)])

    def test_out_of_order_arrival_uses_latest_earlier_row(self):
        self.app.handler(event(msg(value=20.0, offset_ms=0), msg(value=21.0, offset_ms=100)), None)
        self.app.handler(event(msg(value=20.5, offset_ms=50)), None)
        row = self.query("SELECT prev_value, deviation FROM measurements WHERE measured_at = %s",
                         (T0 + timedelta(milliseconds=50),))[0]
        self.assertEqual(row, (20.0, 0.5))

    def test_out_of_range_is_stored_flagged_and_skipped_as_baseline(self):
        self.app.handler(event(msg("hum-01", "humidity", 50.0), msg("hum-01", "humidity", 103.9, offset_ms=50)), None)
        self.app.handler(event(msg("hum-01", "humidity", 51.0, offset_ms=100)), None)
        rows = self.query("SELECT status, anomaly, anomaly_reason, prev_value, deviation FROM measurements "
                          "ORDER BY measured_at")
        self.assertEqual(rows[1], ("out_of_range", True, "out_of_range", None, None))
        self.assertEqual(rows[2], ("ok", False, None, 50.0, 1.0))

    def test_sensors_do_not_affect_each_other(self):
        self.app.handler(event(msg("a", value=20.0), msg("b", value=40.0), msg("a", value=20.3, offset_ms=50)), None)
        rows = dict(self.query("SELECT sensor_id || '@' || extract(milliseconds FROM measured_at)::int::text, deviation "
                               "FROM measurements"))
        self.assertIsNone(rows["b@0"])

    def test_large_batch_single_statement(self):
        batch = [msg(offset_ms=i * 20, value=20 + (i % 3) * 0.1) for i in range(10)]
        self.assertEqual(self.app.handler(event(*batch), None), {"batchItemFailures": []})
        self.assertEqual(self.count(), 10)

    def test_anomaly_is_logged_once_not_on_redelivery(self):
        ev = event(msg(value=20.0), msg(value=40.0, offset_ms=50))
        with self.assertLogs(level="INFO") as first:
            self.app.handler(ev, None)
        with self.assertLogs(level="INFO") as second:
            self.app.handler(ev, None)
        self.assertEqual(sum("АНОМАЛІЯ" in line for line in first.output), 1)
        self.assertEqual(sum("АНОМАЛІЯ" in line for line in second.output), 0)
        self.assertTrue(any("дублікатів=2" in line for line in second.output))


class FailureHandlingTest(DbCase):
    def test_poison_message_is_reported_and_rest_is_processed(self):
        r = self.app.handler(event(msg(), msg(offset_ms=50), raw=["це не json", json.dumps(msg(unit="bar"))]), None)
        self.assertEqual(sorted(f["itemIdentifier"] for f in r["batchItemFailures"]), ["raw-0", "raw-1"])
        self.assertEqual(self.count(), 2)

    def test_all_poison_batch_needs_no_database(self):
        os.environ["DB_HOST"] = "127.0.0.1"
        os.environ["DB_PORT"] = "1"
        try:
            r = self.app.handler(event(raw=["x", "{}"]), None)
        finally:
            os.environ.pop("DB_PORT")
            os.environ["DB_HOST"] = self.dir
        self.assertEqual(len(r["batchItemFailures"]), 2)

    def test_database_down_raises_so_the_whole_batch_is_retried(self):
        os.environ["DB_HOST"] = "127.0.0.1"
        os.environ["DB_PORT"] = "1"
        try:
            with self.assertRaises(Exception):
                self.app.handler(event(msg()), None)
        finally:
            os.environ.pop("DB_PORT")
            os.environ["DB_HOST"] = self.dir
            self.db.reset()
        self.assertEqual(self.app.handler(event(msg()), None), {"batchItemFailures": []})
        self.assertEqual(self.count(), 1)

    def test_stale_connection_is_replaced_transparently(self):
        self.app.handler(event(msg()), None)
        cur = self.db.get_connection().cursor()
        cur.execute("SELECT pg_backend_pid()")
        pid = cur.fetchone()[0]
        self.query("SELECT pg_terminate_backend(%s)", (pid,))
        self.assertEqual(self.app.handler(event(msg(offset_ms=50)), None), {"batchItemFailures": []})
        self.assertEqual(self.count(), 2)
        cur = self.db.get_connection().cursor()
        cur.execute("SELECT pg_backend_pid()")
        self.assertNotEqual(cur.fetchone()[0], pid)

    def test_failed_transaction_leaves_no_partial_rows(self):
        bad = event(msg(), msg(offset_ms=50))
        original = self.store.insert_rows

        def boom(cur, ms):
            original(cur, ms)
            raise RuntimeError("збій після вставки")

        self.store.insert_rows = boom
        try:
            with self.assertRaises(RuntimeError):
                self.app.handler(bad, None)
        finally:
            self.store.insert_rows = original
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.app.handler(bad, None), {"batchItemFailures": []})
        self.assertEqual(self.count(), 2)


class ConcurrencyTest(DbCase):
    def test_overlapping_batches_from_parallel_workers_create_no_duplicates(self):
        import processing
        self.app.handler(event(msg(offset_ms=-1000)), None)
        errors = []
        keys = [msg(offset_ms=i * 20, value=20 + (i % 5) * 0.1) for i in range(60)]

        def worker(seed):
            try:
                conn = self.db._connect()
                for start in range(0, 60, 10):
                    window = keys[(start + seed * 5) % 50: (start + seed * 5) % 50 + 10]
                    parsed = [processing.parse(json.dumps(m, ensure_ascii=False)) for m in window]
                    self.app._process(conn, parsed)
                    conn.commit()
                conn.close()
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        distinct = self.query("SELECT count(DISTINCT measured_at) FROM measurements")[0][0]
        self.assertEqual(self.count(), distinct)


class StatsTest(DbCase):
    def test_stats_action(self):
        self.app.handler(event(msg(value=20.0), msg(value=40.0, offset_ms=50), msg("hum-01", "humidity", 120.0)), None)
        s = self.app.handler({"action": "stats"}, None)
        self.assertEqual(s["total_rows"], 3)
        by = {t["sensor_type"]: t for t in s["by_type"]}
        self.assertEqual((by["temperature"]["rows"], by["temperature"]["anomalies"]), (2, 1))
        self.assertEqual(by["humidity"]["out_of_range"], 1)
        self.assertEqual(len(s["latest"]), 3)
        self.assertEqual(set(s["pipeline_latency_seconds"]), {"avg", "p95", "max"})
        json.dumps(s)

    def test_unknown_action(self):
        self.assertIn("error", self.app.handler({"action": "drop"}, None))


if __name__ == "__main__":
    unittest.main()
