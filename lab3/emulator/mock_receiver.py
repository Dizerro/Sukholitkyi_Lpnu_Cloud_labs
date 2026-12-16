#!/usr/bin/env python3
"""Локальний приймач-імітація для перевірки емулятора без хмари.

Повторює контракт майбутнього приймача (завдання 2): POST /measurements,
перевірка заголовка x-api-key, валідація полів, відповідь 202 з message_id або
400 з описом помилок. Нічого не зберігає, лише рахує повідомлення.

Запуск:  MOCK_API_KEY=secret python3 mock_receiver.py --port 8080
Без MOCK_API_KEY ключ не перевіряється.
GET /stats повертає лічильники.

Імітація збоїв (для перевірки повторних спроб емулятора):
  MOCK_FAIL_RATE=0.3        частка запитів, що отримують 503 ДО обробки (повідомлення не прийняте)
  MOCK_FAIL_AFTER_RATE=0.2  частка запитів, що отримують 503 ПІСЛЯ прийняття (відповідь «загубилась»):
                            повтор такого запиту створює дублікат, тому в /stats є лічильник duplicates
"""
import argparse
import json
import math
import os
import random
import re
import threading
import uuid
from collections import Counter
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ALLOWED_TYPES = ("temperature", "humidity", "illuminance")
SENSOR_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
MAX_UNIT_LEN = 16
API_KEY = os.environ.get("MOCK_API_KEY", "")
FAIL_RATE = float(os.environ.get("MOCK_FAIL_RATE", "0"))
FAIL_AFTER_RATE = float(os.environ.get("MOCK_FAIL_AFTER_RATE", "0"))
seen = set()
lock = threading.Lock()
counters = Counter()
by_type = Counter()


def is_number(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def reject_constant(name):
    raise ValueError(name)


def validate(body):
    """Повертає список помилок (порожній список = повідомлення коректне)."""
    if not isinstance(body, dict):
        return ["тіло запиту має бути JSON-об'єктом"]
    errors = []
    sid = body.get("sensor_id")
    if not isinstance(sid, str) or not SENSOR_ID_RE.match(sid):
        errors.append("sensor_id: обов'язковий рядок до 64 символів із літер, цифр та _ . : -")
    unit = body.get("unit")
    if not isinstance(unit, str) or not unit.strip() or len(unit) > MAX_UNIT_LEN:
        errors.append(f"unit: обов'язковий непорожній рядок до {MAX_UNIT_LEN} символів")
    if body.get("sensor_type") not in ALLOWED_TYPES:
        errors.append(f"sensor_type: має бути одним із {list(ALLOWED_TYPES)}")
    if not is_number(body.get("value")):
        errors.append("value: обов'язкове скінченне число")
    loc = body.get("location")
    if not isinstance(loc, dict) or not is_number(loc.get("lat")) or not is_number(loc.get("lon")):
        errors.append("location: потрібен об'єкт з числовими lat і lon")
    elif not (-90 <= loc["lat"] <= 90 and -180 <= loc["lon"] <= 180):
        errors.append("location: lat у межах -90..90, lon у межах -180..180")
    ts = body.get("measured_at")
    if not isinstance(ts, str) or len(ts) > 40:
        errors.append("measured_at: обов'язкове поле, час ISO 8601 в UTC")
    else:
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
                errors.append("measured_at: час має бути в UTC (суфікс Z або +00:00)")
        except ValueError:
            errors.append("measured_at: не схоже на час ISO 8601")
    return errors


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _reply(self, code, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/stats":
            with lock:
                self._reply(200, {"counters": dict(counters), "by_type": dict(by_type)})
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if self.path != "/measurements":
            return self._reply(404, {"error": "not found"})
        if FAIL_RATE and random.random() < FAIL_RATE:
            with lock:
                counters["failed_before"] += 1
            return self._reply(503, {"message": "Service Unavailable"})
        if API_KEY and self.headers.get("x-api-key") != API_KEY:
            with lock:
                counters["unauthorized"] += 1
            return self._reply(401, {"error": "невірний або відсутній x-api-key"})
        try:
            body = json.loads(raw, parse_constant=reject_constant)
        except ValueError:
            with lock:
                counters["rejected"] += 1
            return self._reply(400, {"errors": ["тіло запиту не є коректним JSON"]})
        errors = validate(body)
        if errors:
            with lock:
                counters["rejected"] += 1
            return self._reply(400, {"errors": errors})
        key = (body["sensor_id"], body["measured_at"])
        with lock:
            counters["accepted"] += 1
            by_type[body["sensor_type"]] += 1
            if key in seen:
                counters["duplicates"] += 1
            seen.add(key)
        if FAIL_AFTER_RATE and random.random() < FAIL_AFTER_RATE:
            with lock:
                counters["failed_after"] += 1
            return self._reply(503, {"message": "Service Unavailable"})
        self._reply(202, {"message_id": str(uuid.uuid4())})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()
    server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    server.daemon_threads = True
    print(f"мок-приймач слухає :{args.port}, ключ {'перевіряється' if API_KEY else 'не перевіряється'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        with lock:
            print("підсумок:", dict(counters), dict(by_type), flush=True)


if __name__ == "__main__":
    main()
