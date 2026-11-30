"""OPENROUTER_BASE_URL: where the API key is sent. Only https, or http to localhost / 127.0.0.1."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_config_defaults import _fresh_settings

from app import answer, config, coursesite

DEFAULT = "https://openrouter.ai/api/v1"
BACKEND = Path(config.__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, DEFAULT),
        ("", DEFAULT),
        ("   ", DEFAULT),
        ("https://openrouter.ai/api/v1", DEFAULT),
        ("https://openrouter.ai/api/v1/", DEFAULT),  # trailing slash dropped
        ("https://proxy.example.com/v1", "https://proxy.example.com/v1"),
        ("http://localhost:9000/v1", "http://localhost:9000/v1"),
        ("http://127.0.0.1:9000", "http://127.0.0.1:9000"),
        (" http://127.0.0.1:9000/v1/ ", "http://127.0.0.1:9000/v1"),
    ],
)
def test_accepted_values(value, expected):
    assert config.parse_openrouter_base_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "http://openrouter.ai/api/v1",  # plain http to a remote host
        "http://example.com",
        "http://localhost.evil.test/v1",  # looks like localhost, is not
        "http://localhost@evil.test/v1",  # the real host is evil.test
        "http://user:pw@127.0.0.1:9000",  # credentials in a URL
        "http://192.168.1.5:9000",
        "http://[::1]:9000",  # not on the list
        "ftp://localhost/v1",
        "file:///etc/passwd",
        "openrouter.ai/api/v1",  # no scheme
        "https://",  # no host
        "https://openrouter.ai/api/v1?x=1",
        "https://openrouter.ai/api/v1#frag",
        "http://localhost:notaport/v1",
    ],
)
def test_unsafe_or_malformed_values_are_ignored_with_a_warning_that_names_the_setting(
    value, caplog
):
    with caplog.at_level("WARNING", logger="aic"):
        assert config.parse_openrouter_base_url(value) == DEFAULT
    assert "OPENROUTER_BASE_URL has an unusable value" in caplog.text
    assert value not in caplog.text  # the value is never logged


def test_the_setting_reads_the_environment(monkeypatch):
    module = _fresh_settings(monkeypatch, OPENROUTER_BASE_URL="http://127.0.0.1:8765/v1")
    assert module.settings.openrouter_base_url == "http://127.0.0.1:8765/v1"


def test_a_bad_environment_value_falls_back_to_the_default(monkeypatch):
    module = _fresh_settings(monkeypatch, OPENROUTER_BASE_URL="http://evil.example/v1")
    assert module.settings.openrouter_base_url == DEFAULT


def test_chat_urls_default_to_openrouter():
    assert answer.OPENROUTER_URL == DEFAULT + "/chat/completions"
    assert coursesite.OPENROUTER_URL == DEFAULT + "/chat/completions"


def test_chat_urls_follow_the_setting():
    """Checked in a fresh interpreter: the URL is built once, at import."""
    code = (
        "import app.answer as a, app.coursesite as c; "
        "print(a.OPENROUTER_URL); print(c.OPENROUTER_URL)"
    )
    env = {**os.environ, "OPENROUTER_BASE_URL": "http://127.0.0.1:8765/v1"}
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.split() == ["http://127.0.0.1:8765/v1/chat/completions"] * 2


def test_embedding_defaults():
    s = config.settings
    assert s.embedding_model == "openai/text-embedding-3-small"
    assert s.embedding_dim == config.SCHEMA_EMBEDDING_DIM == 1536
    assert s.embedding_price_per_mtok == 0.02
