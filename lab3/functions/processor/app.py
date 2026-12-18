"""Обробник вимірювань (лабораторна робота 3, завдання 3).

Тригер: нові повідомлення в черзі SQS (пачками до 10). Одна функція-диспетчер: розгалуження за
sensor_type відбувається в processing.py. Для пачки: розбір, перерахунок одиниць, перевірка діапазону,
пошук попереднього вимірювання (один запит), обчислення відхилення й аномалій, один INSERT.

Відповідь у форматі ReportBatchItemFailures: у чергу повертаються лише невдалі повідомлення,
а успішно оброблені з тієї ж пачки видаляються.
"""
import logging
import os
import time

import processing
import store
from iot_common import db

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))


def _process(conn, measurements):
    cur = conn.cursor()
    stored_prev = store.fetch_prev(cur, measurements)
    ordered, in_batch_duplicates = processing.assess_batch(measurements, stored_prev)
    inserted_keys = store.insert_rows(cur, ordered)
    new = [m for m in ordered if m.key in inserted_keys]
    return {
        "new": new,
        "inserted": len(new),
        "duplicates": len(measurements) - len(new),
        "in_batch_duplicates": in_batch_duplicates,
    }


def handler(event, context):
    if "Records" not in event:
        return _admin(event)

    started = time.monotonic()
    records = event["Records"]
    failures, parsed = [], []
    for rec in records:
        try:
            parsed.append(processing.parse(rec["body"]))
        except processing.PoisonMessage as e:
            count = rec.get("attributes", {}).get("ApproximateReceiveCount")
            log.error("НЕОБРОБЛЮВАНЕ повідомлення id=%s спроба=%s причина=%s", rec["messageId"], count, e)
            failures.append({"itemIdentifier": rec["messageId"]})

    inserted = duplicates = anomalies = out_of_range = 0
    if parsed:
        result = db.run(lambda conn: _process(conn, parsed))
        inserted, duplicates = result["inserted"], result["duplicates"]
        for m in result["new"]:
            if m.anomaly:
                anomalies += 1
                if m.anomaly_reason == "out_of_range":
                    out_of_range += 1
                log.info("АНОМАЛІЯ %s %s=%s%s причина=%s попереднє=%s відхилення=%s",
                         m.sensor_id, m.sensor_type, m.value, m.unit, m.anomaly_reason, m.prev_value, m.deviation)

    log.info("пачка: отримано=%d записано=%d дублікатів=%d аномалій=%d (поза діапазоном %d) відхилено=%d за %.0f мс",
             len(records), inserted, duplicates, anomalies, out_of_range, len(failures),
             (time.monotonic() - started) * 1000)
    return {"batchItemFailures": failures}


def _admin(event):
    """Службовий виклик через `aws lambda invoke` (потрібні IAM-права, через HTTP-шлюз недоступний)."""
    if event.get("action") == "stats":
        return db.run(lambda conn: store.stats(conn.cursor()))
    return {"error": "невідома дія, підтримується {\"action\": \"stats\"}"}
