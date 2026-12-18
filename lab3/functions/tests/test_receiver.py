"""Тести приймача. Запуск з каталогу lab3/functions:
    pip install -r requirements-dev.txt
    python -m unittest discover -s tests -v
SQS підміняється бібліотекою moto, до AWS тести не звертаються.
"""
import base64
import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("AWS_DEFAULT_REGION", "eu-north-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["API_KEY"] = "test-key-123"

import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from moto import mock_aws  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def load_receiver():
    """Приймач і обробник мають однакову назву файла app.py, тому завантажуємо під унікальною назвою."""
    spec = importlib.util.spec_from_file_location("receiver_app", ROOT / "receiver" / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

VALID = {
    "sensor_id": "temp-01",
    "sensor_type": "temperature",
    "value": 21.37,
    "unit": "°C",
    "location": {"lat": 49.8397, "lon": 24.0297},
    "measured_at": "2026-12-14T10:31:46.353Z",
}


def event(body=None, key="test-key-123", raw=None, headers=None, b64=False):
    h = {"content-type": "application/json"}
    if key is not None:
        h["x-api-key"] = key
    h.update(headers or {})
    payload = raw if raw is not None else json.dumps(body, ensure_ascii=False)
    if b64:
        payload = base64.b64encode(payload.encode()).decode()
    return {"version": "2.0", "routeKey": "POST /measurements", "headers": h, "body": payload,
            "isBase64Encoded": b64}


@mock_aws
class ReceiverTest(unittest.TestCase):
    def setUp(self):
        self.sqs = boto3.client("sqs")
        os.environ["QUEUE_URL"] = self.sqs.create_queue(QueueName="m")["QueueUrl"]
        self.app = load_receiver()  # модуль створює клієнт SQS під час завантаження, тому це всередині moto

    def queue_messages(self):
        out = []
        while True:
            r = self.sqs.receive_message(QueueUrl=os.environ["QUEUE_URL"], MaxNumberOfMessages=10)
            if not r.get("Messages"):
                return out
            out += [json.loads(m["Body"]) for m in r["Messages"]]

    def call(self, **kw):
        return self.app.handler(event(**kw), None)

    # ---- успішний шлях
    def test_valid_returns_202_with_message_id_and_enqueues(self):
        r = self.call(body=VALID)
        self.assertEqual(r["statusCode"], 202)
        mid = json.loads(r["body"])["message_id"]
        self.assertTrue(mid)
        msgs = self.queue_messages()
        self.assertEqual(len(msgs), 1)
        self.assertEqual({k: msgs[0][k] for k in VALID}, VALID)
        self.assertRegex(msgs[0]["received_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")

    def test_unicode_unit_survives(self):
        self.call(body=VALID)
        self.assertEqual(self.queue_messages()[0]["unit"], "°C")

    def test_extra_fields_are_dropped(self):
        self.call(body={**VALID, "evil": "x", "location": {"lat": 1, "lon": 2, "alt": 9}})
        m = self.queue_messages()[0]
        self.assertNotIn("evil", m)
        self.assertEqual(m["location"], {"lat": 1, "lon": 2})

    def test_integer_value_and_plus_zero_offset_accepted(self):
        r = self.call(body={**VALID, "value": 22, "measured_at": "2026-12-14T10:31:46+00:00"})
        self.assertEqual(r["statusCode"], 202)

    def test_header_name_case_insensitive(self):
        e = event(body=VALID, key=None, headers={"X-Api-Key": "test-key-123"})
        self.assertEqual(self.app.handler(e, None)["statusCode"], 202)

    def test_base64_body(self):
        self.assertEqual(self.call(body=VALID, b64=True)["statusCode"], 202)

    # ---- ключ
    def test_missing_wrong_and_nonascii_key_give_401_and_nothing_enqueued(self):
        for key in (None, "", "wrong", "test-key-123x", "ключ"):
            r = self.call(body=VALID, key=key)
            self.assertEqual(r["statusCode"], 401, key)
        self.assertEqual(self.queue_messages(), [])

    def test_key_checked_before_body(self):
        r = self.call(raw="це не json", key="wrong")
        self.assertEqual(r["statusCode"], 401)

    # ---- 400
    def test_bad_json_and_non_object(self):
        for raw in ("", "це не json", "{", "[1,2]", "42", "null", '"x"'):
            r = self.call(raw=raw)
            self.assertEqual(r["statusCode"], 400, raw)
            self.assertIn("errors", json.loads(r["body"]))

    def test_nan_and_infinity_rejected(self):
        for lit in ("NaN", "Infinity", "-Infinity"):
            raw = json.dumps(VALID).replace("21.37", lit)
            self.assertEqual(self.call(raw=raw)["statusCode"], 400, lit)

    def test_huge_integer_is_rejected_not_crash(self):
        raw = json.dumps(VALID).replace("21.37", "9" * 400)
        self.assertEqual(self.call(raw=raw)["statusCode"], 400)

    def test_each_required_field_missing(self):
        for field in VALID:
            body = {k: v for k, v in VALID.items() if k != field}
            r = self.call(body=body)
            self.assertEqual(r["statusCode"], 400, field)
            self.assertTrue(any(e.startswith(field) for e in json.loads(r["body"])["errors"]), field)

    def test_bad_values(self):
        bad = [
            {"sensor_type": "wind"}, {"sensor_type": None}, {"sensor_type": ["temperature"]},
            {"value": "21"}, {"value": True}, {"value": None},
            {"sensor_id": ""}, {"sensor_id": "a b"}, {"sensor_id": "a/b"}, {"sensor_id": "x" * 65}, {"sensor_id": 5},
            {"unit": ""}, {"unit": "   "}, {"unit": "x" * 17}, {"unit": 5},
            {"location": None}, {"location": {"lat": 1}}, {"location": {"lat": "1", "lon": 2}},
            {"location": {"lat": 91, "lon": 0}}, {"location": {"lat": 0, "lon": 181}},
            {"measured_at": "вчора"}, {"measured_at": 123}, {"measured_at": "2026-12-14T10:31:46"},
            {"measured_at": "2026-12-14T10:31:46+02:00"}, {"measured_at": "2026-12-14"},
        ]
        for patch in bad:
            r = self.call(body={**VALID, **patch})
            self.assertEqual(r["statusCode"], 400, patch)

    def test_all_errors_reported_together(self):
        r = self.call(body={"sensor_id": "", "sensor_type": "x"})
        self.assertGreaterEqual(len(json.loads(r["body"])["errors"]), 5)

    def test_error_body_is_readable_utf8(self):
        r = self.call(body={})
        self.assertIn("обов'язков", r["body"])  # не \u-екрановане
        self.assertIn("utf-8", r["headers"]["content-type"])

    def test_invalid_never_enqueued(self):
        self.call(body={**VALID, "value": "x"})
        self.assertEqual(self.queue_messages(), [])

    # ---- інше
    def test_oversized_body_413(self):
        r = self.call(raw=json.dumps({**VALID, "pad": "x" * 5000}))
        self.assertEqual(r["statusCode"], 413)

    def test_queue_failure_gives_500_without_leaking_details(self):
        err = ClientError({"Error": {"Code": "ServiceUnavailable", "Message": "secret-internal"}}, "SendMessage")
        with mock.patch.object(self.app.sqs, "send_message", side_effect=err):
            r = self.call(body=VALID)
        self.assertEqual(r["statusCode"], 500)
        self.assertNotIn("secret-internal", r["body"])

    def test_every_message_gets_distinct_id(self):
        ids = {json.loads(self.call(body=VALID)["body"])["message_id"] for _ in range(5)}
        self.assertEqual(len(ids), 5)


class MockParityTest(unittest.TestCase):
    """Локальний мок-приймач з емулятора має ухвалювати/відхиляти ті самі повідомлення, що й справжній."""

    def test_same_verdict_on_a_corpus(self):
        spec = importlib.util.spec_from_file_location("mock_receiver", ROOT.parent / "emulator" / "mock_receiver.py")
        mock_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mock_mod)
        with mock_aws():
            boto3.client("sqs")  # щоб імпорт app не потребував мережі
            os.environ["QUEUE_URL"] = "http://x/q"
            app = load_receiver()
        cases = [VALID, {}, [], {**VALID, "value": True}, {**VALID, "value": "1"}, {**VALID, "sensor_id": "a b"},
                 {**VALID, "sensor_id": "x" * 65}, {**VALID, "unit": "x" * 17}, {**VALID, "sensor_type": "wind"},
                 {**VALID, "measured_at": "2026-12-14T10:31:46+02:00"}, {**VALID, "measured_at": "x"},
                 {**VALID, "location": {"lat": 99, "lon": 0}}, {**VALID, "value": float("inf")},
                 {**VALID, "value": 10 ** 400}, {**VALID, "value": 22}]
        for c in cases:
            _, errors = app.validate(c)
            self.assertEqual(not errors, not mock_mod.validate(c), c)


if __name__ == "__main__":
    unittest.main()
