"""Приймач вимірювань (лабораторна робота 3, завдання 2).

Lambda за HTTP API Gateway: POST /measurements.
Робить рівно три речі, нічого більше:
  1. перевіряє ключ доступу в заголовку x-api-key;
  2. валідує обов'язкові поля повідомлення;
  3. кладе повідомлення в чергу SQS (без обробки) і відповідає 202 з ідентифікатором повідомлення.

Відповіді: 202 {"message_id"} | 400 {"errors": [...]} | 401 | 413 | 500.
Змінні середовища (задаються в Terraform): QUEUE_URL, API_KEY, LOG_LEVEL.
"""
import base64
import hmac
import json
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

QUEUE_URL = os.environ["QUEUE_URL"]
API_KEY = os.environ["API_KEY"]

ALLOWED_TYPES = ("temperature", "humidity", "illuminance")
SENSOR_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
MAX_UNIT_LEN = 16
MAX_BODY_BYTES = 4096

sqs = boto3.client(
    "sqs",
    config=Config(connect_timeout=2, read_timeout=3, retries={"max_attempts": 2, "mode": "standard"}),
)


def _response(status, payload):
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json; charset=utf-8"},
        "body": json.dumps(payload, ensure_ascii=False),
    }


def _is_number(v):
    """Число, але не bool, не NaN і не нескінченність."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def _parse_utc(ts):
    if not isinstance(ts, str) or len(ts) > 40:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
        return None
    return dt


def validate(body):
    """Повертає (очищене_повідомлення, список_помилок). Невідомі поля відкидаються."""
    if not isinstance(body, dict):
        return None, ["тіло запиту має бути JSON-об'єктом"]
    errors = []

    sid = body.get("sensor_id")
    if not isinstance(sid, str) or not SENSOR_ID_RE.match(sid):
        errors.append("sensor_id: обов'язковий рядок до 64 символів із літер, цифр та _ . : -")
    if body.get("sensor_type") not in ALLOWED_TYPES:
        errors.append(f"sensor_type: має бути одним із {list(ALLOWED_TYPES)}")
    if not _is_number(body.get("value")):
        errors.append("value: обов'язкове скінченне число")
    unit = body.get("unit")
    if not isinstance(unit, str) or not unit.strip() or len(unit) > MAX_UNIT_LEN:
        errors.append(f"unit: обов'язковий непорожній рядок до {MAX_UNIT_LEN} символів")

    loc = body.get("location")
    if not isinstance(loc, dict) or not _is_number(loc.get("lat")) or not _is_number(loc.get("lon")):
        errors.append("location: потрібен об'єкт з числовими lat і lon")
    elif not (-90 <= loc["lat"] <= 90 and -180 <= loc["lon"] <= 180):
        errors.append("location: lat у межах -90..90, lon у межах -180..180")

    if _parse_utc(body.get("measured_at")) is None:
        errors.append("measured_at: обов'язковий час ISO 8601 в UTC, напр. 2026-12-14T10:31:46.353Z")

    if errors:
        return None, errors
    clean = {
        "sensor_id": sid,
        "sensor_type": body["sensor_type"],
        "value": body["value"],
        "unit": unit,
        "location": {"lat": loc["lat"], "lon": loc["lon"]},
        "measured_at": body["measured_at"],
    }
    return clean, []


def _reject_constant(name):
    raise ValueError(f"недопустима константа {name}")


def handler(event, context):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}

    supplied = headers.get("x-api-key", "")
    if not hmac.compare_digest(supplied.encode("utf-8"), API_KEY.encode("utf-8")):
        log.warning("відхилено: відсутній або невірний x-api-key")
        return _response(401, {"error": "невірний або відсутній x-api-key"})

    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw)
    if len(raw) > MAX_BODY_BYTES:
        return _response(413, {"error": f"тіло запиту завелике (ліміт {MAX_BODY_BYTES} байт)"})
    try:
        body = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, UnicodeDecodeError):
        return _response(400, {"errors": ["тіло запиту не є коректним JSON"]})

    clean, errors = validate(body)
    if errors:
        log.info("400: %s", errors)
        return _response(400, {"errors": errors})

    clean["received_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    try:
        sent = sqs.send_message(
            QueueUrl=QUEUE_URL,
            MessageBody=json.dumps(clean, ensure_ascii=False, separators=(",", ":")),
        )
    except (BotoCoreError, ClientError):
        log.exception("не вдалося покласти повідомлення в чергу")
        return _response(500, {"error": "тимчасова помилка, повторіть запит"})

    log.debug("прийнято %s %s", clean["sensor_id"], sent["MessageId"])
    return _response(202, {"message_id": sent["MessageId"]})
