"""SQLite data layer.

Four tables:
  catalog        every item the business can sell, with price and reorder level
  ledger         an append-only record of capital, stock purchases and sales
  past_requests  earlier customer requests with a labelled mood
  past_quotes    the quotes sent for those requests

Stock and cash are never stored; they are computed from the ledger as of a
date, so any past state can be reconstructed. Money is stored in cents.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import date
from pathlib import Path
from typing import Iterable, Sequence

from .models import CatalogItem, FinancialSnapshot, LedgerEntry, PastQuote, PastRequest

SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog (
    item_name        TEXT PRIMARY KEY,
    category         TEXT NOT NULL,
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents > 0),
    stocked          INTEGER NOT NULL CHECK (stocked IN (0, 1)),
    min_stock_level  INTEGER NOT NULL DEFAULT 0 CHECK (min_stock_level >= 0)
);

CREATE TABLE IF NOT EXISTS ledger (
    entry_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_date   TEXT    NOT NULL,
    kind         TEXT    NOT NULL CHECK (kind IN ('capital', 'purchase', 'sale')),
    item_name    TEXT    REFERENCES catalog(item_name),
    quantity     INTEGER NOT NULL DEFAULT 0 CHECK (quantity >= 0),
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    request_id   TEXT,
    CHECK ((kind = 'capital') = (item_name IS NULL))
);
CREATE INDEX IF NOT EXISTS ledger_item_date ON ledger (item_name, entry_date);

CREATE TABLE IF NOT EXISTS past_requests (
    request_id   TEXT PRIMARY KEY,
    job          TEXT NOT NULL DEFAULT '',
    order_size   TEXT NOT NULL DEFAULT '',
    event        TEXT NOT NULL DEFAULT '',
    mood         TEXT NOT NULL DEFAULT '',
    request_text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS past_quotes (
    quote_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id  TEXT NOT NULL REFERENCES past_requests(request_id),
    total_cents INTEGER NOT NULL,
    quote_text  TEXT NOT NULL
);
"""

_STOCK_SUM = (
    "COALESCE(SUM(CASE kind WHEN 'purchase' THEN quantity "
    "WHEN 'sale' THEN -quantity ELSE 0 END), 0)"
)


class InsufficientStockError(RuntimeError):
    """Raised when a sale would take stock below zero."""


class UnknownItemError(KeyError):
    """Raised when a ledger write names an item that is not in the catalog."""


def _iso(day: date | str) -> str:
    return day.isoformat() if isinstance(day, date) else date.fromisoformat(day).isoformat()


class Database:
    """Thin wrapper around one SQLite connection.

    The connection is shared across threads (the orchestrator runs the quote
    and the sale in parallel), so every operation holds a lock.
    """

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.RLock()
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ setup
    def add_catalog_items(self, items: Iterable[CatalogItem]) -> None:
        rows = [(i.item_name, i.category, i.unit_price_cents, int(i.stocked), i.min_stock_level)
                for i in items]
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO catalog (item_name, category, unit_price_cents, stocked, min_stock_level) "
                "VALUES (?, ?, ?, ?, ?)", rows)

    def add_history(self, requests: Iterable[PastRequest],
                    quotes: Iterable[tuple[str, int, str]]) -> None:
        """Load past requests and their quotes: quotes are (request_id, total_cents, text)."""
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO past_requests (request_id, job, order_size, event, mood, request_text) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(r.request_id, r.job, r.order_size, r.event, r.mood, r.request_text) for r in requests])
            self._conn.executemany(
                "INSERT INTO past_quotes (request_id, total_cents, quote_text) VALUES (?, ?, ?)",
                list(quotes))

    def record_capital(self, amount_cents: int, entry_date: date | str) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO ledger (entry_date, kind, item_name, quantity, amount_cents) "
                "VALUES (?, 'capital', NULL, 0, ?)", (_iso(entry_date), int(amount_cents)))
            return int(cur.lastrowid)

    # ------------------------------------------------------------------ reads
    def catalog(self) -> list[CatalogItem]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM catalog ORDER BY rowid").fetchall()
        return [CatalogItem(item_name=r["item_name"], category=r["category"],
                            unit_price_cents=r["unit_price_cents"], stocked=bool(r["stocked"]),
                            min_stock_level=r["min_stock_level"]) for r in rows]

    def stock_level(self, item_name: str, as_of: date | str) -> int:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_STOCK_SUM} AS stock FROM ledger WHERE item_name = ? AND entry_date <= ?",
                (item_name, _iso(as_of))).fetchone()
        return int(row["stock"])

    def stock_levels(self, as_of: date | str) -> dict[str, int]:
        """Net units on hand per item (purchases minus sales) up to and including as_of."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT item_name, {_STOCK_SUM} AS stock FROM ledger "
                "WHERE item_name IS NOT NULL AND entry_date <= ? GROUP BY item_name",
                (_iso(as_of),)).fetchall()
        return {r["item_name"]: int(r["stock"]) for r in rows}

    def cash_balance_cents(self, as_of: date | str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(CASE kind WHEN 'purchase' THEN -amount_cents "
                "ELSE amount_cents END), 0) AS cash FROM ledger WHERE entry_date <= ?",
                (_iso(as_of),)).fetchone()
        return int(row["cash"])

    def inventory_value_cents(self, as_of: date | str) -> int:
        """Value of stocked items at unit cost. Items bought to order are not valued."""
        levels = self.stock_levels(as_of)
        return sum(levels.get(item.item_name, 0) * item.unit_price_cents
                   for item in self.catalog() if item.stocked)

    def snapshot(self, as_of: date | str) -> FinancialSnapshot:
        return FinancialSnapshot(as_of=_iso(as_of), cash_cents=self.cash_balance_cents(as_of),
                                 inventory_value_cents=self.inventory_value_cents(as_of))

    def ledger(self, request_id: str | None = None) -> list[LedgerEntry]:
        """Every ledger entry in order, or only those written for one request."""
        query, params = "SELECT * FROM ledger", ()
        if request_id is not None:
            query, params = query + " WHERE request_id = ?", (request_id,)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY entry_id", params).fetchall()
        return [LedgerEntry(**dict(r)) for r in rows]

    def past_requests(self) -> list[PastRequest]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM past_requests ORDER BY rowid").fetchall()
        return [PastRequest(**dict(r)) for r in rows]

    def search_quotes(self, terms: Sequence[str], limit: int = 5) -> list[PastQuote]:
        """Past quotes whose request or quote text contains every term (case-insensitive)."""
        clauses, params = [], []
        for term in terms:
            clauses.append("(LOWER(r.request_text) LIKE ? OR LOWER(q.quote_text) LIKE ?)")
            params += [f"%{term.lower()}%"] * 2
        where = " AND ".join(clauses) if clauses else "1 = 1"
        with self._lock:
            rows = self._conn.execute(
                "SELECT q.quote_id, q.request_id, q.total_cents, q.quote_text, r.request_text "
                "FROM past_quotes q JOIN past_requests r ON r.request_id = q.request_id "
                f"WHERE {where} ORDER BY q.quote_id LIMIT ?", (*params, int(limit))).fetchall()
        return [PastQuote(**dict(r)) for r in rows]

    # ----------------------------------------------------------------- writes
    def record_purchases(self, lines: Iterable[tuple[str, int, int]], entry_date: date | str,
                         request_id: str | None = None) -> list[int]:
        """Record stock purchases: lines are (item_name, quantity, unit_price_cents).

        Zero-quantity lines are skipped. All lines are written in one transaction.
        """
        day = _iso(entry_date)
        with self._lock, self._conn:
            ids = []
            for item_name, quantity, unit_price_cents in lines:
                if quantity <= 0:
                    continue
                self._require_item(item_name)
                cur = self._conn.execute(
                    "INSERT INTO ledger (entry_date, kind, item_name, quantity, amount_cents, request_id) "
                    "VALUES (?, 'purchase', ?, ?, ?, ?)",
                    (day, item_name, int(quantity), int(quantity) * int(unit_price_cents), request_id))
                ids.append(int(cur.lastrowid))
            return ids

    def record_sales(self, lines: Iterable[tuple[str, int, int]], entry_date: date | str,
                     request_id: str | None = None, *, allow_backorder: bool = False) -> list[int]:
        """Record sales: lines are (item_name, quantity, unit_price_cents).

        Unless allow_backorder is True, every line must be covered by stock on
        entry_date. If any line is short, nothing is written. allow_backorder
        exists only for legacy mode, which reproduces the original run.
        """
        day = _iso(entry_date)
        lines = list(lines)
        with self._lock, self._conn:
            demand: dict[str, int] = {}
            for item_name, quantity, _ in lines:
                self._require_item(item_name)
                demand[item_name] = demand.get(item_name, 0) + int(quantity)
            if not allow_backorder:
                on_hand = {name: self.stock_level(name, day) for name in demand}
                short = [f"{name}: need {qty}, have {on_hand[name]}"
                         for name, qty in demand.items() if on_hand[name] < qty]
                if short:
                    raise InsufficientStockError(f"sale refused, stock too low ({', '.join(short)})")
            ids = []
            for item_name, quantity, unit_price_cents in lines:
                cur = self._conn.execute(
                    "INSERT INTO ledger (entry_date, kind, item_name, quantity, amount_cents, request_id) "
                    "VALUES (?, 'sale', ?, ?, ?, ?)",
                    (day, item_name, int(quantity), int(quantity) * int(unit_price_cents), request_id))
                ids.append(int(cur.lastrowid))
            return ids

    def _require_item(self, item_name: str) -> None:
        row = self._conn.execute("SELECT 1 FROM catalog WHERE item_name = ?", (item_name,)).fetchone()
        if row is None:
            raise UnknownItemError(item_name)
