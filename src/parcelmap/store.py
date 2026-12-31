"""SQLite storage, and the rules that decide which parcel a mail is about."""

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from . import geo
from .carriers import NAMES
from .mailparse import DELIVERED, EXCEPTION, ORDERED, OUT, SHIPPED, Finding, Mail, merchant_key

SCHEMA = """
CREATE TABLE IF NOT EXISTS packages (
  id INTEGER PRIMARY KEY,
  number TEXT UNIQUE,
  carrier INTEGER,
  carrier_name TEXT,
  amazon INTEGER NOT NULL DEFAULT 0,
  merchant TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  renamed INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,
  eta TEXT,
  created TEXT NOT NULL,
  updated TEXT NOT NULL,
  delivered TEXT,
  archived INTEGER NOT NULL DEFAULT 0,
  tracking TEXT NOT NULL DEFAULT 'none',   -- none | registered | rejected
  tracking_error TEXT
);
CREATE TABLE IF NOT EXISTS orders (
  package_id INTEGER NOT NULL REFERENCES packages(id) ON DELETE CASCADE,
  order_id TEXT NOT NULL, PRIMARY KEY (package_id, order_id));
CREATE INDEX IF NOT EXISTS orders_by_id ON orders(order_id);
-- Last-mile numbers of a parcel already tracked under another number.
CREATE TABLE IF NOT EXISTS aliases (
  number TEXT PRIMARY KEY, package_id INTEGER NOT NULL REFERENCES packages(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  package_id INTEGER NOT NULL REFERENCES packages(id) ON DELETE CASCADE,
  time TEXT NOT NULL, description TEXT NOT NULL, location TEXT NOT NULL DEFAULT '',
  lat REAL, lon REAL, source TEXT NOT NULL,
  UNIQUE (package_id, time, description));
CREATE TABLE IF NOT EXISTS mails (
  mailbox TEXT NOT NULL, message_id TEXT NOT NULL, package_id INTEGER REFERENCES packages(id) ON DELETE CASCADE,
  subject TEXT, sender TEXT, date TEXT, UNIQUE (mailbox, message_id, package_id));
CREATE TABLE IF NOT EXISTS seen (mailbox TEXT NOT NULL, message_id TEXT NOT NULL, PRIMARY KEY (mailbox, message_id));
CREATE TABLE IF NOT EXISTS mailboxes (
  email TEXT PRIMARY KEY, token BLOB NOT NULL, last_sync TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""

RANK = {ORDERED: 0, SHIPPED: 1, EXCEPTION: 1, "pickup": 2, OUT: 2, DELIVERED: 3}
EVENT_TEXT = {
    ORDERED: "Order placed", SHIPPED: "Shipped", OUT: "Out for delivery",
    DELIVERED: "Delivered", EXCEPTION: "Delivery problem reported",
}  # fmt: skip


def _items(title: str) -> set[str]:
    """Items of an Amazon title such as "Socks, Paint, and more"."""
    return {i for x in title.split(",") if (i := x.strip().lower()) and i != "and more"}


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def now() -> str:
    return iso(datetime.now(UTC))


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;" + SCHEMA)
        self.lock = threading.RLock()
        self.depth = 0

    @contextmanager
    def tx(self):
        """Nested calls join the outermost transaction."""
        with self.lock:
            self.depth += 1
            try:
                yield self.db
                if self.depth == 1:
                    self.db.commit()
            except BaseException:
                if self.depth == 1:
                    self.db.rollback()
                raise
            finally:
                self.depth -= 1

    def rows(self, sql: str, *args) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args)]

    def one(self, sql: str, *args) -> dict | None:
        return next(iter(self.rows(sql, *args)), None)

    def run(self, sql: str, *args) -> int:
        with self.tx() as db:
            return db.execute(sql, args).rowcount

    def get_kv(self, key: str):
        row = self.one("SELECT value FROM kv WHERE key=?", key)
        return json.loads(row["value"]) if row else None

    def set_kv(self, key: str, value) -> None:
        self.run("INSERT OR REPLACE INTO kv VALUES (?,?)", key, json.dumps(value))

    # --- matching -------------------------------------------------------

    def by_number(self, number: str) -> dict | None:
        return self.one(
            "SELECT * FROM packages WHERE number=? OR id=(SELECT package_id FROM aliases WHERE number=?)", number, number
        )

    def match(self, f: Finding, when: str) -> dict | None:
        """The parcel this finding is about, or None if it is a new one."""
        if f.number and (p := self.by_number(f.number.value)):
            return p

        if f.orders:
            marks = ",".join("?" * len(f.orders))
            same = [
                p
                for p in self.rows(
                    f"SELECT DISTINCT p.* FROM packages p JOIN orders o ON o.package_id=p.id WHERE o.order_id IN ({marks})"
                    " ORDER BY p.id",
                    *f.orders,
                )
                if merchant_key(p["merchant"]) == merchant_key(f.merchant)
            ]
            if f.number:
                # Another number on the same order is a second box, not this one.
                same = [p for p in same if p["number"] is None]
            if titled := [p for p in same if f.title and p["title"] == f.title]:
                return titled[0]
            if f.number or f.status == ORDERED:
                if same:
                    return same[0]
            else:
                # Split orders: the news belongs to the box it moves forward.
                rank = RANK[f.status]
                ahead = [p for p in same if RANK[p["status"]] < rank or p["status"] == EXCEPTION]
                if ahead:
                    return max(ahead, key=lambda p: RANK[p["status"]])
                if same and not f.title:
                    return same[-1]

        # The shop writes "order 123 shipped" and the carrier writes the
        # number: join them when only one parcel from that shop could fit.
        if merchant_key(f.merchant) != "amazon" and f.status != ORDERED:
            since = iso(datetime.fromisoformat(when) - timedelta(days=14))
            open_ones = [
                p
                for p in self.rows(
                    "SELECT p.*, (SELECT count(*) FROM orders WHERE package_id=p.id) AS n_orders FROM packages p"
                    " WHERE status!='delivered' AND created>=?",
                    since,
                )
                if merchant_key(p["merchant"]) == merchant_key(f.merchant)
                and (p["number"] is None if f.number else p["number"] is not None and p["n_orders"] == 0)
                and not (f.number and f.orders and p["n_orders"])
            ]
            if len(open_ones) == 1:
                return open_ones[0]
        return None

    # --- writing --------------------------------------------------------

    def apply(self, mailbox: str, mail: Mail, findings: list[Finding]) -> list[int]:
        when, ids = iso(mail.date), []
        with self.tx() as db:
            for f in findings:
                p = self.match(f, when)
                if p and merchant_key(f.merchant) == "amazon" and f.status != ORDERED:
                    self._combine(p, f, when)
                if p is None:
                    pid = db.execute(
                        "INSERT INTO packages (merchant,title,status,created,updated) VALUES (?,?,?,?,?)",
                        (f.merchant, f.title, f.status, when, when),
                    ).lastrowid
                    p = self.one("SELECT * FROM packages WHERE id=?", pid)
                pid = p["id"]
                if f.number and p["number"] is None:
                    db.execute(
                        "UPDATE packages SET number=?, carrier=?, carrier_name=?, amazon=? WHERE id=?",
                        (f.number.value, f.number.carrier, NAMES.get(f.number.carrier), f.number.amazon, pid),
                    )
                if f.title and not p["title"]:
                    db.execute("UPDATE packages SET title=? WHERE id=?", (f.title, pid))
                if f.eta:
                    db.execute("UPDATE packages SET eta=? WHERE id=?", (f.eta.isoformat(), pid))
                db.executemany("INSERT OR IGNORE INTO orders VALUES (?,?)", [(pid, o) for o in f.orders])
                db.execute(
                    "INSERT OR IGNORE INTO mails VALUES (?,?,?,?,?,?)",
                    (mailbox, mail.id, pid, mail.subject[:300], mail.sender[:200], when),
                )
                self._advance(pid, f.status, when)
                # One mail-sourced event per stage; two senders often report the same one.
                if not self.one(
                    "SELECT 1 FROM events WHERE package_id=? AND source='mail' AND description=?", pid, EVENT_TEXT[f.status]
                ):
                    self.add_event(pid, when, EVENT_TEXT[f.status], source="mail")
                ids.append(pid)
            db.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (mailbox, mail.id))
        return ids

    def _combine(self, p: dict, f: Finding, when: str) -> None:
        """Amazon puts several orders in one box, but its mail may cite only one of them.

        Fold in waiting orders that the mail cites, or whose items account for
        the ones the mail lists beyond this parcel's own.
        """
        if p["status"] != ORDERED:
            return
        extra = _items(f.title) - _items(p["title"])
        since = iso(datetime.fromisoformat(when) - timedelta(days=14))
        for q in self.rows(
            "SELECT * FROM packages WHERE status=? AND number IS NULL AND id!=? AND created>=? ORDER BY id", ORDERED, p["id"], since
        ):
            if merchant_key(q["merchant"]) != "amazon":
                continue
            orders = {r["order_id"] for r in self.rows("SELECT order_id FROM orders WHERE package_id=?", q["id"])}
            items = _items(q["title"])
            if (orders and orders <= set(f.orders)) or (items and items <= extra):
                self.merge(p["id"], q["id"])
                extra -= items
        # What is in the box, rather than what was in the order.
        if f.title:
            self.run("UPDATE packages SET title=? WHERE id=? AND renamed=0", f.title, p["id"])

    def _advance(self, pid: int, status: str, when: str) -> None:
        """Move status forward. Late or out-of-order news never moves it back."""
        with self.tx() as db:
            p = db.execute("SELECT status, updated FROM packages WHERE id=?", (pid,)).fetchone()
            newer = when >= p["updated"]
            if RANK[status] > RANK[p["status"]] or (newer and p["status"] != DELIVERED and status != ORDERED):
                db.execute("UPDATE packages SET status=? WHERE id=?", (status, pid))
                if status == DELIVERED:
                    db.execute("UPDATE packages SET delivered=coalesce(delivered,?) WHERE id=?", (when, pid))
            if newer:
                db.execute("UPDATE packages SET updated=? WHERE id=?", (when, pid))

    def add_event(self, pid, time, description, location="", lat=None, lon=None, country=None, source="17track") -> None:
        if lat is None and location:
            if spot := geo.locate(location, country):
                lat, lon = spot
        self.run(
            "INSERT OR IGNORE INTO events (package_id,time,description,location,lat,lon,source) VALUES (?,?,?,?,?,?,?)",
            pid, time, description[:500], location[:200], lat, lon, source,
        )  # fmt: skip

    def merge(self, keep: int, drop: int) -> None:
        """Fold one parcel into another, e.g. a USPS last-mile number into its YunExpress parcel."""
        if keep == drop:
            return
        with self.tx() as db:
            d = db.execute("SELECT * FROM packages WHERE id=?", (drop,)).fetchone()
            for table in ("orders", "events", "mails"):
                db.execute(f"UPDATE OR IGNORE {table} SET package_id=? WHERE package_id=?", (keep, drop))
            db.execute("UPDATE aliases SET package_id=? WHERE package_id=?", (keep, drop))
            db.execute("DELETE FROM packages WHERE id=?", (drop,))
            if d["number"]:
                db.execute("INSERT OR REPLACE INTO aliases VALUES (?,?)", (d["number"], keep))
            self._advance(keep, d["status"], d["updated"])

    # --- reading --------------------------------------------------------

    def summary(self) -> list[dict]:
        packages = self.rows("SELECT * FROM packages WHERE archived=0 ORDER BY updated DESC")
        points: dict[int, list] = {}
        for e in self.rows("SELECT package_id,time,location,lat,lon FROM events WHERE lat IS NOT NULL ORDER BY time, id"):
            route = points.setdefault(e["package_id"], [])
            if not route or (route[-1]["lat"], route[-1]["lon"]) != (e["lat"], e["lon"]):
                route.append({k: e[k] for k in ("time", "location", "lat", "lon")})
        last = {
            e["package_id"]: e
            for e in self.rows("SELECT package_id,time,description,location FROM events ORDER BY time, id")
        }
        for p in packages:
            p["route"] = points.get(p["id"], [])
            p["last_event"] = last.get(p["id"])
        return packages

    def detail(self, pid: int) -> dict | None:
        p = self.one("SELECT * FROM packages WHERE id=?", pid)
        if p:
            p["events"] = self.rows("SELECT * FROM events WHERE package_id=? ORDER BY time DESC, id DESC", pid)
            p["mails"] = self.rows("SELECT * FROM mails WHERE package_id=? ORDER BY date DESC", pid)
            p["orders"] = [o["order_id"] for o in self.rows("SELECT order_id FROM orders WHERE package_id=?", pid)]
            p["aliases"] = [a["number"] for a in self.rows("SELECT number FROM aliases WHERE package_id=?", pid)]
        return p
