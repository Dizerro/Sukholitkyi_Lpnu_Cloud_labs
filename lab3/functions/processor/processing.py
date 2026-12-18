"""Логіка обробки вимірювань без доступу до бази: розбір, перерахунок одиниць, перевірка діапазону,
відхилення від попереднього вимірювання, позначення аномалій."""
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

CANONICAL_UNIT = {"temperature": "°C", "humidity": "%", "illuminance": "lx"}

# Фізично можливі значення. Вимірювання поза діапазоном зберігається зі статусом out_of_range
# і не береться за базу для порівняння з наступними.
VALID_RANGE = {
    "temperature": (-50.0, 60.0),
    "humidity": (0.0, 100.0),
    "illuminance": (0.0, 120000.0),
}

# Різкий стрибок відносно попереднього вимірювання того самого датчика.
JUMP_ABSOLUTE = {"temperature": 5.0, "humidity": 15.0}  # у канонічних одиницях (°C, %)
JUMP_RELATIVE_ILLUMINANCE = 1.0  # зміна більш ніж на 100 % від попереднього значення


class PoisonMessage(Exception):
    """Повідомлення не можна обробити ніколи (некоректний JSON, невідомий тип або одиниця).
    Повторні спроби марні, тому воно має потрапити в чергу недоставлених."""


@dataclass
class Measurement:
    sensor_id: str
    sensor_type: str
    measured_at: datetime
    value_raw: float
    unit_raw: str
    value: float
    unit: str
    lat: float
    lon: float
    received_at: Optional[datetime]
    status: str = "ok"
    category: Optional[str] = None
    prev_value: Optional[float] = None
    deviation: Optional[float] = None
    anomaly: bool = False
    anomaly_reason: Optional[str] = None

    @property
    def key(self):
        return (self.sensor_id, self.measured_at)


def to_canonical(sensor_type, value, unit):
    """Перерахунок у канонічну одиницю типу датчика: °C, %, lx."""
    if sensor_type == "temperature":
        if unit == "°C":
            result = value
        elif unit == "°F":
            result = (value - 32) * 5 / 9
        elif unit == "K":
            result = value - 273.15
        else:
            raise PoisonMessage(f"temperature: непідтримувана одиниця {unit!r}")
    elif sensor_type == "humidity":
        if unit != "%":
            raise PoisonMessage(f"humidity: непідтримувана одиниця {unit!r}")
        result = value
    elif sensor_type == "illuminance":
        if unit == "lx":
            result = value
        elif unit == "klx":
            result = value * 1000
        else:
            raise PoisonMessage(f"illuminance: непідтримувана одиниця {unit!r}")
    else:
        raise PoisonMessage(f"невідомий sensor_type {sensor_type!r}")
    return round(result, 4)


def light_category(lux):
    if lux < 10:
        return "dark"
    if lux < 1000:
        return "dim"
    if lux < 25000:
        return "bright"
    return "very_bright"


def _reject_constant(name):
    raise ValueError(name)


def _utc(text):
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
        raise ValueError("час не в UTC")
    return dt.astimezone(timezone.utc)


def _number(v, name):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise PoisonMessage(f"{name}: очікується скінченне число")
    return float(v)


def parse(body):
    """Розбір тіла повідомлення з черги. Будь-яка вада перетворюється на PoisonMessage."""
    try:
        data = json.loads(body, parse_constant=_reject_constant)
        if not isinstance(data, dict):
            raise PoisonMessage("тіло не є JSON-об'єктом")
        sensor_id, sensor_type, unit_raw = data["sensor_id"], data["sensor_type"], data["unit"]
        if not isinstance(sensor_id, str) or not sensor_id or not isinstance(unit_raw, str) or not unit_raw:
            raise PoisonMessage("sensor_id і unit мають бути непорожніми рядками")
        value_raw = _number(data["value"], "value")
        loc = data["location"]
        lat, lon = _number(loc["lat"], "lat"), _number(loc["lon"], "lon")
        measured_at = _utc(data["measured_at"])
        try:
            received_at = _utc(data["received_at"]) if data.get("received_at") else None
        except (ValueError, TypeError):
            received_at = None
    except PoisonMessage:
        raise
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError) as e:
        raise PoisonMessage(f"{type(e).__name__}: {e}") from e

    value = to_canonical(sensor_type, value_raw, unit_raw)
    low, high = VALID_RANGE[sensor_type]
    m = Measurement(sensor_id=sensor_id, sensor_type=sensor_type, measured_at=measured_at,
                    value_raw=value_raw, unit_raw=unit_raw, value=value, unit=CANONICAL_UNIT[sensor_type],
                    lat=lat, lon=lon, received_at=received_at)
    if not low <= value <= high:
        m.status = "out_of_range"
    if sensor_type == "illuminance" and m.status == "ok":
        m.category = light_category(value)
    return m


def is_jump(sensor_type, value, prev_value):
    delta = abs(value - prev_value)
    if sensor_type == "illuminance":
        return delta / max(prev_value, 1.0) > JUMP_RELATIVE_ILLUMINANCE
    return delta > JUMP_ABSOLUTE[sensor_type]


def assess_batch(measurements, stored_prev):
    """Обчислює відхилення і аномалії для пачки.

    stored_prev: {(sensor_id, measured_at): (час, значення)}, останнє збережене коректне вимірювання
    цього датчика ДО поточного. Попереднім вважається пізніше з двох: збережене або раніше в цій самій
    пачці. Повертає (список без дублікатів за ключем, у порядку датчик/час), кількість дублікатів пачки."""
    unique = {}
    for m in measurements:
        unique.setdefault(m.key, m)
    ordered = sorted(unique.values(), key=lambda m: (m.sensor_id, m.measured_at))

    last_ok_in_batch = {}
    for m in ordered:
        candidates = []
        if m.key in stored_prev:
            candidates.append(stored_prev[m.key])
        if m.sensor_id in last_ok_in_batch:
            candidates.append(last_ok_in_batch[m.sensor_id])
        prev = max(candidates, key=lambda c: c[0]) if candidates else None

        if m.status != "ok":
            m.anomaly, m.anomaly_reason = True, "out_of_range"
        elif prev is not None:
            m.prev_value = prev[1]
            m.deviation = round(m.value - prev[1], 4)
            if is_jump(m.sensor_type, m.value, prev[1]):
                m.anomaly, m.anomaly_reason = True, "jump"
        if m.status == "ok":
            last_ok_in_batch[m.sensor_id] = (m.measured_at, m.value)
    return ordered, len(measurements) - len(unique)
