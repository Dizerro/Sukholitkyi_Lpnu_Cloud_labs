#!/usr/bin/env python3
"""Локальний стенд: імітує HTTP API Gateway (формат подій 2.0) і чергу SQS (moto),
щоб перевірити приймач разом з емулятором без AWS.

    cd lab3/functions && pip install -r requirements-dev.txt
    API_KEY=secret123 python3 tests/local_apigw.py --port 8080
    # в іншому терміналі:
    EMULATOR_API_KEY=secret123 python3 ../emulator/emulator.py --duration 10

GET /_queue повертає кількість повідомлень у черзі.
"""
import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("AWS_DEFAULT_REGION", "eu-north-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("API_KEY", "secret123")

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "receiver"))


def make_handler(app, sqs, queue_url):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, status, body, ctype="application/json; charset=utf-8"):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/_queue":
                attrs = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["ApproximateNumberOfMessages"])
                return self._send(200, json.dumps({"messages": int(attrs["Attributes"]["ApproximateNumberOfMessages"])}))
            self._send(404, '{"message":"Not Found"}')

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8", "replace")
            if self.path != "/measurements":
                return self._send(404, '{"message":"Not Found"}')
            event = {  # формат HTTP API payload 2.0: імена заголовків у нижньому регістрі
                "version": "2.0", "routeKey": "POST /measurements", "rawPath": "/measurements",
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": raw, "isBase64Encoded": False,
            }
            result = app.handler(event, None)
            self._send(result["statusCode"], result["body"], result["headers"]["content-type"])

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()
    with mock_aws():
        sqs = boto3.client("sqs")
        queue_url = sqs.create_queue(QueueName="measurements")["QueueUrl"]
        os.environ["QUEUE_URL"] = queue_url
        import app  # імпортуємо вже всередині moto: модуль створює клієнт SQS під час імпорту

        server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(app, sqs, queue_url))
        server.daemon_threads = True
        print(f"локальний стенд слухає :{args.port} (ключ {os.environ['API_KEY']!r}), POST /measurements", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            attrs = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["ApproximateNumberOfMessages"])
            print("у черзі:", attrs["Attributes"]["ApproximateNumberOfMessages"], flush=True)


if __name__ == "__main__":
    main()
