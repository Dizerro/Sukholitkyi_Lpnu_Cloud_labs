#!/usr/bin/env python3
"""Емулятор IoT-датчиків (лабораторна робота 3, завдання 1).

Емулює три датчики різного типу. Кожен датчик працює зі своєю частотою (20-100 мс між
надсиланнями) і шле кожне вимірювання окремим HTTP POST на задану адресу з ключем у
заголовку x-api-key. Раз на кілька секунд пише в журнал кількість надісланих повідомлень
і кількість помилок.

Конфігурація: файл TOML (--config) і змінні середовища (мають пріоритет над файлом):
  EMULATOR_URL, EMULATOR_API_KEY, EMULATOR_DURATION_SECONDS,
  EMULATOR_INTERVALS_MS="temp-01=50,hum-01=30,lux-01=80"
"""
import argparse
import asyncio
import logging
import math
import os
import random
import signal
import sys
import time
import tomllib
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

ALLOWED_TYPES = ("temperature", "humidity", "illuminance")
DEFAULT_UNITS = {"temperature": "°C", "humidity": "%", "illuminance": "lx"}
MIN_INTERVAL_MS, MAX_INTERVAL_MS = 20, 100

DEFAULT_SENSORS = [
    {"sensor_id": "temp-01", "sensor_type": "temperature", "interval_ms": 50, "lat": 49.8397, "lon": 24.0297},
    {"sensor_id": "hum-01", "sensor_type": "humidity", "interval_ms": 30, "lat": 49.8412, "lon": 24.0315},
    {"sensor_id": "lux-01", "sensor_type": "illuminance", "interval_ms": 80, "lat": 49.8385, "lon": 24.0268},
]

log = logging.getLogger("emulator")


class ConfigError(Exception):
    pass


@dataclass
class SensorCfg:
    sensor_id: str
    sensor_type: str
    unit: str
    interval_ms: int
    lat: float
    lon: float


@dataclass
class Config:
    url: str
    api_key: str
    timeout: float
    max_in_flight: int
    duration: float
    log_every: float
    anomaly_probability: float
    sensors: list


def load_config(path):
    raw = {}
    if path:
        try:
            with open(path, "rb") as f:
                raw = tomllib.load(f)
        except FileNotFoundError:
            raise ConfigError(f"файл конфігурації не знайдено: {path}")
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"помилка в {path}: {e}")

    target, run = raw.get("target", {}), raw.get("run", {})
    env = os.environ

    try:
        cfg = Config(
            url=env.get("EMULATOR_URL", target.get("url", "http://localhost:8080/measurements")),
            api_key=env.get("EMULATOR_API_KEY", target.get("api_key", "")),
            timeout=float(target.get("timeout_seconds", 5)),
            max_in_flight=int(target.get("max_in_flight", 200)),
            duration=float(env.get("EMULATOR_DURATION_SECONDS", run.get("duration_seconds", 300))),
            log_every=float(run.get("log_every_seconds", 5)),
            anomaly_probability=float(run.get("anomaly_probability", 0.01)),
            sensors=[],
        )
    except (TypeError, ValueError) as e:
        raise ConfigError(f"некоректне значення в конфігурації: {e}")

    overrides = {}
    if env.get("EMULATOR_INTERVALS_MS"):
        for part in env["EMULATOR_INTERVALS_MS"].split(","):
            try:
                sid, ms = part.split("=")
                overrides[sid.strip()] = int(ms)
            except ValueError:
                raise ConfigError(f"EMULATOR_INTERVALS_MS: не розумію '{part}', очікую 'id=мс'")

    for s in raw.get("sensors") or DEFAULT_SENSORS:
        try:
            stype = s["sensor_type"]
            cfg.sensors.append(SensorCfg(
                sensor_id=s["sensor_id"],
                sensor_type=stype,
                unit=s.get("unit", DEFAULT_UNITS.get(stype, "")),
                interval_ms=int(overrides.pop(s["sensor_id"], s["interval_ms"])),
                lat=float(s["lat"]),
                lon=float(s["lon"]),
            ))
        except KeyError as e:
            raise ConfigError(f"у датчика {s} немає обов'язкового поля {e}")
    if overrides:
        raise ConfigError(f"EMULATOR_INTERVALS_MS містить невідомі датчики: {', '.join(overrides)}")

    validate(cfg)
    return cfg


def validate(cfg):
    if not cfg.url.startswith(("http://", "https://")):
        raise ConfigError(f"адреса має починатись з http:// або https://: {cfg.url}")
    if not cfg.sensors:
        raise ConfigError("не задано жодного датчика")
    ids = [s.sensor_id for s in cfg.sensors]
    if len(set(ids)) != len(ids):
        raise ConfigError("sensor_id мають бути унікальними")
    for s in cfg.sensors:
        if s.sensor_type not in ALLOWED_TYPES:
            raise ConfigError(f"{s.sensor_id}: тип '{s.sensor_type}' не з переліку {ALLOWED_TYPES}")
        if not MIN_INTERVAL_MS <= s.interval_ms <= MAX_INTERVAL_MS:
            raise ConfigError(f"{s.sensor_id}: частота {s.interval_ms} мс поза діапазоном "
                              f"{MIN_INTERVAL_MS}-{MAX_INTERVAL_MS} мс")
        if not (-90 <= s.lat <= 90 and -180 <= s.lon <= 180):
            raise ConfigError(f"{s.sensor_id}: некоректні координати")
    if cfg.max_in_flight < 1 or cfg.timeout <= 0 or cfg.log_every <= 0:
        raise ConfigError("max_in_flight, timeout_seconds і log_every_seconds мають бути додатними")
    if not 0 <= cfg.anomaly_probability <= 1:
        raise ConfigError("anomaly_probability має бути від 0 до 1")

class SignalModel:
    """Повільна зміна значення навколо добової норми. Іноді (anomaly_probability)
    віддає викид, щоб було що знаходити обробці (перевірка діапазону, аномалії).
    Викид не змінює внутрішній стан датчика."""

    def __init__(self, sensor_type, rng, anomaly_probability):
        self.type, self.rng, self.p_anomaly = sensor_type, rng, anomaly_probability
        self.cloud = rng.uniform(0.5, 1.0)  # лише для освітленості
        self.v = self._target(datetime.now(timezone.utc)) + rng.gauss(0, 0.5)

    def _target(self, now):
        h = now.hour + now.minute / 60
        if self.type == "temperature":
            return 21 + 3 * math.sin(2 * math.pi * (h - 9) / 24)
        if self.type == "humidity":
            return 55 - 8 * math.sin(2 * math.pi * (h - 9) / 24)
        daylight = math.sin(math.pi * (h - 6) / 12) if 6 <= h <= 18 else 0.0
        return 100 + 25000 * max(0.0, daylight)

    def next(self, now):
        r = self.rng
        if self.type == "temperature":
            self.v += 0.05 * (self._target(now) - self.v) + r.gauss(0, 0.12)
            value = self.v
        elif self.type == "humidity":
            self.v = min(95.0, max(5.0, self.v + 0.05 * (self._target(now) - self.v) + r.gauss(0, 0.3)))
            value = self.v
        else:
            self.cloud = min(1.0, max(0.3, self.cloud + r.gauss(0, 0.01)))
            value = self._target(now) * self.cloud * (1 + r.gauss(0, 0.02))

        if r.random() < self.p_anomaly:
            if self.type == "temperature":
                value += r.choice((-1, 1)) * r.uniform(15, 30)
            elif self.type == "humidity":
                value += r.choice((-1, 1)) * r.uniform(30, 50)
            else:
                value *= r.uniform(3, 6)
        return round(value, 2)


class Sensor:
    def __init__(self, cfg, anomaly_probability):
        self.cfg = cfg
        self.model = SignalModel(cfg.sensor_type, random.Random(), anomaly_probability)
        self._last_ms = 0

    def message(self):
        now = datetime.now(timezone.utc)
        ms = int(now.timestamp() * 1000)
        if ms <= self._last_ms:
            ms = self._last_ms + 1
        self._last_ms = ms
        dt = datetime.fromtimestamp(ms // 1000, tz=timezone.utc)
        measured_at = dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms % 1000:03d}Z"
        return {
            "sensor_id": self.cfg.sensor_id,
            "sensor_type": self.cfg.sensor_type,
            "value": self.model.next(now),
            "unit": self.cfg.unit,
            "location": {"lat": self.cfg.lat, "lon": self.cfg.lon},
            "measured_at": measured_at,
        }

class Stats:
    def __init__(self):
        self.sent, self.ok, self.errors = Counter(), Counter(), Counter()
        self.error_kinds = Counter()
        self.logged_errors = 0

    def total(self, counter):
        return sum(counter.values())

    def error(self, sensor_id, kind, detail):
        self.errors[sensor_id] += 1
        self.error_kinds[kind] += 1
        if self.logged_errors < 5:
            self.logged_errors += 1
            log.warning("помилка надсилання %s: %s %s", sensor_id, kind, detail)


async def send(client, cfg, sensor, msg, stats, sem):
    sid = sensor.cfg.sensor_id
    try:
        r = await client.post(cfg.url, json=msg, headers={"x-api-key": cfg.api_key})
        if 200 <= r.status_code < 300:
            stats.ok[sid] += 1
        else:
            stats.error(sid, f"HTTP {r.status_code}", r.text[:200])
    except Exception as e:
        stats.error(sid, type(e).__name__, str(e)[:200])
    finally:
        sem.release()


async def sensor_loop(sensor, client, cfg, stats, stop, sem):
    interval = sensor.cfg.interval_ms / 1000
    loop = asyncio.get_running_loop()
    next_t = loop.time()
    pending = set()
    while not stop.is_set():
        delay = next_t - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)
            if stop.is_set():
                break
        next_t += interval
        if loop.time() - next_t > 1.0:
            next_t = loop.time()
        await sem.acquire()
        stats.sent[sensor.cfg.sensor_id] += 1
        task = asyncio.create_task(send(client, cfg, sensor, sensor.message(), stats, sem))
        pending.add(task)
        task.add_done_callback(pending.discard)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def reporter(cfg, sensors, stats, stop):
    last_sent, last_t = 0, time.monotonic()
    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=cfg.log_every)
            return
        except asyncio.TimeoutError:
            pass
        now, sent = time.monotonic(), stats.total(stats.sent)
        rate = (sent - last_sent) / (now - last_t)
        last_sent, last_t = sent, now
        per_sensor = " | ".join(
            f"{s.cfg.sensor_id}: {stats.sent[s.cfg.sensor_id]}/{stats.errors[s.cfg.sensor_id]}"
            for s in sensors)
        log.info("надіслано=%d помилок=%d (%.0f повід./с) | надіслано/помилок: %s",
                 sent, stats.total(stats.errors), rate, per_sensor)


async def amain(cfg):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    if cfg.duration > 0:
        loop.call_later(cfg.duration, stop.set)

    sensors = [Sensor(s, cfg.anomaly_probability) for s in cfg.sensors]
    stats, sem = Stats(), asyncio.Semaphore(cfg.max_in_flight)

    log.info("старт: адреса=%s, ключ %s, тривалість=%s", cfg.url,
             "задано" if cfg.api_key else "НЕ задано",
             f"{cfg.duration:.0f} с" if cfg.duration > 0 else "до Ctrl+C")
    for s in cfg.sensors:
        log.info("  датчик %s (%s, %s) кожні %d мс", s.sensor_id, s.sensor_type, s.unit, s.interval_ms)

    limits = httpx.Limits(max_connections=cfg.max_in_flight, max_keepalive_connections=cfg.max_in_flight)
    t0 = time.monotonic()
    async with httpx.AsyncClient(timeout=cfg.timeout, limits=limits) as client:
        rep = asyncio.create_task(reporter(cfg, sensors, stats, stop))
        await asyncio.gather(*(sensor_loop(s, client, cfg, stats, stop, sem) for s in sensors))
        stop.set()
        await rep
    elapsed = time.monotonic() - t0

    sent, errors = stats.total(stats.sent), stats.total(stats.errors)
    log.info("зупинено через %.1f с: надіслано=%d, успішно=%d, помилок=%d, у середньому %.1f повід./с",
             elapsed, sent, stats.total(stats.ok), errors, sent / elapsed if elapsed else 0)
    for s in cfg.sensors:
        i = s.sensor_id
        log.info("  %s: надіслано=%d, успішно=%d, помилок=%d", i, stats.sent[i], stats.ok[i], stats.errors[i])
    if stats.error_kinds:
        log.info("  помилки за видами: %s", dict(stats.error_kinds))
    return 1 if sent and not stats.total(stats.ok) else 0


def main():
    ap = argparse.ArgumentParser(description="Емулятор IoT-датчиків")
    ap.add_argument("--config", default=None, help="файл конфігурації TOML (інакше типові значення)")
    ap.add_argument("--duration", type=float, default=None, help="тривалість у секундах (0 = до Ctrl+C)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = load_config(args.config)
        if args.duration is not None:
            cfg.duration = args.duration
    except ConfigError as e:
        log.error("помилка конфігурації: %s", e)
        return 2
    return asyncio.run(amain(cfg))


if __name__ == "__main__":
    sys.exit(main())
