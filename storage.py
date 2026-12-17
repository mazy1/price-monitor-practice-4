import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from catalog import STORES


SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    sku TEXT NOT NULL COLLATE NOCASE UNIQUE
);
CREATE TABLE IF NOT EXISTS offers (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    store TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    UNIQUE(product_id, store)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    trigger TEXT NOT NULL CHECK(trigger IN ('manual', 'scheduled')),
    status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'interrupted')),
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    finished_at TEXT,
    total INTEGER NOT NULL,
    succeeded INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS only_one_running ON runs(status) WHERE status = 'running';
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY,
    offer_id INTEGER NOT NULL REFERENCES offers(id),
    run_id INTEGER NOT NULL REFERENCES runs(id),
    checked_at TEXT NOT NULL,
    price_kopecks INTEGER CHECK(price_kopecks > 0),
    error TEXT,
    CHECK((price_kopecks IS NULL) != (error IS NULL)),
    UNIQUE(run_id, offer_id)
);
CREATE INDEX IF NOT EXISTS checks_offer ON checks(offer_id, id DESC);
CREATE INDEX IF NOT EXISTS checks_offer_price ON checks(offer_id, price_kopecks);
CREATE TABLE IF NOT EXISTS schedule (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
    interval_minutes INTEGER NOT NULL CHECK(interval_minutes BETWEEN 15 AND 10080),
    next_at TEXT
);
INSERT OR IGNORE INTO schedule VALUES (1, 0, 60, NULL);
"""

ACTIVE_STORES = tuple(STORES)
STORE_PARAMS = ",".join("?" for _ in ACTIVE_STORES)

OFFER_DETAILS = f"""
SELECT o.id, o.store, o.url, latest.checked_at, latest.error,
       success.price_kopecks, success.checked_at AS price_at
FROM offers AS o
LEFT JOIN checks AS latest ON latest.id = (
    SELECT id FROM checks WHERE offer_id=o.id ORDER BY id DESC LIMIT 1
)
LEFT JOIN checks AS success ON success.id = (
    SELECT id FROM checks WHERE offer_id=o.id AND price_kopecks IS NOT NULL ORDER BY id DESC LIMIT 1
)
WHERE o.product_id=? AND o.store IN ({STORE_PARAMS}) ORDER BY o.store;
"""

MINIMUM = f"""
SELECT c.price_kopecks, c.checked_at, o.store, o.url
FROM checks c JOIN offers o ON o.id=c.offer_id
WHERE o.product_id=? AND o.store IN ({STORE_PARAMS}) AND c.price_kopecks IS NOT NULL
ORDER BY c.price_kopecks, c.id DESC LIMIT 1;
"""


def utc_now():
    return datetime.now(timezone.utc)


def stamp(value):
    return value.isoformat(timespec="seconds")


def as_dict(row):
    return dict(row) if row is not None else None


class Storage:
    def __init__(self, path: Path, seed=()):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
            con.execute("BEGIN IMMEDIATE")
            if con.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
                for item in seed:
                    self._insert(con, item["name"], item["sku"], item["offers"])

    @contextmanager
    def connect(self):
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        try:
            with con:
                yield con
        finally:
            con.close()

    @staticmethod
    def _insert(con, name, sku, offers):
        id_ = con.execute("INSERT INTO products(name, sku) VALUES (?, ?)", (name, sku)).lastrowid
        con.executemany("INSERT INTO offers(product_id, store, url) VALUES (?, ?, ?)",
                        ((id_, offer["store"], offer["url"]) for offer in offers))
        return id_

    def add_product(self, name, sku, offers):
        with self.connect() as con:
            try:
                return self._insert(con, name, sku, offers)
            except sqlite3.IntegrityError as exc:
                raise ValueError("Такой артикул или ссылка уже есть в каталоге.") from exc

    def dashboard(self):
        with self.connect() as con:
            con.execute("BEGIN")
            products = []
            for row in con.execute("SELECT * FROM products ORDER BY id"):
                product = dict(row)
                params = (row["id"], *ACTIVE_STORES)
                product["offers"] = [dict(x) for x in con.execute(OFFER_DETAILS, params)]
                product["minimum"] = as_dict(con.execute(MINIMUM, params).fetchone())
                products.append(product)
            return {
                "products": products,
                "runs": [dict(x) for x in con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 10")],
                "schedule": dict(con.execute("SELECT * FROM schedule WHERE id=1").fetchone()),
            }

    def history(self, product_id):
        with self.connect() as con:
            if not con.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
                return None
            return [dict(row) for row in con.execute(f"""
                SELECT c.checked_at, c.price_kopecks, c.error, o.store, o.url, r.trigger
                FROM checks c JOIN offers o ON c.offer_id=o.id JOIN runs r ON c.run_id=r.id
                WHERE o.product_id=? AND o.store IN ({STORE_PARAMS}) ORDER BY c.id DESC LIMIT 100
            """, (product_id, *ACTIVE_STORES))]

    def save_schedule(self, enabled, minutes, now=None):
        now = now or utc_now()
        next_at = stamp(now + timedelta(minutes=minutes)) if enabled else None
        with self.connect() as con:
            con.execute("UPDATE schedule SET enabled=?, interval_minutes=?, next_at=? WHERE id=1",
                        (int(enabled), minutes, next_at))
        return {"enabled": enabled, "interval_minutes": minutes, "next_at": next_at}

    def claim(self, trigger, now=None):
        now = now or utc_now()
        at = stamp(now)
        lease = stamp(now - timedelta(minutes=5))
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("""
                UPDATE runs SET status='interrupted', finished_at=?
                WHERE status='running' AND heartbeat_at<=?
            """, (at, lease))
            if con.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
                return None
            if trigger == "scheduled":
                schedule = con.execute("SELECT * FROM schedule WHERE id=1").fetchone()
                if not schedule["enabled"] or schedule["next_at"] > at:
                    return None
                next_at = stamp(now + timedelta(minutes=schedule["interval_minutes"]))
                con.execute("UPDATE schedule SET next_at=? WHERE id=1", (next_at,))
            offers = [dict(x) for x in con.execute(f"""
                SELECT o.id, o.store, o.url, p.sku FROM offers o JOIN products p ON p.id=o.product_id
                WHERE o.store IN ({STORE_PARAMS})
                ORDER BY o.store, o.id
            """, ACTIVE_STORES)]
            if not offers:
                return None
            run = con.execute("""
                INSERT INTO runs(trigger,status,started_at,heartbeat_at,total)
                VALUES (?,'running',?,?,?)
            """, (trigger, at, at, len(offers)))
            return run.lastrowid, offers

    def record(self, run_id, offer_id, price=None, error=None):
        at = stamp(utc_now())
        with self.connect() as con:
            active = con.execute("""
                UPDATE runs SET heartbeat_at=?, succeeded=succeeded+?, failed=failed+?
                WHERE id=? AND status='running'
            """, (at, int(error is None), int(error is not None), run_id))
            if not active.rowcount:
                return False
            con.execute("""
                INSERT INTO checks(offer_id,run_id,checked_at,price_kopecks,error) VALUES (?,?,?,?,?)
            """, (offer_id, run_id, at, price, error))
            return True

    def finish(self, run_id, interrupted=False):
        with self.connect() as con:
            con.execute("UPDATE runs SET status=?, finished_at=? WHERE id=? AND status='running'",
                        ("interrupted" if interrupted else "completed", stamp(utc_now()), run_id))
