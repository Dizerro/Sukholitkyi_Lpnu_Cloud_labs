STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS measurements (
        sensor_id      text             NOT NULL,
        measured_at    timestamptz      NOT NULL,
        sensor_type    text             NOT NULL,
        value          double precision NOT NULL,
        unit           text             NOT NULL,
        value_raw      double precision NOT NULL,
        unit_raw       text             NOT NULL,
        lat            double precision NOT NULL,
        lon            double precision NOT NULL,
        status         text             NOT NULL CHECK (status IN ('ok', 'out_of_range')),
        prev_value     double precision,
        deviation      double precision,
        anomaly        boolean          NOT NULL DEFAULT false,
        anomaly_reason text,
        category       text,
        received_at    timestamptz,
        processed_at   timestamptz      NOT NULL DEFAULT now(),
        PRIMARY KEY (sensor_id, measured_at)
    )
    """,
]

SCHEMA_LOCK_ID = 727301
