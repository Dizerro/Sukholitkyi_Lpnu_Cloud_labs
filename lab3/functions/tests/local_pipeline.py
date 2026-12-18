#!/usr/bin/env python3
"""Наскрізна локальна перевірка конвеєра без AWS:

    емулятор -> приймач (код Lambda) -> SQS (moto, з чергою недоставлених) -> «тригер» -> обробник -> PostgreSQL

«Тригер» імітує event source mapping: забирає пачки до 10 повідомлень, викликає обробник, видаляє успішні й
повертає в чергу ті, що обробник назвав у batchItemFailures. Частину підтверджень навмисно «губить», щоб було
повторне доставлення. Окремо підкидає отруйні повідомлення.

    cd lab3/functions && pip install -r requirements-dev.txt
    python3 tests/local_pipeline.py --seconds 15
"""
import argparse
import importlib.util
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("AWS_DEFAULT_REGION", "eu-north-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

import boto3  # noqa: E402
import pgserver  # noqa: E402
from moto import mock_aws  # noqa: E402

FUNCTIONS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FUNCTIONS / "tests"))
sys.path.insert(0, str(FUNCTIONS / "processor"))
sys.path.insert(0, str(FUNCTIONS / "common"))
import local_apigw  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=15)
    ap.add_argument("--lost-ack", type=float, default=0.15, help="частка повідомлень, підтвердження яких «губиться»")
    ap.add_argument("--port", type=int, default=8095)
    args = ap.parse_args()

    pgdir = tempfile.mkdtemp(prefix="pgpipe")
    server = pgserver.get_server(pgdir)
    os.environ.update(DB_HOST=pgdir, DB_USER="postgres", DB_NAME="postgres", DB_PASSWORD="", DB_SSLMODE="disable",
                      API_KEY="secret123", LOG_LEVEL="WARNING")
    failed = []

    def check(ok, text):
        print(("  OK   " if ok else "  ПОМИЛКА  ") + text)
        if not ok:
            failed.append(text)

    with mock_aws():
        sqs = boto3.client("sqs")
        dlq_url = sqs.create_queue(QueueName="dlq")["QueueUrl"]
        dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        queue_url = sqs.create_queue(QueueName="measurements", Attributes={
            "VisibilityTimeout": "1",
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "3"}),
        })["QueueUrl"]
        os.environ["QUEUE_URL"] = queue_url

        receiver = load("receiver_app", FUNCTIONS / "receiver" / "app.py")
        processor = load("processor_app", FUNCTIONS / "processor" / "app.py")
        from iot_common import db

        http = ThreadingHTTPServer(("127.0.0.1", args.port), local_apigw.make_handler(receiver, sqs, queue_url))
        http.daemon_threads = True
        threading.Thread(target=http.serve_forever, daemon=True).start()

        stop = threading.Event()
        counters = {"batches": 0, "lost_acks": 0, "poison_reported": 0, "handler_errors": 0}

        def trigger():
            consumer = boto3.client("sqs")
            while not stop.is_set():
                r = consumer.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=1,
                                             AttributeNames=["ApproximateReceiveCount"])
                msgs = r.get("Messages", [])
                if not msgs:
                    continue
                event = {"Records": [{"messageId": m["MessageId"], "body": m["Body"],
                                      "attributes": {"ApproximateReceiveCount": m["Attributes"]["ApproximateReceiveCount"]}}
                                     for m in msgs]}
                try:
                    result = processor.handler(event, None)
                except Exception as e:  # noqa: BLE001
                    counters["handler_errors"] += 1
                    print("  помилка обробника:", repr(e))
                    continue
                counters["batches"] += 1
                bad = {f["itemIdentifier"] for f in result["batchItemFailures"]}
                counters["poison_reported"] += len(bad)
                for m in msgs:
                    if m["MessageId"] in bad:
                        continue
                    if random.random() < args.lost_ack:
                        counters["lost_acks"] += 1
                        continue
                    consumer.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])

        poller = threading.Thread(target=trigger, daemon=True)
        poller.start()

        print(f"1) емулятор {args.seconds} с проти локального шлюзу, ймовірність «втраченого підтвердження» {args.lost_ack}")
        env = {**os.environ, "EMULATOR_URL": f"http://127.0.0.1:{args.port}/measurements", "EMULATOR_API_KEY": "secret123"}
        emu = subprocess.run(
            [sys.executable, str(FUNCTIONS.parent / "emulator" / "emulator.py"), "--config",
             str(FUNCTIONS.parent / "emulator" / "config.example.toml"), "--duration", str(args.seconds)],
            env=env, capture_output=True, text=True, timeout=args.seconds + 60)
        match = re.search(r"надіслано=(\d+), успішно=(\d+), помилок=(\d+)", emu.stdout)
        sent, ok, errors = map(int, match.groups())
        print(f"   емулятор: надіслано={sent} успішно={ok} помилок={errors}")

        print("2) підкидаю отруйні повідомлення прямо в чергу (повз приймач)")
        poison = ["це не json", json.dumps({"sensor_id": "x"}),
                  json.dumps({"sensor_id": "temp-01", "sensor_type": "temperature", "value": 1, "unit": "bar",
                              "location": {"lat": 1, "lon": 1}, "measured_at": "2026-12-14T10:00:00Z"})]
        for body in poison:
            sqs.send_message(QueueUrl=queue_url, MessageBody=body)

        print("3) чекаю, поки черга спорожніє і отруйні дійдуть до черги недоставлених")
        deadline = time.time() + 60
        while time.time() < deadline:
            attrs = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["All"])["Attributes"]
            in_queue = int(attrs["ApproximateNumberOfMessages"]) + int(attrs["ApproximateNumberOfMessagesNotVisible"])
            in_dlq = int(sqs.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["ApproximateNumberOfMessages"])
                         ["Attributes"]["ApproximateNumberOfMessages"])
            if in_queue == 0 and in_dlq >= len(poison):
                break
            time.sleep(1)
        stop.set()
        poller.join(timeout=5)
        http.shutdown()

        dlq_bodies = []
        while True:
            r = sqs.receive_message(QueueUrl=dlq_url, MaxNumberOfMessages=10)
            if not r.get("Messages"):
                break
            dlq_bodies += [m["Body"] for m in r["Messages"]]

        conn = db._connect()
        cur = conn.cursor()
        cur.execute("SELECT count(*), count(DISTINCT (sensor_id, measured_at)), count(*) FILTER (WHERE anomaly), "
                    "count(*) FILTER (WHERE status = 'out_of_range'), count(*) FILTER (WHERE deviation IS NOT NULL) "
                    "FROM measurements")
        rows, distinct, anomalies, out_of_range, with_dev = cur.fetchone()
        cur.execute("SELECT sensor_type, count(*) FROM measurements GROUP BY 1 ORDER BY 1")
        by_type = dict(cur.fetchall())
        cur.execute("SELECT count(*) FROM (SELECT sensor_id, measured_at FROM measurements GROUP BY 1, 2 HAVING count(*) > 1) d")
        dup_keys = cur.fetchone()[0]
        conn.close()

        print("\nрезультат:")
        print(f"   пачок оброблено: {counters['batches']}, «втрачених підтверджень»: {counters['lost_acks']} "
              f"(тобто стільки повторних доставлень), відхилено обробником: {counters['poison_reported']}")
        print(f"   у базі: рядків={rows}, за типами={by_type}, аномалій={anomalies} (поза діапазоном {out_of_range}), "
              f"з відхиленням={with_dev}")
        print(f"   у черзі недоставлених: {len(dlq_bodies)}\n")

        check(errors == 0, "емулятор: 0 помилок надсилання")
        check(counters["handler_errors"] == 0, "обробник не кидав винятків")
        check(counters["lost_acks"] > 0, "повторне доставлення справді відбувалось (перевірка має сенс)")
        check(rows == ok, f"ідемпотентність: рядків у базі ({rows}) = прийнятих приймачем ({ok}), попри повторні доставлення")
        check(rows == distinct and dup_keys == 0, "у базі немає дублів за (sensor_id, measured_at)")
        check(set(by_type) == {"temperature", "humidity", "illuminance"}, "у базі всі три типи датчиків")
        check(anomalies > 0, "аномалії (викиди емулятора) виявлено")
        check(len(dlq_bodies) == len(poison) and sorted(dlq_bodies) == sorted(poison),
              "усі отруйні повідомлення (і лише вони) опинились у черзі недоставлених")
        check(rows > 0 and with_dev >= rows - 3 - out_of_range, "відхилення обчислено майже для всіх рядків")

    server.cleanup()
    shutil.rmtree(pgdir, ignore_errors=True)
    print("\nПІДСУМОК:", "УСПІХ" if not failed else f"ПРОВАЛ ({len(failed)})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
