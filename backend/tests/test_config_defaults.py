"""Default model settings. Each test loads a private copy of app/config.py (so the shared
`settings` is untouched) with .env loading turned off and the environment set by the test."""

import importlib.util
from pathlib import Path

import dotenv
import pytest

from app import config

CONFIG_PATH = Path(config.__file__)


def _fresh_settings(monkeypatch, **env):
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)  # ignore the real .env
    for name in ("OPENROUTER_MODEL", "OPENROUTER_REASONING", "ALLOWED_HOSTS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("config_under_test", CONFIG_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_answer_model_defaults_to_haiku_with_reasoning_off(monkeypatch):
    module = _fresh_settings(monkeypatch)
    assert module.settings.openrouter_model == "anthropic/claude-haiku-5.5"
    assert module.settings.openrouter_reasoning == "off"
    assert module.reasoning_payload(module.settings.openrouter_reasoning, "X") == {"enabled": False}


def test_explicitly_empty_reasoning_means_no_reasoning_key(monkeypatch):
    module = _fresh_settings(monkeypatch, OPENROUTER_REASONING="")
    assert module.settings.openrouter_reasoning == ""
    assert module.reasoning_payload(module.settings.openrouter_reasoning, "X") is None


def test_allowed_hosts_default_is_strict_loopback_only(monkeypatch):
    module = _fresh_settings(monkeypatch)
    assert module.settings.allowed_hosts == "localhost,127.0.0.1"
    assert module.allowed_host_list(module.settings.allowed_hosts) == ["localhost", "127.0.0.1"]


OCR_VARS = (
    "OPENROUTER_OCR_MODEL",
    "OPENROUTER_OCR_FALLBACK_MODEL",
    "OPENROUTER_OCR_REASONING",
    "OCR_ENABLED",
    "OCR_DPI",
    "OCR_PAGES_PER_COURSE_DAY",
    "OCR_PAGES_PER_STUDENT_DAY",
)


def _ocr_settings(monkeypatch, **env):
    for name in OCR_VARS:
        monkeypatch.delenv(name, raising=False)
    return _fresh_settings(monkeypatch, **env).settings


def test_ocr_defaults(monkeypatch):
    s = _ocr_settings(monkeypatch)
    assert s.openrouter_ocr_model == "google/gemini-3.5-flash-lite"
    assert s.openrouter_ocr_fallback_model == "google/gemini-3.5-flash"
    assert s.openrouter_ocr_reasoning == "minimal"
    assert config.reasoning_payload(s.openrouter_ocr_reasoning, "X") == {"effort": "minimal"}
    assert s.ocr_enabled is True and s.ocr_dpi == 150
    assert (s.ocr_pages_per_course_day, s.ocr_pages_per_student_day) == (100, 300)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("Yes", True),
        ("false", False),
        ("False", False),
        ("0", False),
        ("NO", False),
        (" no ", False),
    ],
)
def test_ocr_enabled_accepts_the_usual_spellings(monkeypatch, value, expected):
    assert _ocr_settings(monkeypatch, OCR_ENABLED=value).ocr_enabled is expected


def test_a_bad_ocr_enabled_is_true_and_warns_with_the_name_only(monkeypatch, caplog):
    with caplog.at_level("WARNING", logger="aic"):
        assert _ocr_settings(monkeypatch, OCR_ENABLED="maybe-later").ocr_enabled is True
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "OCR_ENABLED" in text and "maybe-later" not in text


@pytest.mark.parametrize(
    ("value", "expected"), [("10", 72), ("72", 72), ("200", 200), ("900", 300)]
)
def test_ocr_dpi_is_clamped(monkeypatch, value, expected):
    assert _ocr_settings(monkeypatch, OCR_DPI=value).ocr_dpi == expected


def test_a_bad_dpi_or_budget_uses_the_default(monkeypatch):
    s = _ocr_settings(monkeypatch, OCR_DPI="high", OCR_PAGES_PER_COURSE_DAY="many")
    assert s.ocr_dpi == 150 and s.ocr_pages_per_course_day == 100


def test_ocr_budgets_are_not_negative_and_zero_is_allowed(monkeypatch):
    s = _ocr_settings(monkeypatch, OCR_PAGES_PER_COURSE_DAY="0", OCR_PAGES_PER_STUDENT_DAY="-5")
    assert (s.ocr_pages_per_course_day, s.ocr_pages_per_student_day) == (0, 0)


def test_an_empty_ocr_fallback_model_stays_empty(monkeypatch):
    assert (
        _ocr_settings(monkeypatch, OPENROUTER_OCR_FALLBACK_MODEL="").openrouter_ocr_fallback_model
        == ""
    )


@pytest.mark.parametrize("value", ["high", "low"])
def test_set_reasoning_and_model_win_over_the_defaults(monkeypatch, value):
    module = _fresh_settings(
        monkeypatch, OPENROUTER_REASONING=value, OPENROUTER_MODEL="some/other-model"
    )
    assert module.settings.openrouter_reasoning == value
    assert module.settings.openrouter_model == "some/other-model"
