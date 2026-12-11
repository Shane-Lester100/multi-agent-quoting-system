#!/usr/bin/env python3
"""Run the quoting system end to end on the synthetic data in data/.

Replay mode (the default) is offline: model answers are read from
data/replay/demo_responses.json, so no API key is needed.

  python run_demo.py                 # guards on (default)
  python run_demo.py --legacy        # guards off, as in the original course run
  python run_demo.py --verbose       # also print each customer message
  python run_demo.py --out out.csv   # save one row per request
  python run_demo.py --live          # call a real model; needs OPENAI_API_KEY
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from quoting import (Database, MissingAPIKeyError, Orchestrator, Outcome, ReplayLLM,  # noqa: E402
                     SmolagentsLLM, Status, format_money, load_requests, seed_database)

DEFAULT_DATA = ROOT / "data"
CSV_FIELDS = ["request_id", "request_date", "status", "reason", "cash", "inventory_value", "message"]


def describe(outcome: Outcome) -> str:
    if outcome.status is Status.QUOTED:
        q = outcome.quote
        text = f"quoted {format_money(q.final_total_cents)}"
        if q.final_total_cents != q.base_total_cents:
            text += f" (list {format_money(q.base_total_cents)}, {q.discount_style.value.replace('_', ' ')})"
        return text
    return f"declined: {outcome.reason.value.replace('_', ' ')}"


def dollars(cents: int) -> str:
    """Exact decimal dollars for the CSV, e.g. 908550 -> "9085.50"."""
    whole, rest = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}{whole}.{rest:02d}"


def write_csv(outcomes: list[Outcome], path: Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for o in outcomes:
            writer.writerow({"request_id": o.request_id, "request_date": o.request_date.isoformat(),
                             "status": o.status.value, "reason": o.reason.value if o.reason else "",
                             "cash": dollars(o.cash_cents),
                             "inventory_value": dollars(o.inventory_value_cents),
                             "message": o.message})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--legacy", action="store_true",
                        help="turn off the tool-choice and stock guards, as in the original run")
    parser.add_argument("--live", action="store_true", help="use a live model (needs OPENAI_API_KEY)")
    parser.add_argument("--data", default=str(DEFAULT_DATA), help="data folder (default: data/)")
    parser.add_argument("--replay", help="model answers to replay (default: <data>/replay/demo_responses.json)")
    parser.add_argument("--db", default=":memory:", help="SQLite file to write (default: in memory)")
    parser.add_argument("--out", help="write one CSV row per request to this file")
    parser.add_argument("--verbose", action="store_true", help="print each customer message")
    args = parser.parse_args(argv)

    if args.db != ":memory:" and Path(args.db).exists():
        parser.error(f"{args.db} already exists; choose a new file so the run starts from a clean ledger")
    db = Database(args.db)
    try:
        return run(args, db)
    finally:
        db.close()


def run(args: argparse.Namespace, db: Database) -> int:
    data = Path(args.data)
    business = seed_database(db, data)
    requests = load_requests(data / "requests.csv")

    if args.live:
        try:
            llm = SmolagentsLLM.from_env()
        except (MissingAPIKeyError, ImportError) as exc:
            print(exc, file=sys.stderr)
            return 2
        mode = f"live model {llm.model_id}"
    else:
        replay_file = Path(args.replay) if args.replay else data / "replay" / "demo_responses.json"
        llm = ReplayLLM.from_file(replay_file)
        mode = f"replay: model answers from {replay_file.name}, no API calls"
    guards = not args.legacy

    opening = db.snapshot(business.opening_date)
    print(f"{business.name} | {mode} | guards {'on' if guards else 'off (legacy)'}")
    print(f"Opening {business.opening_date}: cash {format_money(opening.cash_cents)}, "
          f"inventory {format_money(opening.inventory_value_cents)}, "
          f"total assets {format_money(opening.total_assets_cents)}\n")

    outcomes = Orchestrator(db, llm, business.supplier, guards=guards).run(requests)
    width = max(len(describe(o)) for o in outcomes)
    for o in outcomes:
        print(f"{o.request_id}  {o.request_date}  {describe(o):<{width}}  "
              f"cash {format_money(o.cash_cents):>11}  inventory {format_money(o.inventory_value_cents):>9}")
        for event in o.state.events:
            print(f"    - {event}")
        sales = [e for e in db.ledger(o.request_id) if e.kind == "sale"]
        if o.status is Status.DECLINED and sales:
            print(f"    ! declined, yet {len(sales)} sale rows worth "
                  f"{format_money(sum(e.amount_cents for e in sales))} were booked "
                  "(the phantom sale the guards prevent)")
        if args.verbose:
            print(f"    message: {o.message}")

    counts: dict[str, int] = {}
    for o in outcomes:
        key = "quoted and sold" if o.status is Status.QUOTED else describe(o)
        counts[key] = counts.get(key, 0) + 1
    last = max(o.request_date for o in outcomes)
    final = db.snapshot(last)
    print(f"\n{len(outcomes)} requests: " + ", ".join(f"{n} {k}" for k, n in counts.items()))
    print(f"Closing {last}: cash {format_money(final.cash_cents)}, "
          f"inventory {format_money(final.inventory_value_cents)}, "
          f"total assets {format_money(final.total_assets_cents)}")
    quoted = [o for o in outcomes if o.status is Status.QUOTED]
    booked = sum(e.amount_cents for e in db.ledger() if e.kind == "sale")
    if quoted:
        print(f"Quotes sent: {format_money(sum(o.quote.final_total_cents for o in quoted))} after discounts. "
              f"Sales booked: {format_money(booked)} at list price, which is also unit cost.")

    if args.out:
        write_csv(outcomes, Path(args.out))
        print(f"Wrote {args.out}")
    if isinstance(llm, ReplayLLM):
        unused = sum(len(items) for items in llm.unused().values())
        if unused and guards:
            print(f"warning: {unused} recorded answer{'s' if unused != 1 else ''} not used; "
                  "the run drifted from the recording", file=sys.stderr)
            return 1
        if unused:
            print(f"Note: {unused} recorded answer{'s' if unused != 1 else ''} went unused. With the "
                  "guards off there are no retries, and a declined request skips its quote step.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
