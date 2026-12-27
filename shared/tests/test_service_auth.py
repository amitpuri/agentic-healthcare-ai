import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from service_auth import DEFAULT_CORS_ORIGINS, get_cors_origins, token_is_valid  # noqa: E402


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "s3cret-token")
    return "s3cret-token"


def test_valid_bearer_accepted(token):
    assert token_is_valid(f"Bearer {token}")
    assert token_is_valid(f"bearer {token}")


@pytest.mark.parametrize("header", [None, "", "Bearer", "Bearer wrong", "Basic s3cret-token", "s3cret-token"])
def test_everything_else_rejected(token, header):
    assert not token_is_valid(header)


def test_fails_closed_when_token_unconfigured(monkeypatch):
    monkeypatch.delenv("INTERNAL_SERVICE_TOKEN", raising=False)
    assert not token_is_valid("Bearer anything")
    assert not token_is_valid("Bearer ")


def test_cors_origins_never_returns_wildcard(monkeypatch):
    monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
    assert get_cors_origins() == DEFAULT_CORS_ORIGINS

    monkeypatch.setenv("ALLOWED_ORIGINS", "*, https://app.example.com")
    assert get_cors_origins() == ["https://app.example.com"]

    monkeypatch.setenv("ALLOWED_ORIGINS", "*")
    assert get_cors_origins() == DEFAULT_CORS_ORIGINS
