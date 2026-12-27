import sqlite3
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg.IntegrityError)
DATABASE_ERRORS = (sqlite3.OperationalError, psycopg.OperationalError, PoolTimeout)

SCHEMA = """
CREATE TABLE IF NOT EXISTS actors (
 id TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('customer','restaurant','rider','admin')),
 email TEXT UNIQUE, password_hash TEXT, lat REAL, lng REAL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS riders (
 spatial_id INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE REFERENCES actors(id),
 capacity INTEGER NOT NULL CHECK(capacity BETWEEN 1 AND 10),
 load INTEGER NOT NULL DEFAULT 0, reserved INTEGER NOT NULL DEFAULT 0,
 lat REAL NOT NULL, lng REAL NOT NULL, last_seen REAL NOT NULL,
 client_timestamp REAL NOT NULL DEFAULT 0, online INTEGER NOT NULL DEFAULT 1,
 CHECK(load >= 0 AND reserved >= 0 AND load + reserved <= capacity)
);
CREATE VIRTUAL TABLE IF NOT EXISTS rider_geo USING rtree(spatial_id, min_lat, max_lat, min_lng, max_lng);
CREATE INDEX IF NOT EXISTS riders_online ON riders(online,last_seen);
CREATE TRIGGER IF NOT EXISTS rider_geo_insert AFTER INSERT ON riders BEGIN
 INSERT INTO rider_geo VALUES(NEW.spatial_id, NEW.lat, NEW.lat, NEW.lng, NEW.lng);
END;
CREATE TRIGGER IF NOT EXISTS rider_geo_update AFTER UPDATE OF lat,lng ON riders BEGIN
 UPDATE rider_geo SET min_lat=NEW.lat,max_lat=NEW.lat,min_lng=NEW.lng,max_lng=NEW.lng
 WHERE spatial_id=NEW.spatial_id;
END;
CREATE TABLE IF NOT EXISTS orders (
 id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES actors(id),
 restaurant_id TEXT NOT NULL REFERENCES actors(id),
 status TEXT NOT NULL CHECK(status IN ('PLACED','ACCEPTED','READY','PICKED_UP','DELIVERED','CANCELLED')),
 total INTEGER NOT NULL CHECK(total > 0), items TEXT NOT NULL,
 delivery_lat REAL NOT NULL, delivery_lng REAL NOT NULL,
 pickup_lat REAL NOT NULL, pickup_lng REAL NOT NULL,
 paid INTEGER NOT NULL DEFAULT 0, rider_id TEXT REFERENCES riders(id),
 created_at REAL NOT NULL, updated_at REAL NOT NULL, ready_at REAL, promised_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_rider ON orders(rider_id,status);
CREATE INDEX IF NOT EXISTS orders_customer ON orders(customer_id);
CREATE TABLE IF NOT EXISTS idempotency (
 customer_id TEXT NOT NULL, key TEXT NOT NULL, request_hash TEXT NOT NULL,
 order_id TEXT NOT NULL REFERENCES orders(id), PRIMARY KEY(customer_id,key)
);
CREATE TABLE IF NOT EXISTS dispatch_jobs (
 order_id TEXT PRIMARY KEY REFERENCES orders(id), run_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS dispatch_due ON dispatch_jobs(run_at);
CREATE TABLE IF NOT EXISTS offers (
 id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id), rider_id TEXT NOT NULL REFERENCES riders(id),
 status TEXT NOT NULL CHECK(status IN ('PENDING','ACCEPTED','EXPIRED','CANCELLED')),
 created_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_offer ON offers(order_id) WHERE status='PENDING';
CREATE UNIQUE INDEX IF NOT EXISTS one_accepted_offer ON offers(order_id) WHERE status='ACCEPTED';
CREATE INDEX IF NOT EXISTS rider_offers ON offers(rider_id,status);
CREATE INDEX IF NOT EXISTS expire_offers ON offers(status,expires_at);
CREATE INDEX IF NOT EXISTS order_offer_history ON offers(order_id,rider_id,created_at);
CREATE TABLE IF NOT EXISTS payment_events (
 id TEXT PRIMARY KEY, body_hash TEXT NOT NULL, order_id TEXT NOT NULL, received_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL REFERENCES orders(id),
 type TEXT NOT NULL, payload TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS events_order ON events(order_id,id);
CREATE INDEX IF NOT EXISTS events_age ON events(created_at);
CREATE TABLE IF NOT EXISTS rate_limits (
 key TEXT PRIMARY KEY, "window" INTEGER NOT NULL, count INTEGER NOT NULL
);
PRAGMA user_version=1;
"""


class ResultRow(dict):
    """Named fields plus positional scalar access, matching sqlite3.Row."""

    def __init__(self, names, values):
        super().__init__(zip(names, values, strict=True))
        self.values_tuple = values

    def __getitem__(self, key):
        return self.values_tuple[key] if isinstance(key, int) else super().__getitem__(key)


def row_factory(cursor):
    names = [column.name for column in cursor.description] if cursor.description else []
    return lambda values: ResultRow(names, values)


class PostgresConnection:
    dialect = "postgres"

    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, parameters=None):
        # Templates are application-owned; user values remain bound parameters.
        if sql.strip() == "BEGIN":
            sql = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"
        return self.connection.execute(sql.replace("?", "%s"), parameters)


class Database:
    def __init__(self, path: str, url: str = ""):
        self.path = path
        self.postgres = bool(url)
        self.pool = (
            ConnectionPool(
                conninfo=url,
                min_size=0,
                max_size=20,
                open=False,
                timeout=20,
                max_idle=60,
                kwargs={
                    "autocommit": True,
                    "row_factory": row_factory,
                    "prepare_threshold": None,
                    "connect_timeout": 15,
                },
            )
            if url
            else None
        )

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def initialize(self):
        if self.postgres:
            self.pool.open()
            with self.pool.connection() as conn, conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(742019001)")
                conn.execute(Path(__file__).with_name("schema_postgres.sql").read_text())
            return
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.read() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def read(self):
        if self.postgres:
            with self.pool.connection() as conn:
                yield PostgresConnection(conn)
            return
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self):
        if self.postgres:
            with self.pool.connection() as conn, conn.transaction():
                # Transaction-scoped coordinator preserves invariants across API threads.
                conn.execute(
                    "SET LOCAL lock_timeout = '15s'; SET LOCAL statement_timeout = '30s'; "
                    "SELECT pg_advisory_xact_lock(742019001)"
                )
                # Buffer consecutive writes in one network flush. Reads synchronize the pipeline.
                with conn.pipeline():
                    yield PostgresConnection(conn)
            return
        with self.read() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def close(self):
        if self.pool:
            self.pool.close()
