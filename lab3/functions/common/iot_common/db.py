import os
import ssl

import pg8000.dbapi
from pg8000 import exceptions as pg_exceptions

from . import schema

DEFAULT_CA = os.path.join(os.path.dirname(__file__), "rds-global-bundle.pem")

_conn = None
_schema_ready = False

CONNECTION_ERRORS = (pg_exceptions.InterfaceError, OSError, ssl.SSLError)


def _connect():
    host = os.environ["DB_HOST"]
    port = int(os.environ.get("DB_PORT", "5432"))
    kwargs = {
        "user": os.environ["DB_USER"],
        "password": os.environ.get("DB_PASSWORD"),
        "database": os.environ["DB_NAME"],
        "timeout": 5,
    }
    if host.startswith("/"):
        kwargs["unix_sock"] = f"{host}/.s.PGSQL.{port}"
    else:
        kwargs["host"] = host
        kwargs["port"] = port

    if os.environ.get("DB_SSLMODE", "verify-full") != "disable":
        kwargs["ssl_context"] = ssl.create_default_context(cafile=os.environ.get("DB_SSL_CA", DEFAULT_CA))
    return pg8000.dbapi.connect(**kwargs)


def ensure_schema(conn):
    cur = conn.cursor()
    cur.execute("SELECT pg_advisory_lock(%s)", (schema.SCHEMA_LOCK_ID,))
    try:
        for statement in schema.STATEMENTS:
            cur.execute(statement)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.execute("SELECT pg_advisory_unlock(%s)", (schema.SCHEMA_LOCK_ID,))
        conn.commit()


def reset():
    global _conn, _schema_ready
    if _conn is not None:
        try:
            _conn.close()
        except Exception:
            pass
    _conn = None
    _schema_ready = False


def get_connection():
    global _conn, _schema_ready
    if _conn is None:
        _conn = _connect()
        _schema_ready = False
    if not _schema_ready:
        ensure_schema(_conn)
        _schema_ready = True
    return _conn


def run(fn):
    """Виконує fn(conn) у транзакції. Одна повторна спроба, якщо збилося з'єднання (воно могло протухнути
    між викликами). Повтор безпечний, бо запис ідемпотентний."""
    for attempt in (1, 2):
        conn = None
        try:
            conn = get_connection()
            result = fn(conn)
            conn.commit()
            return result
        except CONNECTION_ERRORS:
            reset()
            if attempt == 2:
                raise
        except Exception:
            try:
                if conn is not None:
                    conn.rollback()
            except Exception:
                reset()
            raise
