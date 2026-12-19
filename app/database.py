"""SQLite state for observations, alerts, run outcomes and Browse usage."""

import sqlite3
import sys
import time
from contextlib import contextmanager
from decimal import Decimal
from typing import NamedTuple

from .http_utils import IntegrationError

DAY = 24 * 60 * 60

LISTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    product_id TEXT NOT NULL,
    external_item_id TEXT NOT NULL,
    seller_user_id TEXT NOT NULL,
    currency TEXT NOT NULL,
    fixed_price INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    baseline_price TEXT,
    baseline_at INTEGER,
    notified_at INTEGER,
    PRIMARY KEY (product_id, external_item_id)
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS check_runs (
    id INTEGER PRIMARY KEY,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    status TEXT NOT NULL,
    results_count INTEGER,
    error_message TEXT
);
CREATE TABLE IF NOT EXISTS browse_calls (
    called_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS browse_calls_time ON browse_calls (called_at);
CREATE TABLE IF NOT EXISTS deletion_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    generation INTEGER NOT NULL
);
INSERT OR IGNORE INTO deletion_state VALUES (1, 0);
"""


@contextmanager
def process_lock(path):
    """Release the OS lock on exit, including if the process is killed."""
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise IntegrationError("Could not lock tracker state. Check for another tracker process.") from None
        yield


class AlertState(NamedTuple):
    last_alert_at: int | None
    baseline: Decimal | None


class Database:
    def __init__(self, path, *, clock=time.time, recover_runs=True):
        self.path = path
        self.clock = clock
        self.recover_runs = recover_runs

    def __enter__(self):
        self.connection = sqlite3.connect(self.path)
        try:
            self.connection.execute("PRAGMA secure_delete = ON")
            self.connection.executescript(SCHEMA)
            with self.connection:
                self.connection.execute("BEGIN IMMEDIATE")
                self._prepare_listings()
                if self.recover_runs:
                    self.connection.execute(
                        "UPDATE check_runs SET status = 'interrupted', finished_at = ? WHERE status = 'running'",
                        (int(self.clock()),),
                    )
        except BaseException:
            self.connection.close()
            raise
        return self

    def _prepare_listings(self) -> None:
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(listings)")}
        if columns and "seller_user_id" not in columns:
            if self.connection.execute("SELECT 1 FROM listings LIMIT 1").fetchone():
                raise IntegrationError("Existing listing rows lack seller IDs and require an operator decision")
            # The preview created an empty table with the old schema.
            self.connection.execute("DROP TABLE listings")
        self.connection.execute(LISTINGS_SCHEMA)
        self.connection.execute("CREATE INDEX IF NOT EXISTS listings_seller ON listings (seller_user_id)")

    def __exit__(self, *exc):
        self.connection.close()

    def reserve_browse_call(self, limit):
        """Charge every attempted HTTP search, including retries, before sending it."""
        now = int(self.clock())
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute("DELETE FROM browse_calls WHERE called_at < ?", (now - DAY,))
            count, oldest = self.connection.execute("SELECT COUNT(*), MIN(called_at) FROM browse_calls").fetchone()
            if count >= limit:
                wait = oldest + DAY + 1 - now
                raise IntegrationError(f"Local Browse budget exhausted (oldest call expires in {wait} seconds)")
            self.connection.execute("INSERT INTO browse_calls (called_at) VALUES (?)", (now,))

    def prune(self, retention_hours):
        now = int(self.clock())
        with self.connection:
            self.connection.execute("DELETE FROM check_runs WHERE started_at <= ?", (now - 30 * DAY,))
            if retention_hours is not None:
                cutoff = now - retention_hours * 3600
                self.connection.execute("DELETE FROM listings WHERE last_seen_at <= ?", (cutoff,))
                self.connection.execute(
                    "UPDATE listings SET baseline_price = NULL, baseline_at = NULL WHERE baseline_at <= ?",
                    (cutoff,),
                )

    def begin_run(self):
        with self.connection:
            cursor = self.connection.execute(
                "INSERT INTO check_runs (started_at, status) VALUES (?, 'running')",
                (int(self.clock()),),
            )
            return cursor.lastrowid

    def finish_run(self, run_id, status, count, error):
        with self.connection:
            self.connection.execute(
                """UPDATE check_runs SET finished_at = ?, status = ?, results_count = ?, error_message = ?
                   WHERE id = ?""",
                (int(self.clock()), status, count, error, run_id),
            )

    def deletion_generation(self):
        return self.connection.execute("SELECT generation FROM deletion_state WHERE singleton = 1").fetchone()[0]

    def delete_account(self, seller_user_id):
        with self.connection:
            deleted = self.connection.execute("DELETE FROM listings WHERE seller_user_id = ?", (seller_user_id,))
            self.connection.execute("UPDATE deletion_state SET generation = generation + 1 WHERE singleton = 1")
            return deleted.rowcount

    def observe(self, product_id, listing, seller_user_id, generation) -> AlertState:
        now = int(self.clock())
        amount = str(listing.price)
        key = (product_id, listing.item_id)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            if self.deletion_generation() != generation:
                raise IntegrationError("A deletion notice arrived during this search. Retry on the next check.")
            previous = self.connection.execute(
                """SELECT seller_user_id, currency, fixed_price, baseline_price, notified_at
                   FROM listings WHERE product_id = ? AND external_item_id = ?""",
                key,
            ).fetchone()
            self.connection.execute(
                """INSERT INTO listings (product_id, external_item_id, seller_user_id, currency,
                                         fixed_price, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT (product_id, external_item_id) DO UPDATE SET
                       seller_user_id = excluded.seller_user_id, currency = excluded.currency,
                       fixed_price = excluded.fixed_price, last_seen_at = excluded.last_seen_at,
                       notified_at = CASE WHEN listings.seller_user_id = excluded.seller_user_id THEN listings.notified_at END,
                       baseline_price = CASE WHEN listings.seller_user_id = excluded.seller_user_id THEN listings.baseline_price END,
                       baseline_at = CASE WHEN listings.seller_user_id = excluded.seller_user_id THEN listings.baseline_at END""",
                (*key, seller_user_id, listing.currency, listing.fixed_price, now),
            )
            if previous is None:
                return AlertState(None, None)
            previous_seller, currency, fixed_price, baseline, last_alert_at = previous
            if previous_seller != seller_user_id or last_alert_at is None:
                return AlertState(None, None)
            if (currency, fixed_price) != (listing.currency, listing.fixed_price) or baseline is None:
                # Restart comparisons after currency or buying format changes, or expiry.
                self.connection.execute(
                    """UPDATE listings SET baseline_price = ?, baseline_at = ?
                       WHERE product_id = ? AND external_item_id = ?""",
                    (amount, now, *key),
                )
                return AlertState(last_alert_at, listing.price)
            return AlertState(last_alert_at, Decimal(baseline))

    def mark_notified(self, product_id, listing, *, update_price):
        now = int(self.clock())
        key = (product_id, listing.item_id)
        with self.connection:
            if update_price:
                self.connection.execute(
                    """UPDATE listings SET baseline_price = ?, baseline_at = ?, notified_at = ?
                       WHERE product_id = ? AND external_item_id = ?""",
                    (str(listing.price), now, now, *key),
                )
            else:
                self.connection.execute(
                    "UPDATE listings SET notified_at = ? WHERE product_id = ? AND external_item_id = ?",
                    (now, *key),
                )
