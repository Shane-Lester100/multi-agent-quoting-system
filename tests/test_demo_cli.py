"""The command-line demo, as a reader would run it."""
import csv
import json
import sys

import pytest

import run_demo
from helpers import DATA, REPLAY_FILE


def test_default_run_has_guards_on(capsys):
    assert run_demo.main([]) == 0
    out = capsys.readouterr().out
    assert "guards on" in out
    assert "Opening 2026-03-02: cash $9,037.50, inventory $962.50, total assets $10,000.00" in out
    assert "8 requests: 4 quoted and sold, 2 declined: not sold, 2 declined: delivery date" in out
    assert "Closing 2026-03-12: cash $9,315.50, inventory $684.50, total assets $10,000.00" in out
    assert "Quotes sent: $371.70 after discounts. Sales booked: $382.50 at list price" in out
    assert "! declined" not in out


def test_every_check_that_fires_is_printed(capsys):
    run_demo.main([])
    out = capsys.readouterr().out
    for expected in ['"Folders" (for "presentation folders") is not in the catalog',
                     "Invalid JSON",
                     "label 'anxious' is not in the list",
                     "'record_sale' does not carry out this step (expected purchase_stock)",
                     "the quote must state the total of $43.20",
                     "the quote uses markdown"]:
        assert expected in out


def test_legacy_run_shows_the_phantom_sale(capsys):
    assert run_demo.main(["--legacy"]) == 0
    out = capsys.readouterr().out
    assert "guards off (legacy)" in out
    assert "! declined, yet 2 sale rows worth $57.00 were booked" in out
    assert "8 requests: 3 quoted and sold, 2 declined: not sold, 3 declined: delivery date" in out
    assert "Closing 2026-03-12: cash $9,337.50, inventory $684.50, total assets $10,022.00" in out
    assert "5 recorded answers went unused" in out


def test_out_writes_one_row_per_request(tmp_path, capsys):
    path = tmp_path / "results.csv"
    assert run_demo.main(["--out", str(path)]) == 0
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    assert [r["request_id"] for r in rows] == [f"REQ-00{i}" for i in range(1, 9)]
    assert rows[0]["status"] == "quoted" and rows[0]["cash"] == "9085.50"
    assert rows[2]["reason"] == "not_sold" and rows[2]["message"].startswith("Order can not be fulfilled")


def test_live_mode_without_a_key_stops_before_any_call(monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert run_demo.main(["--live"]) == 2
    assert "OPENAI_API_KEY" in capsys.readouterr().err


def test_live_mode_without_smolagents_explains_the_install(monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-never-sent")
    monkeypatch.setitem(sys.modules, "smolagents", None)  # makes the import fail
    assert run_demo.main(["--live"]) == 2
    assert "pip install -r requirements-live.txt" in capsys.readouterr().err


def test_drift_from_the_recording_is_an_error(tmp_path, capsys):
    raw = json.loads(REPLAY_FILE.read_text(encoding="utf-8"))
    raw["responses"]["REQ-003"]["classify_mood"] = ["happy"]  # REQ-003 is declined before the mood step
    replay = tmp_path / "replay.json"
    replay.write_text(json.dumps(raw), encoding="utf-8")
    assert run_demo.main(["--replay", str(replay)]) == 1
    assert "not used" in capsys.readouterr().err


def test_existing_database_file_is_never_reused(tmp_path):
    existing = tmp_path / "ledger.db"
    existing.write_text("")
    with pytest.raises(SystemExit):
        run_demo.main(["--db", str(existing)])


def test_database_file_option_writes_the_ledger(tmp_path, capsys):
    path = tmp_path / "ledger.db"
    assert run_demo.main(["--db", str(path), "--data", str(DATA)]) == 0
    from quoting import Database
    db = Database(path)
    assert db.cash_balance_cents("2026-03-12") == 931_550
    db.close()
