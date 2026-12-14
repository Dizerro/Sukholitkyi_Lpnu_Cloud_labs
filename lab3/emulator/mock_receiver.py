#!/usr/bin/env python3
"""Локальний приймач-імітація для перевірки емулятора без хмари.

Повторює контракт майбутнього приймача (завдання 2): POST /measurements,
перевірка заголовка x-api-key, валідація полів, відповідь 202 з message_id або
400 з описом помилок. Нічого не зберігає, лише рахує повідомлення.

Запуск:  MOCK_API_KEY=secret python3 mock_receiver.py --port 8080
Без MOCK_API_KEY ключ не перевіряється.
GET /stats повертає лічильники.
"""
import argparse
import json
import os
import threading
import uuid
from collections import Counter
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ALLOWED_TYPES = ("temperature", "humidity", "illuminance")
API_KEY = os.environ.get("MOCK_API_KEY", "")
lock = threading.Lock()
counters = Counter()
by_type = Counter()


def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def validate(body):
    """Повертає список помилок (порожній список = повідомлення коректне)."""
    if not isinstance(body, dict):
        return ["тіло запиту має бути JSON-об'єктом"]
    errors = []
    for field in ("sensor_id", "unit"):
        if not isinstance(body.get(field), str) or not body[field].strip():
            errors.append(f"{field}: обов'язкове непорожнє рядкове поле")
    if body.get("sensor_type") not in ALLOWED_TYPES:
        errors.append(f"sensor_type: має бути одним із {list(ALLOWED_TYPES)}")
    if not is_number(body.get("value")):
        errors.append("value: обов'язкове числове поле")
    loc = body.get("location")
    if not isinstance(loc, dict) or not is_number(loc.get("lat")) or not is_number(loc.get("lon")):
        errors.append("location: потрібен об'єкт з числовими lat і lon")
    elif not (-90 <= loc["lat"] <= 90 and -180 <= loc["lon"] <= 180):
        errors.append("location: lat у межах -90..90, lon у межах -180..180")
    ts = body.get("measured_at")
    if not isinstance(ts, str):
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
        if API_KEY and self.headers.get("x-api-key") != API_KEY:
            with lock:
                counters["unauthorized"] += 1
            return self._reply(401, {"error": "невірний або відсутній x-api-key"})
        try:
            body = json.loads(raw)
        except ValueError:
            with lock:
                counters["rejected"] += 1
            return self._reply(400, {"errors": ["тіло запиту не є коректним JSON"]})
        errors = validate(body)
        if errors:
            with lock:
                counters["rejected"] += 1
            return self._reply(400, {"errors": errors})
        with lock:
            counters["accepted"] += 1
            by_type[body["sensor_type"]] += 1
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
