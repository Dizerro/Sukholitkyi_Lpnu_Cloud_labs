"""Тести логіки повторних спроб емулятора (без мережі: httpx.MockTransport).
Запуск з каталогу lab3/emulator:  python3 -m unittest -v test_emulator
"""
import asyncio
import json
import unittest

import httpx

import emulator as e


def make_cfg(retries=3):
    return e.Config(url="http://x/measurements", api_key="k", timeout=1, retries=retries, retry_base_ms=1,
                    max_in_flight=10, duration=1, log_every=1, anomaly_probability=0,
                    sensors=[e.SensorCfg("temp-01", "temperature", "°C", 50, 49.8, 24.0)])


def run_send(responses, retries=3):
    """responses: список кодів (int) або винятків; повертає (stats, отримані тіла запитів)."""
    cfg, stats, bodies = make_cfg(retries), e.Stats(), []
    it = iter(responses)

    def handler(request):
        bodies.append(json.loads(request.content))
        r = next(it)
        if isinstance(r, Exception):
            raise r
        return httpx.Response(r, json={"x": 1})

    async def go():
        sem = asyncio.Semaphore(1)
        await sem.acquire()
        sensor = e.Sensor(cfg.sensors[0], 0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await e.send(client, cfg, sensor, sensor.message(), stats, sem)
        assert not sem.locked(), "семафор має бути звільнений"

    asyncio.run(go())
    return stats, bodies


class RetryTest(unittest.TestCase):
    def test_success_first_try(self):
        st, b = run_send([202])
        self.assertEqual((st.ok["temp-01"], st.total(st.retries), st.total(st.errors)), (1, 0, 0))

    def test_recovers_after_transient_503(self):
        st, b = run_send([503, 503, 202])
        self.assertEqual((st.ok["temp-01"], st.retries["temp-01"], st.recovered["temp-01"], st.total(st.errors)),
                         (1, 2, 1, 0))
        self.assertEqual(st.failed_attempts["HTTP 503"], 2)

    def test_retries_same_message_with_same_timestamp(self):
        st, b = run_send([503, 429, 202])
        self.assertEqual(len(b), 3)
        self.assertEqual(b[0], b[1])
        self.assertEqual(b[1], b[2])

    def test_network_error_is_retried(self):
        st, b = run_send([httpx.ConnectTimeout("t"), httpx.ReadError("r"), 202])
        self.assertEqual((st.ok["temp-01"], st.recovered["temp-01"]), (1, 1))

    def test_gives_up_after_retries_exhausted(self):
        st, b = run_send([503] * 4)
        self.assertEqual((st.ok["temp-01"], st.errors["temp-01"], st.retries["temp-01"]), (0, 1, 3))
        self.assertEqual(len(b), 4)
        self.assertEqual(st.error_kinds["HTTP 503"], 1)

    def test_permanent_errors_are_not_retried(self):
        for code in (400, 401, 403, 404, 413):
            st, b = run_send([code])
            self.assertEqual((len(b), st.errors["temp-01"], st.total(st.retries)), (1, 1, 0), code)

    def test_retries_disabled(self):
        st, b = run_send([503], retries=0)
        self.assertEqual((len(b), st.errors["temp-01"]), (1, 1))

    def test_each_retryable_status(self):
        for code in (429, 500, 502, 503, 504):
            st, _ = run_send([code, 202])
            self.assertEqual(st.recovered["temp-01"], 1, code)

    def test_backoff_grows_and_is_capped(self):
        cfg = make_cfg()
        cfg.retry_base_ms = 200
        lo = [min(2.0, 0.2 * 2 ** a) * 0.5 for a in range(6)]
        hi = [min(2.0, 0.2 * 2 ** a) for a in range(6)]
        for a in range(6):
            for _ in range(50):
                self.assertTrue(lo[a] <= e.backoff_seconds(cfg, a) <= hi[a])
        self.assertLessEqual(hi[-1], 2.0)


if __name__ == "__main__":
    unittest.main()
