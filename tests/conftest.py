"""Shared fixtures. Every test runs offline: a connection to anything other
than localhost fails the test."""
from __future__ import annotations

import json
import socket

import pytest

from helpers import DATA, REPLAY_FILE
from quoting import Database, seed_database

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def check(sock, address):
        host = address[0] if isinstance(address, tuple) else address
        if sock.family in (socket.AF_INET, socket.AF_INET6) and host not in LOOPBACK:
            raise RuntimeError(f"network access attempted during tests: {address!r}")

    def connect(sock, address):
        check(sock, address)
        return real_connect(sock, address)

    def connect_ex(sock, address):
        check(sock, address)
        return real_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


@pytest.fixture
def demo():
    """A database seeded from data/, plus the business settings."""
    db = Database()
    business = seed_database(db, DATA)
    yield db, business
    db.close()


@pytest.fixture
def demo_responses() -> dict:
    return json.loads(REPLAY_FILE.read_text(encoding="utf-8"))["responses"]
