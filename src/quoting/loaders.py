"""Load the CSV/JSON files in data/ and seed a Database from them."""
from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path

from pydantic import BaseModel

from .db import Database
from .inventory import SupplierTerms
from .models import CatalogItem, CustomerRequest, PastRequest
from .pricing import to_cents


class BusinessConfig(BaseModel):
    name: str
    opening_date: date
    opening_capital_cents: int  # cash before the opening stock is bought
    lead_time_tiers: list[tuple[int, int]]
    max_lead_time_days: int

    @property
    def supplier(self) -> SupplierTerms:
        return SupplierTerms(tuple(tuple(t) for t in self.lead_time_tiers), self.max_lead_time_days)


def _rows(path: Path) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def load_business(path: Path) -> BusinessConfig:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return BusinessConfig(
        name=raw["name"],
        opening_date=raw["opening_date"],
        opening_capital_cents=to_cents(raw["opening_capital"]),
        lead_time_tiers=[(t["max_units"], t["days"]) for t in raw["supplier_lead_times"]["tiers"]],
        max_lead_time_days=raw["supplier_lead_times"]["days_above_last_tier"],
    )


def load_catalog(path: Path) -> list[tuple[CatalogItem, int]]:
    """Catalog rows paired with their opening stock."""
    out = []
    for row in _rows(path):
        stocked = row["stocked"].strip().lower() in {"yes", "true", "1"}
        item = CatalogItem(item_name=row["item_name"].strip(), category=row["category"].strip(),
                           unit_price_cents=to_cents(row["unit_price"]), stocked=stocked,
                           min_stock_level=int(row["min_stock_level"] or 0))
        opening = int(row["opening_stock"] or 0)
        if opening and not stocked:
            raise ValueError(f"{item.item_name}: only stocked items can have opening stock")
        out.append((item, opening))
    return out


def load_history(path: Path) -> tuple[list[PastRequest], list[tuple[str, int, str]]]:
    requests, quotes = [], []
    for row in _rows(path):
        requests.append(PastRequest(request_id=row["request_id"], job=row["job"],
                                    order_size=row["order_size"], event=row["event"],
                                    mood=row["mood"], request_text=row["request_text"]))
        quotes.append((row["request_id"], to_cents(row["quote_total"]), row["quote_text"]))
    return requests, quotes


def load_requests(path: Path) -> list[CustomerRequest]:
    return [CustomerRequest(request_id=row["request_id"], request_date=row["request_date"],
                            job=row["job"], order_size=row["order_size"], event=row["event"],
                            text=row["request_text"]) for row in _rows(path)]


def seed_database(db: Database, data_dir: Path) -> BusinessConfig:
    """Create the catalog, opening capital, opening stock and quote history.

    The opening stock is bought out of the opening capital at catalog price,
    so opening cash plus inventory value equals the capital.
    """
    data_dir = Path(data_dir)
    business = load_business(data_dir / "business.json")
    catalog = load_catalog(data_dir / "catalog.csv")
    db.add_catalog_items(item for item, _ in catalog)
    db.record_capital(business.opening_capital_cents, business.opening_date)
    db.record_purchases(((item.item_name, opening, item.unit_price_cents)
                         for item, opening in catalog if opening), business.opening_date,
                        request_id="opening-stock")
    db.add_history(*load_history(data_dir / "quote_history.csv"))
    return business
