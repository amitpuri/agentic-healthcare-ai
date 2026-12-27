import asyncio
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fhir_client import FHIRClient, FHIRConfig  # noqa: E402
from fhir_tools import FHIRToolsForAgents, PatientAssessmentReport  # noqa: E402
from healthcare_models import PatientDemographics, QualityMeasure, VitalSigns  # noqa: E402


def test_fhir_client_preserves_base_path_without_trailing_slash():
    config = FHIRConfig(base_url="http://hapi-fhir:8080/fhir", client_id="test")
    client = FHIRClient(config)
    client.authenticator.access_token = "tok"
    client.authenticator.token_expires_at = datetime.now() + timedelta(minutes=10)

    captured_urls = []

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"resourceType": "Patient", "id": "123"}

    class FakeAsyncClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, method, url, **kwargs):
            captured_urls.append(url)
            return FakeResponse()

    with patch("fhir_client.httpx.AsyncClient", return_value=FakeAsyncClient()):
        data = asyncio.run(client._make_request("GET", "Patient/123"))

    assert data["id"] == "123"
    assert captured_urls == ["http://hapi-fhir:8080/fhir/Patient/123"]


def test_fhir_client_does_not_retry_404():
    config = FHIRConfig(base_url="http://hapi-fhir:8080/fhir", client_id="test", max_retries=3)
    client = FHIRClient(config)
    client.authenticator.access_token = "tok"
    client.authenticator.token_expires_at = datetime.now() + timedelta(minutes=10)

    attempts = 0
    req = httpx.Request("GET", "http://hapi-fhir:8080/fhir/Patient/missing")
    resp = httpx.Response(404, request=req)

    class FakeAsyncClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, method, url, **kwargs):
            nonlocal attempts
            attempts += 1
            raise httpx.HTTPStatusError("Not Found", request=req, response=resp)

    with patch("fhir_client.httpx.AsyncClient", return_value=FakeAsyncClient()):
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(client._make_request("GET", "Patient/missing"))

    assert attempts == 1


def test_pdf_report_escapes_xml_and_prevents_path_traversal(tmp_path):
    generator = PatientAssessmentReport(output_dir=str(tmp_path))
    patient_data = {
        "patient": {
            "id": "p-1",
            "name": [{"given": ["Alice <Test>"], "family": "O'Reilly & Co"}],
            "birthDate": "1980-01-01",
            "gender": "female",
        },
        "conditions": {
            "entry": [
                {"resource": {"code": {"coding": [{"display": "Hypertension"}]}, "clinicalStatus": {"coding": [{"code": "active"}]}}}
            ]
        },
        "medications": {
            "entry": [
                {"resource": {"medicationCodeableConcept": {"coding": [{"display": "Lisinopril"}]}, "status": "active", "dosageInstruction": [{"text": "10 mg daily"}]}}
            ]
        },
        "vital_signs": {
            "entry": [
                {"resource": {"code": {"coding": [{"display": "Heart Rate"}]}, "valueQuantity": {"value": 72, "unit": "bpm"}, "effectiveDateTime": "2026-01-01T10:00:00Z"}}
            ]
        },
    }
    assessment_data = {
        "risk_scores": {"cardiac_risk": {"risk_level": "moderate", "score": "3 < 5"}},
        "recommendations": ["Follow up if BP > 140/90 & check K+"],
        "care_plan": {"goals": ["BP < 130/80"], "interventions": ["Diet & exercise"], "monitoring": ["Weekly BP"]},
    }

    out = asyncio.run(
        generator.generate_comprehensive_assessment(
            patient_data, assessment_data, output_filename="../../escape_attempt.pdf"
        )
    )
    out_path = Path(out)
    assert out_path.parent.resolve() == tmp_path.resolve()
    assert out_path.name == "escape_attempt.pdf"
    assert out_path.exists()
    assert out_path.stat().st_size > 0


def test_fhir_tools_generate_pdf_uses_structured_fhir_queries(tmp_path):
    tools = FHIRToolsForAgents(mcp_url="http://localhost:8004")
    tools.pdf_generator = PatientAssessmentReport(output_dir=str(tmp_path))

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.read_fhir_resource = AsyncMock(
        return_value={"resourceType": "Patient", "id": "42", "name": [{"given": ["Jane"], "family": "Doe"}]}
    )
    mock_client.search_fhir_resources = AsyncMock(return_value={"resourceType": "Bundle", "entry": []})
    tools.mcp_client = mock_client

    raw = asyncio.run(tools.generate_assessment_pdf("42", {"recommendations": ["Monitor BP"]}))
    parsed = json.loads(raw)
    assert parsed["status"] == "success"
    assert Path(parsed["pdf_path"]).exists()
    mock_client.read_fhir_resource.assert_awaited_once_with("Patient", "42", response_format="fhir")
    assert mock_client.search_fhir_resources.await_count == 3


def test_healthcare_models_pydantic_v2_validators():
    demo = PatientDemographics(
        patient_id="1",
        name="Test User",
        birth_date=date(1990, 1, 1),
        gender="female",
    )
    assert demo.age is not None and demo.age >= 30

    with pytest.raises(ValueError):
        VitalSigns(systolic_bp=300)

    qm = QualityMeasure(
        measure_id="m1",
        name="Test",
        description="Test measure",
        numerator=3,
        denominator=4,
        percentage=0.0,
        period="2026",
    )
    assert qm.percentage == 75.0
