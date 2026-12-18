"""Запити до бази. Усе для пачки виконується кількома запитами, а не по одному на повідомлення."""

COLUMNS = (
    "sensor_id", "measured_at", "sensor_type", "value", "unit", "value_raw", "unit_raw", "lat", "lon",
    "status", "prev_value", "deviation", "anomaly", "anomaly_reason", "category", "received_at",
)

PREV_SQL = """
SELECT t.sensor_id, t.ts, p.measured_at, p.value
FROM unnest(%s::text[], %s::timestamptz[]) AS t(sensor_id, ts)
LEFT JOIN LATERAL (
    SELECT m.measured_at, m.value
    FROM measurements m
    WHERE m.sensor_id = t.sensor_id AND m.measured_at < t.ts AND m.status = 'ok'
    ORDER BY m.measured_at DESC
    LIMIT 1
) p ON true
"""


def fetch_prev(cur, measurements):
    """Для кожного вимірювання пачки: останнє збережене коректне вимірювання того ж датчика до нього.
    Один запит на всю пачку, на кожне вимірювання використовується первинний ключ (sensor_id, measured_at)."""
    if not measurements:
        return {}
    cur.execute(PREV_SQL, ([m.sensor_id for m in measurements], [m.measured_at for m in measurements]))
    result = {}
    for sensor_id, ts, prev_ts, prev_value in cur.fetchall():
        if prev_ts is not None:
            result[(sensor_id, ts)] = (prev_ts, prev_value)
    return result


def insert_rows(cur, measurements):
    """Один INSERT на всю пачку. ON CONFLICT DO NOTHING робить запис ідемпотентним: повторна доставка
    того самого повідомлення не створює дубля. Повертає множину ключів, які справді додано."""
    if not measurements:
        return set()
    row_sql = "(" + ", ".join(["%s"] * len(COLUMNS)) + ")"
    sql = (
        f"INSERT INTO measurements ({', '.join(COLUMNS)}) VALUES " + ", ".join([row_sql] * len(measurements)) +
        " ON CONFLICT (sensor_id, measured_at) DO NOTHING RETURNING sensor_id, measured_at"
    )
    params = []
    for m in measurements:
        params += [m.sensor_id, m.measured_at, m.sensor_type, m.value, m.unit, m.value_raw, m.unit_raw,
                   m.lat, m.lon, m.status, m.prev_value, m.deviation, m.anomaly, m.anomaly_reason,
                   m.category, m.received_at]
    cur.execute(sql, params)
    return {(sensor_id, ts) for sensor_id, ts in cur.fetchall()}


STATS_SQL = {
    "by_type": """
        SELECT sensor_type, count(*), count(*) FILTER (WHERE anomaly),
               count(*) FILTER (WHERE status = 'out_of_range'), min(measured_at), max(measured_at)
        FROM measurements GROUP BY sensor_type ORDER BY sensor_type
    """,
    "latency": """
        SELECT avg(extract(epoch FROM processed_at - received_at)),
               percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM processed_at - received_at)),
               max(extract(epoch FROM processed_at - received_at))
        FROM measurements WHERE received_at IS NOT NULL
    """,
    "latest": """
        SELECT sensor_id, measured_at, sensor_type, value, unit, status, deviation, anomaly, anomaly_reason
        FROM measurements ORDER BY measured_at DESC LIMIT 5
    """,
}


def stats(cur):
    def num(x):
        return None if x is None else round(float(x), 3)

    cur.execute(STATS_SQL["by_type"])
    by_type = [
        {"sensor_type": r[0], "rows": r[1], "anomalies": r[2], "out_of_range": r[3],
         "first": r[4].isoformat(), "last": r[5].isoformat()}
        for r in cur.fetchall()
    ]
    cur.execute(STATS_SQL["latency"])
    avg, p95, mx = cur.fetchone()
    cur.execute(STATS_SQL["latest"])
    latest = [
        {"sensor_id": r[0], "measured_at": r[1].isoformat(), "sensor_type": r[2], "value": r[3], "unit": r[4],
         "status": r[5], "deviation": r[6], "anomaly": r[7], "anomaly_reason": r[8]}
        for r in cur.fetchall()
    ]
    return {
        "total_rows": sum(t["rows"] for t in by_type),
        "by_type": by_type,
        "pipeline_latency_seconds": {"avg": num(avg), "p95": num(p95), "max": num(mx)},
        "latest": latest,
    }
