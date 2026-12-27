import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main as proxy_main  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "proxy-test-token")
    monkeypatch.setattr(proxy_main, "DEFAULT_FHIR_URL", "http://hapi-fhir:8080/fhir")
    return TestClient(proxy_main.app)


def test_health_is_public(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "healthy"


def test_fhir_endpoints_require_bearer_token(client):
    resp = client.get("/fhir/Patient")
    assert resp.status_code == 401


@pytest.mark.parametrize(
    "bad_url,expected_status",
    [
        ("http://169.254.169.254/latest/meta-data", 403),
        ("http://postgres:5432", 403),
        ("http://hapi-fhir.evil.com:8080/fhir", 403),
        ("file:///etc/passwd", 400),
        ("ftp://hapi-fhir:8080/fhir", 400),
        ("http://user:pass@hapi-fhir:8080/fhir", 400),
    ],
)
def test_ssrf_fhir_url_blocked(client, bad_url, expected_status):
    resp = client.get(
        "/fhir/Patient",
        params={"fhir_url": bad_url},
        headers={"Authorization": "Bearer proxy-test-token"},
    )
    assert resp.status_code == expected_status


def test_patient_id_path_traversal_rejected(client):
    resp = client.get(
        "/fhir/Patient/foo..bar",
        headers={"Authorization": "Bearer proxy-test-token"},
    )
    assert resp.status_code == 400


def test_allowed_fhir_url_passes_validation(monkeypatch):
    monkeypatch.setattr(proxy_main, "DEFAULT_FHIR_URL", "http://hapi-fhir:8080/fhir")
    monkeypatch.setenv("ALLOWED_FHIR_URLS", "https://r4.smarthealthit.org")
    assert proxy_main.resolve_target_url(None) == "http://hapi-fhir:8080/fhir"
    assert proxy_main.resolve_target_url("http://hapi-fhir:8080/fhir/") == "http://hapi-fhir:8080/fhir"
    assert proxy_main.resolve_target_url("https://r4.smarthealthit.org") == "https://r4.smarthealthit.org"
