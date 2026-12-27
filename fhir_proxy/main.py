from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import httpx
import os
import re
from typing import Optional
from urllib.parse import urlparse
import logging

from service_auth import (
    UNAUTHORIZED_DETAIL,
    UNAUTHORIZED_HEADERS,
    get_cors_origins,
    token_is_valid,
)

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="FHIR Proxy Service", description="Proxy service to handle FHIR requests with CORS support")

# Paths reachable without the internal service token. Everything else — including
# any route added later — requires it, so PHI cannot be exposed by omission.
PUBLIC_PATHS = {"/health", "/docs", "/openapi.json", "/redoc"}
PATIENT_ID_RE = re.compile(r"^[A-Za-z0-9\-\.]{1,64}$")


@app.middleware("http")
async def require_service_token(request: Request, call_next):
    if request.method != "OPTIONS" and request.url.path not in PUBLIC_PATHS:
        if not token_is_valid(request.headers.get("authorization")):
            return JSONResponse(
                {"detail": UNAUTHORIZED_DETAIL},
                status_code=401,
                headers=UNAUTHORIZED_HEADERS,
            )
    return await call_next(request)


# Add CORS middleware with explicit allowed origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

# Default FHIR server
DEFAULT_FHIR_URL = os.getenv("FHIR_SERVER_URL", "http://localhost:8080/fhir")


def normalize_fhir_url(url: str) -> str:
    """Normalize FHIR URL by removing trailing slash to prevent double slash issues"""
    return url.strip().rstrip('/')


def _allowed_fhir_prefixes() -> list[str]:
    prefixes = [normalize_fhir_url(DEFAULT_FHIR_URL)]
    extra = os.getenv("ALLOWED_FHIR_URLS", "")
    for item in extra.split(","):
        cleaned = normalize_fhir_url(item)
        if cleaned:
            prefixes.append(cleaned)
    return prefixes


def resolve_target_url(fhir_url: Optional[str]) -> str:
    """Validate optional fhir_url override against an explicit allowlist to prevent SSRF."""
    if not fhir_url or not fhir_url.strip():
        return normalize_fhir_url(DEFAULT_FHIR_URL)

    candidate = normalize_fhir_url(fhir_url)
    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Invalid FHIR server URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise HTTPException(status_code=400, detail="Invalid FHIR server URL format")

    for allowed in _allowed_fhir_prefixes():
        allowed_parsed = urlparse(allowed)
        if (
            parsed.scheme == allowed_parsed.scheme
            and parsed.netloc == allowed_parsed.netloc
            and (
                candidate == allowed
                or candidate.startswith(allowed + "/")
            )
        ):
            return candidate

    logger.warning("Blocked disallowed fhir_url override: %s", parsed.netloc)
    raise HTTPException(
        status_code=403,
        detail="Requested FHIR server URL is not in the configured allowlist",
    )


def validate_patient_id(patient_id: str) -> str:
    """Prevent path traversal when interpolating patient_id into upstream FHIR paths."""
    if not PATIENT_ID_RE.fullmatch(patient_id) or ".." in patient_id:
        raise HTTPException(status_code=400, detail="Invalid patient ID format")
    return patient_id

@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {"status": "healthy", "service": "fhir-proxy"}

@app.get("/fhir/metadata")
async def get_metadata(fhir_url: Optional[str] = None):
    """Get FHIR server metadata/CapabilityStatement"""
    target_url = resolve_target_url(fhir_url)
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{target_url}/metadata")
            response.raise_for_status()
            return response.json()
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to FHIR server: {e}")
        raise HTTPException(status_code=503, detail=f"Failed to connect to FHIR server: {str(e)}")
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error from FHIR server: {e}")
        raise HTTPException(status_code=e.response.status_code, detail=f"FHIR server error: {str(e)}")

@app.get("/fhir/Patient")
async def search_patients(fhir_url: Optional[str] = None, name: Optional[str] = None, _count: Optional[int] = 20):
    """Search for patients"""
    target_url = resolve_target_url(fhir_url)
    
    # Build query parameters
    params = {"_count": _count}
    if name:
        params["name"] = name
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{target_url}/Patient", params=params)
            response.raise_for_status()
            return response.json()
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to FHIR server: {e}")
        raise HTTPException(status_code=503, detail=f"Failed to connect to FHIR server: {str(e)}")
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error from FHIR server: {e}")
        raise HTTPException(status_code=e.response.status_code, detail=f"FHIR server error: {str(e)}")

@app.get("/fhir/Patient/{patient_id}")
async def get_patient(patient_id: str, fhir_url: Optional[str] = None):
    """Get specific patient by ID"""
    patient_id = validate_patient_id(patient_id)
    target_url = resolve_target_url(fhir_url)
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{target_url}/Patient/{patient_id}")
            response.raise_for_status()
            return response.json()
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to FHIR server: {e}")
        raise HTTPException(status_code=503, detail=f"Failed to connect to FHIR server: {str(e)}")
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error from FHIR server: {e}")
        if e.response.status_code == 404:
            raise HTTPException(status_code=404, detail=f"Patient {patient_id} not found")
        raise HTTPException(status_code=e.response.status_code, detail=f"FHIR server error: {str(e)}")

@app.get("/fhir/Patient/{patient_id}/Condition")
async def get_patient_conditions(patient_id: str, fhir_url: Optional[str] = None):
    """Get conditions for a specific patient"""
    patient_id = validate_patient_id(patient_id)
    target_url = resolve_target_url(fhir_url)
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{target_url}/Condition", params={"patient": patient_id})
            response.raise_for_status()
            return response.json()
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to FHIR server: {e}")
        raise HTTPException(status_code=503, detail=f"Failed to connect to FHIR server: {str(e)}")
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error from FHIR server: {e}")
        raise HTTPException(status_code=e.response.status_code, detail=f"FHIR server error: {str(e)}")

@app.get("/fhir/Patient/{patient_id}/MedicationStatement")
async def get_patient_medications(patient_id: str, fhir_url: Optional[str] = None):
    """Get medications for a specific patient"""
    patient_id = validate_patient_id(patient_id)
    target_url = resolve_target_url(fhir_url)
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{target_url}/MedicationStatement", params={"patient": patient_id})
            response.raise_for_status()
            return response.json()
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to FHIR server: {e}")
        raise HTTPException(status_code=503, detail=f"Failed to connect to FHIR server: {str(e)}")
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error from FHIR server: {e}")
        raise HTTPException(status_code=e.response.status_code, detail=f"FHIR server error: {str(e)}")

@app.get("/fhir/Patient/{patient_id}/Observation")
async def get_patient_observations(patient_id: str, fhir_url: Optional[str] = None):
    """Get observations for a specific patient"""
    patient_id = validate_patient_id(patient_id)
    target_url = resolve_target_url(fhir_url)
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{target_url}/Observation", params={"patient": patient_id})
            response.raise_for_status()
            return response.json()
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to FHIR server: {e}")
        raise HTTPException(status_code=503, detail=f"Failed to connect to FHIR server: {str(e)}")
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error from FHIR server: {e}")
        raise HTTPException(status_code=e.response.status_code, detail=f"FHIR server error: {str(e)}")

@app.get("/fhir/Condition")
async def search_conditions(request: Request, fhir_url: Optional[str] = None):
    """Search for conditions with query parameters"""
    target_url = resolve_target_url(fhir_url)
    
    # Extract all query parameters except fhir_url
    params = dict(request.query_params)
    params.pop('fhir_url', None)
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{target_url}/Condition", params=params)
            response.raise_for_status()
            return response.json()
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to FHIR server: {e}")
        raise HTTPException(status_code=503, detail=f"Failed to connect to FHIR server: {str(e)}")
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error from FHIR server: {e}")
        raise HTTPException(status_code=e.response.status_code, detail=f"FHIR server error: {str(e)}")

@app.get("/fhir/MedicationRequest")
async def search_medication_requests(request: Request, fhir_url: Optional[str] = None):
    """Search for medication requests with query parameters"""
    target_url = resolve_target_url(fhir_url)
    
    # Extract all query parameters except fhir_url
    params = dict(request.query_params)
    params.pop('fhir_url', None)
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{target_url}/MedicationRequest", params=params)
            response.raise_for_status()
            return response.json()
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to FHIR server: {e}")
        raise HTTPException(status_code=503, detail=f"Failed to connect to FHIR server: {str(e)}")
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error from FHIR server: {e}")
        raise HTTPException(status_code=e.response.status_code, detail=f"FHIR server error: {str(e)}")

@app.get("/fhir/Observation")
async def search_observations(request: Request, fhir_url: Optional[str] = None):
    """Search for observations with query parameters"""
    target_url = resolve_target_url(fhir_url)
    
    # Extract all query parameters except fhir_url
    params = dict(request.query_params)
    params.pop('fhir_url', None)
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{target_url}/Observation", params=params)
            response.raise_for_status()
            return response.json()
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to FHIR server: {e}")
        raise HTTPException(status_code=503, detail=f"Failed to connect to FHIR server: {str(e)}")
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error from FHIR server: {e}")
        raise HTTPException(status_code=e.response.status_code, detail=f"FHIR server error: {str(e)}")

@app.get("/fhir/test-connection")
async def test_fhir_connection(fhir_url: Optional[str] = None):
    """Test connection to FHIR server"""
    target_url = resolve_target_url(fhir_url)
    
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            # Test with metadata endpoint
            response = await client.get(f"{target_url}/metadata")
            response.raise_for_status()
            
            metadata = response.json()
            server_info = {
                "software": metadata.get("software", {}).get("name", "Unknown"),
                "version": metadata.get("software", {}).get("version", "Unknown"),
                "fhirVersion": metadata.get("fhirVersion", "Unknown")
            }
            
            return {
                "success": True,
                "message": "Successfully connected to FHIR server",
                "serverInfo": server_info,
                "url": target_url
            }
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to FHIR server: {e}")
        return {
            "success": False,
            "message": f"Failed to connect to FHIR server: {str(e)}",
            "url": target_url
        }
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error from FHIR server: {e}")
        return {
            "success": False,
            "message": f"FHIR server returned error: {e.response.status_code}",
            "url": target_url
        }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8003) 