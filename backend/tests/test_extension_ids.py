"""EXTENSION_ID as a comma-separated list: parsing, CORS, the exchange Origin rule, and
GET /auth/extension/ids."""

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app

A = "a" * 32
B = "b" * 32
C = "c" * 32
BACKEND = Path(__file__).resolve().parents[1]
EXCHANGE = "/auth/extension/exchange"
BODY = {"code": "x" * 43, "nonce": "y" * 43}


# --- parsing ---


def test_one_id():
    assert config.extension_ids(A) == [A]
    assert config.extension_origins(A) == [f"chrome-extension://{A}"]


def test_two_ids_spaces_and_empty_parts():
    assert config.extension_ids(f"{A},{B}") == [A, B]
    assert config.extension_ids(f"  {A} ,, {B} ,") == [A, B]
    assert config.extension_origins(f"{A},{B}") == [
        f"chrome-extension://{A}",
        f"chrome-extension://{B}",
    ]


def test_duplicates_removed_keeping_order():
    assert config.extension_ids(f"{B},{A},{B}") == [B, A]


def test_one_invalid_entry_is_warned_without_the_value_and_the_rest_kept(caplog):
    with caplog.at_level(logging.WARNING, logger="aic"):
        assert config.extension_ids(f"{A},{'q' * 32},{B}") == [A, B]
    assert caplog.text.count("EXTENSION_ID") == 1
    assert "q" * 32 not in caplog.text


def test_all_invalid_gives_nothing(caplog):
    with caplog.at_level(logging.WARNING, logger="aic"):
        assert config.extension_ids("short, " + "A" * 32) == []
        assert config.extension_ids("") == []
        assert config.extension_origins("nope") == []
    assert "short" not in caplog.text


def test_no_warning_for_a_clean_value(caplog):
    with caplog.at_level(logging.WARNING, logger="aic"):
        config.extension_ids(f"{A}, {B}")
    assert caplog.text == ""


# --- CORS: main.py reads the setting at import, so check in a fresh process ---

_CORS_SCRIPT = """
from fastapi.testclient import TestClient
from app.main import app
c = TestClient(app)
ask = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization"}
for ident in ("a" * 32, "b" * 32, "c" * 32):
    r = c.options("/sync", headers={"Origin": "chrome-extension://" + ident, **ask})
    print(ident[0], r.status_code, r.headers.get("access-control-allow-origin"))
"""


def test_cors_preflight_for_each_configured_id_and_not_an_unlisted_one():
    env = {**os.environ, "EXTENSION_ID": f"{A}, {B}"}
    out = subprocess.run(  # noqa: S603 (our own interpreter and script)
        [sys.executable, "-c", _CORS_SCRIPT],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")
    assert out[0] == f"a 200 chrome-extension://{A}"
    assert out[1] == f"b 200 chrome-extension://{B}"
    assert out[2] == "c 400 None"


# --- the exchange Origin rule ---


@pytest.fixture
def two_ids(monkeypatch):
    monkeypatch.setattr(config, "EXTENSION_IDS", [A, B])
    origins = [f"chrome-extension://{A}", f"chrome-extension://{B}"]
    monkeypatch.setattr(config, "EXTENSION_ORIGINS", origins)


@pytest.mark.integration
@pytest.mark.no_auth_override
@pytest.mark.parametrize(
    "origin", [None, f"chrome-extension://{A}", f"chrome-extension://{B}", "http://testserver"]
)
def test_exchange_allows_no_origin_listed_extensions_and_same_origin(two_ids, origin):
    headers = {"Origin": origin} if origin else {}
    r = TestClient(app).post(EXCHANGE, json=BODY, headers=headers)
    assert r.status_code == 401
    assert r.json() == {"detail": "invalid or expired code"}


@pytest.mark.no_auth_override
@pytest.mark.parametrize("origin", [f"chrome-extension://{C}", "https://evil.example"])
def test_exchange_refuses_other_origins(two_ids, origin):
    r = TestClient(app).post(EXCHANGE, json=BODY, headers={"Origin": origin})
    assert r.status_code == 403
    assert r.json() == {"detail": "origin not allowed"}


# --- GET /auth/extension/ids ---


@pytest.mark.no_auth_override
def test_ids_endpoint_is_public_and_lists_ids_in_order(two_ids):
    r = TestClient(app).get("/auth/extension/ids")
    assert r.status_code == 200
    assert r.json() == {"ids": [A, B]}


@pytest.mark.no_auth_override
def test_ids_endpoint_empty_when_none_valid(monkeypatch):
    monkeypatch.setattr(config, "EXTENSION_IDS", [])
    assert TestClient(app).get("/auth/extension/ids").json() == {"ids": []}
