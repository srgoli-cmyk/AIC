"""Email + password accounts: sign-up, sign-in, limits, and how they meet Google accounts."""

import dataclasses

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth, auth_db, db, passwords
from app.config import settings
from app.main import app

pytestmark = [pytest.mark.integration, pytest.mark.no_auth_override]

GOOD = "correct horse battery"  # noqa: S105


@pytest.fixture(autouse=True)
def _fresh_limits(monkeypatch):
    monkeypatch.setattr(auth, "_login_fails", {})
    monkeypatch.setattr(auth, "_signups", auth.deque())


def _client() -> TestClient:
    return TestClient(app)


def _signup(c, email="pat@example.com", password=GOOD, name="Pat"):
    return c.post(
        "/auth/password/signup", json={"email": email, "password": password, "name": name}
    )


def test_hash_round_trip_and_format():
    stored = passwords.hash_password(GOOD)
    assert stored.startswith("scrypt$")
    assert GOOD not in stored
    assert passwords.verify_password(GOOD, stored)
    assert not passwords.verify_password(GOOD + "x", stored)
    assert not passwords.verify_password(GOOD, "garbage")
    assert passwords.hash_password(GOOD) != stored  # salted


def test_signup_signs_in_and_me_works():
    c = _client()
    r = _signup(c, email="  Pat@Example.com ")
    assert r.status_code == 200
    assert r.json()["email"] == "pat@example.com"
    assert auth.SESSION_COOKIE_NAME in r.cookies
    me = c.get("/auth/me")
    assert me.status_code == 200
    assert me.json()["email"] == "pat@example.com"


def test_signup_stores_only_a_hash():
    _signup(_client())
    with Session(db.engine) as s:
        user = s.execute(
            select(auth_db.User).where(auth_db.User.email == "pat@example.com")
        ).scalar_one()
    assert user.google_sub is None
    assert user.password_hash and GOOD not in user.password_hash


@pytest.mark.parametrize(
    ("email", "password"),
    [("not-an-email", GOOD), ("a@b", GOOD), ("pat@example.com", "short")],
)
def test_signup_refuses_bad_input(email, password):
    assert _signup(_client(), email=email, password=password).status_code == 422


def test_signup_refuses_unknown_fields():
    r = _client().post(
        "/auth/password/signup",
        json={"email": "pat@example.com", "password": GOOD, "admin": True},
    )
    assert r.status_code == 422


def test_signup_refuses_an_email_that_has_an_account():
    _signup(_client())
    r = _signup(_client(), password="another long password")  # noqa: S106
    assert r.status_code == 409
    auth_db.upsert_user(google_sub="g-1", email="stu@ucsd.edu", name="Stu")
    assert _signup(_client(), email="stu@ucsd.edu").status_code == 409


def test_signup_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(auth, "settings", dataclasses.replace(settings, password_signup=False))
    assert _signup(_client()).status_code == 403


def test_login_with_the_right_password():
    _signup(_client())
    c = _client()
    r = c.post("/auth/password/login", json={"email": "PAT@example.com", "password": GOOD})
    assert r.status_code == 200
    assert c.get("/auth/me").json()["email"] == "pat@example.com"


@pytest.mark.parametrize(
    ("email", "password"),
    [("pat@example.com", "wrong password!!"), ("nobody@example.com", GOOD), ("bad", GOOD)],
)
def test_login_failures_look_the_same(email, password):
    _signup(_client())
    r = _client().post("/auth/password/login", json={"email": email, "password": password})
    assert r.status_code == 401
    assert r.json()["detail"] == "Wrong email or password."


def test_google_account_cannot_use_password_login():
    auth_db.upsert_user(google_sub="g-1", email="stu@ucsd.edu", name="Stu")
    r = _client().post("/auth/password/login", json={"email": "stu@ucsd.edu", "password": GOOD})
    assert r.status_code == 401


def test_login_is_limited_after_repeated_failures():
    _signup(_client())
    c = _client()
    for _ in range(auth.LOGIN_FAILS_ALLOWED):
        r = c.post(
            "/auth/password/login", json={"email": "pat@example.com", "password": "nope" * 3}
        )
        assert r.status_code == 401
    r = c.post("/auth/password/login", json={"email": "pat@example.com", "password": GOOD})
    assert r.status_code == 429


def test_signups_are_capped(monkeypatch):
    monkeypatch.setattr(auth, "SIGNUPS_ALLOWED", 2)
    assert _signup(_client(), email="a@example.com").status_code == 200
    assert _signup(_client(), email="b@example.com").status_code == 200
    assert _signup(_client(), email="c@example.com").status_code == 429


def test_foreign_origin_is_refused():
    r = _client().post(
        "/auth/password/signup",
        json={"email": "pat@example.com", "password": GOOD},
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403


def test_logout_ends_a_password_session():
    c = _client()
    _signup(c)
    assert c.post("/auth/logout").status_code == 204
    assert c.get("/auth/me").status_code == 401


def test_google_sign_in_replaces_an_unverified_password_account():
    """Someone signs up with a UCSD student's address. When the student signs in with Google, the
    password account (and its session) is gone and the student gets a fresh Google account."""
    squatter = _client()
    first = _signup(squatter, email="stu@ucsd.edu").json()
    google_user = auth_db.upsert_user(google_sub="g-1", email="stu@ucsd.edu", name="Stu")
    assert google_user.id != first["id"]
    assert auth_db.get_user(first["id"]) is None
    assert squatter.get("/auth/me").status_code == 401
    r = _client().post("/auth/password/login", json={"email": "stu@ucsd.edu", "password": GOOD})
    assert r.status_code == 401
