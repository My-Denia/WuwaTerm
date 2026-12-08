from __future__ import annotations

import hashlib
import hmac

import pytest

from wuwaterm.logging_utils import (
    REDACTION_SECRET_ENV,
    redact_id,
    safe_error_type,
    safe_text_len,
)


@pytest.fixture(autouse=True)
def clear_redaction_secret_env(monkeypatch):
    monkeypatch.delenv(REDACTION_SECRET_ENV, raising=False)
    yield


def test_redact_id_preserves_legacy_hash_without_secret():
    expected = hashlib.sha256(b"123456").hexdigest()[:8]

    assert redact_id(123456) == f"id:{expected}"


def test_redact_id_uses_env_hmac_secret(monkeypatch):
    monkeypatch.setenv(REDACTION_SECRET_ENV, "env-secret")
    expected = hmac.new(b"env-secret", b"123456", hashlib.sha256).hexdigest()[:8]

    redacted = redact_id(123456)

    assert redacted == f"id:{expected}"
    assert "123456" not in redacted
    assert "env-secret" not in redacted


def test_redact_id_changes_with_different_secrets(monkeypatch):
    monkeypatch.setenv(REDACTION_SECRET_ENV, "first-secret")
    first = redact_id(123456)
    monkeypatch.setenv(REDACTION_SECRET_ENV, "second-secret")

    assert redact_id(123456) != first


def test_safe_logging_helpers_handle_none_and_omit_exception_message():
    assert safe_text_len(None) == 0
    assert safe_text_len("hello") == 5
    assert safe_error_type(None) == "NoneType"
    error_type = safe_error_type(ValueError("sensitive payload"))
    assert error_type == "ValueError"
    assert "sensitive payload" not in error_type
