"""
Real AI Agent Backend Service
FastAPI backend that integrates AutoGen and CrewAI agents with LLM communication tracking
"""

from fastapi import FastAPI, Header, HTTPException, Depends, BackgroundTasks, APIRouter, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, ConfigDict
from typing import Dict, List, Any, Optional
import asyncio
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime
import uuid
import httpx
from crewai.events.event_bus import crewai_event_bus
from crewai.events.types.llm_events import (
    LLMCallCompletedEvent,
    LLMCallFailedEvent,
    LLMCallStartedEvent,
)

# Add shared modules to path
sys.path.append(os.path.join(os.path.dirname(__file__), '..', 'shared'))
sys.path.append(os.path.join(os.path.dirname(__file__), '..', 'autogen_fhir_agent'))
sys.path.append(os.path.join(os.path.dirname(__file__), '..', 'crewai_fhir_agent'))

from llm_communication_tracker import (
    LLMCommunicationTracker,
    AutoGenLLMWrapper,
    AgentFramework,
    LLMProvider
)
from fhir_client import FHIRClient, FHIRConfig
from fhir_tools import FHIRToolsForAgents
from service_auth import (
    UNAUTHORIZED_DETAIL,
    UNAUTHORIZED_HEADERS,
    get_cors_origins,
    token_is_valid,
)

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def require_service_token(authorization: str = Header(None)):
    """Authenticate the caller against the shared internal service token."""
    if not token_is_valid(authorization):
        raise HTTPException(
            status_code=401,
            detail=UNAUTHORIZED_DETAIL,
            headers=UNAUTHORIZED_HEADERS,
        )


app = FastAPI(title="Real AI Agent Backend", version="1.0.0")
api_router = APIRouter(prefix="/api", dependencies=[Depends(require_service_token)])

RETRY_AFTER_SECONDS = 300


class LLMUpstreamUnavailable(Exception):
    """The upstream LLM provider refused the call with a 429 (no quota, or rate limited)."""

    def __init__(self, error_code: str, provider_message: str):
        super().__init__(provider_message)
        self.error_code = error_code
        self.provider_message = provider_message


def raise_if_upstream_unavailable(exc: Exception):
    """Re-raise a 429 from the LLM provider as an availability error.

    Quota exhaustion and rate limiting are availability conditions, not server
    faults: callers need a 503 they can back off on, not an opaque 500. Classification
    reuses the tracker's parser so the HTTP status always agrees with the error_breakdown
    reported by /api/communications/stats.
    """
    _, error_type, error_code = tracker.parse_openai_error(exc)
    if error_code != 429:
        return
    raise LLMUpstreamUnavailable(
        "llm_quota_exhausted" if error_type == "quota_exceeded" else "llm_rate_limited",
        str(exc),
    ) from exc


@app.exception_handler(LLMUpstreamUnavailable)
async def llm_upstream_unavailable_handler(request: Request, exc: LLMUpstreamUnavailable):
    logger.error(f"LLM upstream unavailable ({exc.error_code}): {exc.provider_message}")
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
        content={
            "error": exc.error_code,
            "message": (
                "The shared LLM provider rejected the request, so no agent assessment "
                "could be run. No clinical conclusion was produced."
            ),
            "provider_message": exc.provider_message,
            "retry_after": RETRY_AFTER_SECONDS,
            "service": "agent-backend",
        },
    )

# Add a logging middleware (log path only, never query strings or auth headers)
@app.middleware("http")
async def log_requests(request: Request, call_next):
    logger.info(f"Incoming request: {request.method} {request.url.path}")
    response = await call_next(request)
    logger.info(f"Response status code: {response.status_code}")
    return response

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-OpenAI-API-Key"],
)

# Global tracker instance
tracker = LLMCommunicationTracker(webhook_url=os.getenv("WEBHOOK_URL"))

# Agent wrappers
autogen_wrapper = AutoGenLLMWrapper(tracker)

# Active scenarios storage
active_scenarios: Dict[str, Dict] = {}


def get_fhir_config() -> FHIRConfig:
    """FastAPI dependency to get FHIR configuration"""
    return FHIRConfig(
        base_url=os.getenv("FHIR_SERVER_URL", "http://localhost:8080/fhir"),
        client_id=os.getenv("FHIR_CLIENT_ID", "default-client-id"),
        client_secret=os.getenv("FHIR_CLIENT_SECRET"),
    )


class AgentConfig(BaseModel):
    model: str = "gpt-4"
    temperature: float = 0.1
    track_communications: bool = True


class ScenarioConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: str
    patient_id: str = Field(..., alias='patientId')
    patient_name: str = Field(..., alias='patientName')
    chief_complaint: Optional[str] = Field(None, alias='chiefComplaint')
    urgency_level: str = Field("routine", alias='urgencyLevel')
    additional_context: Optional[str] = Field(None, alias='additionalContext')


class AgentExecutionConfig(BaseModel):
    model: str
    temperature: float
    track_communications: bool


class TaskExecutionRequest(BaseModel):
    agent_id: str
    agent_name: str
    task: str
    patient_id: Optional[str] = None
    context: Optional[str] = None
    config: Dict[str, Any]


class ScenarioExecutionRequest(BaseModel):
    patient_id: str
    scenario_config: ScenarioConfig
    agent_config: AgentExecutionConfig


@app.get("/")
async def root():
    return {"message": "Real AI Agent Backend Service", "status": "active"}


# Unauthenticated: the container healthcheck probes this and it exposes no PHI.
@app.get("/api/health")
async def health_check():
    return {
        "status": "healthy",
        "tracker_active": len(tracker.active_sessions),
        "total_communications": len(tracker.communications),
        "frameworks_available": ["autogen", "crewai"]
    }


def _serialize_communication(comm) -> Dict[str, Any]:
    return {
        "id": comm.id,
        "agentId": comm.agent_id,
        "agentName": comm.agent_name,
        "framework": comm.framework.value,
        "provider": comm.provider.value,
        "model": comm.model,
        "sessionStart": comm.session_start.isoformat(),
        "sessionEnd": comm.session_end.isoformat() if comm.session_end else None,
        "patientId": comm.patient_id,
        "scenarioType": comm.scenario_type,
        "totalInputTokens": comm.total_input_tokens,
        "totalOutputTokens": comm.total_output_tokens,
        "totalTokens": comm.total_tokens,
        "costEstimate": comm.cost_estimate,
        "responseTimeMs": comm.response_time_ms,
        "finalResponse": comm.final_response,
        "confidenceScore": comm.confidence_score,
        "functionCallsMade": comm.function_calls_made,
        "toolsUsed": comm.tools_used,
        "errorMessage": comm.error_message,
        "messages": [
            {
                "id": msg.id,
                "timestamp": msg.timestamp.isoformat(),
                "role": msg.role,
                "content": msg.content,
                "tokens": msg.tokens,
                "functionCall": msg.function_call,
                "toolCalls": msg.tool_calls,
            }
            for msg in comm.messages
        ],
    }


@api_router.get("/communications")
async def get_communications():
    """Get all LLM communications"""
    return [_serialize_communication(comm) for comm in tracker.communications.values()]


@api_router.get("/communications/stats")
async def get_communication_stats():
    """Get communication statistics"""
    return tracker.get_communication_stats()


@api_router.get("/communications/{comm_id}")
async def get_communication(comm_id: str):
    """Get a specific communication by ID"""
    comm = tracker.get_communication(comm_id)
    if not comm:
        raise HTTPException(status_code=404, detail="Communication not found")
    
    return {
        "id": comm.id,
        "agentName": comm.agent_name,
        "framework": comm.framework.value,
        "model": comm.model,
        "sessionStart": comm.session_start.isoformat(),
        "sessionEnd": comm.session_end.isoformat() if comm.session_end else None,
        "totalTokens": comm.total_tokens,
        "costEstimate": comm.cost_estimate,
        "responseTimeMs": comm.response_time_ms,
        "finalResponse": comm.final_response,
        "messages": [
            {
                "id": msg.id,
                "timestamp": msg.timestamp.isoformat(),
                "role": msg.role,
                "content": msg.content,
                "tokens": msg.tokens
            }
            for msg in comm.messages
        ]
    }


@api_router.post("/autogen/comprehensive")
async def execute_autogen_comprehensive(
    request: ScenarioExecutionRequest,
    x_openai_api_key: Optional[str] = Header(None),
):
    return await execute_autogen_scenario(request, "comprehensive_assessment", x_openai_api_key)


@api_router.post("/autogen/emergency")
async def execute_autogen_emergency(
    request: ScenarioExecutionRequest,
    x_openai_api_key: Optional[str] = Header(None),
):
    return await execute_autogen_scenario(request, "emergency_assessment", x_openai_api_key)


@api_router.post("/autogen/medication_review")
async def execute_autogen_medication_review(
    request: ScenarioExecutionRequest,
    x_openai_api_key: Optional[str] = Header(None),
):
    return await execute_autogen_scenario(request, "medication_reconciliation", x_openai_api_key)


@api_router.post("/crewai/comprehensive")
async def execute_crewai_comprehensive(
    request: ScenarioExecutionRequest,
    x_openai_api_key: Optional[str] = Header(None),
):
    return await execute_crewai_scenario(request, "comprehensive_assessment", x_openai_api_key)


@api_router.post("/crewai/emergency")
async def execute_crewai_emergency(
    request: ScenarioExecutionRequest,
    x_openai_api_key: Optional[str] = Header(None),
):
    return await execute_crewai_scenario(request, "emergency_triage", x_openai_api_key)


@api_router.post("/crewai/medication_review")
async def execute_crewai_medication_review(
    request: ScenarioExecutionRequest,
    x_openai_api_key: Optional[str] = Header(None),
):
    return await execute_crewai_scenario(request, "medication_review", x_openai_api_key)


class PDFGenerationRequest(BaseModel):
    patient_id: str
    assessment_type: str = "comprehensive"
    assessment_data: Dict[str, Any] = Field(default_factory=dict)
    conversation_data: Dict[str, Any] = Field(default_factory=dict)
    filename: Optional[str] = None


@api_router.post("/autogen/generate-pdf")
@api_router.post("/crewai/generate-pdf")
async def generate_assessment_pdf(request: PDFGenerationRequest):
    """Generate a PDF assessment report via FHIR MCP tools."""
    try:
        mcp_url = os.getenv("FHIR_MCP_URL", "http://localhost:8004")
        fhir_tools = FHIRToolsForAgents(mcp_url=mcp_url)
        assessment_data = dict(request.assessment_data or {})
        if request.conversation_data:
            assessment_data["conversation"] = request.conversation_data

        raw_result = await fhir_tools.generate_assessment_pdf(
            patient_id=request.patient_id,
            assessment_data=assessment_data,
            filename=request.filename or f"assessment_{request.patient_id}_{request.assessment_type}.pdf",
        )
        pdf_result = json.loads(raw_result) if isinstance(raw_result, str) else raw_result
        if pdf_result.get("status") == "success":
            pdf_path = pdf_result.get("pdf_path") or ""
            return {
                "success": True,
                "pdfPath": pdf_path,
                "filename": os.path.basename(pdf_path),
                "size": os.path.getsize(pdf_path) if pdf_path and os.path.exists(pdf_path) else 0,
            }
        return {"success": False, "error": pdf_result.get("error", "Failed to generate PDF")}
    except Exception as e:
        logger.error(f"Error generating PDF: {e}")
        return {"success": False, "error": str(e)}


@api_router.get("/reports/{filename}")
async def download_report(filename: str):
    """Serve a generated PDF report safely through the authenticated API router."""
    reports_root = os.path.realpath(os.path.join(os.getcwd(), "reports"))
    safe_name = os.path.basename(filename)
    path = os.path.realpath(os.path.join(reports_root, safe_name))
    if safe_name != filename or not path.startswith(reports_root + os.sep) or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Report not found")
    return FileResponse(path, media_type="application/pdf", filename=safe_name)


async def execute_autogen_scenario(
    request: ScenarioExecutionRequest,
    scenario_type: str,
    x_openai_api_key: Optional[str] = Header(None),
):
    """Generic executor for AutoGen scenarios"""
    scenario_id = str(uuid.uuid4())
    start_time = datetime.now()
    fhir_config = get_fhir_config()
    logger.info(f"Executing AutoGen scenario '{scenario_type}' with ID: {scenario_id}")

    active_scenarios[scenario_id] = {
        "status": "running",
        "start_time": start_time.isoformat(),
        "framework": "autogen",
        "scenario_type": scenario_type,
        "patient_id": request.patient_id
    }

    # Get API key (caller override or server environment)
    api_key = (x_openai_api_key or "").strip() or os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(status_code=400, detail="OpenAI API key not configured")

    try:
        from autogen_fhir_agent.agents import HealthcareAutogenSystem

        # Create AutoGen system honoring requested model & temperature
        autogen_system = HealthcareAutogenSystem(
            api_key,
            fhir_config,
            mcp_url=os.getenv("FHIR_MCP_URL"),
            model=request.agent_config.model,
            temperature=request.agent_config.temperature,
        )
        
        # Wrap relevant agents without starting phantom empty communication records
        relevant_agents = autogen_system.get_agents_for_scenario(scenario_type)
        if not relevant_agents:
            raise HTTPException(status_code=400, detail=f"No agents configured for scenario: {scenario_type}")

        tracked_agent_ids = []
        for agent_name, agent in relevant_agents.items():
            agent_id = f"{scenario_id}-{agent_name}"
            tracked_agent_ids.append(agent_id)
            if request.agent_config.track_communications:
                autogen_wrapper.wrap_agent(
                    agent,
                    agent_id=agent_id,
                    agent_name=agent_name,
                    specialty="general",
                    patient_id=request.patient_id,
                    scenario_type=scenario_type,
                )

        result = await autogen_system.execute_scenario(
            scenario_type=scenario_type,
            patient_id=request.patient_id,
            chief_complaint=request.scenario_config.chief_complaint,
        )

        scenario_comms = [
            comm for comm in tracker.communications.values()
            if comm.agent_id in tracked_agent_ids
        ]
        serialized_comms = [_serialize_communication(comm) for comm in scenario_comms]
        agent_results = [
            {
                "agent_id": agent_key,
                "output": comm.final_response,
                "recommendations": [],
                "confidence": comm.confidence_score,
                "communication_ids": [comm.id],
            }
            for comm in scenario_comms
            for agent_key in [comm.agent_id.replace(f"{scenario_id}-", "")]
        ]
        summary_data = result.get("summary") if isinstance(result, dict) else None
        if isinstance(summary_data, dict):
            recs = summary_data.get("recommendations") or []
            summary_text = "\n".join(recs[:3]) if recs else json.dumps(summary_data)
        else:
            summary_text = str(summary_data or "")

        active_scenarios[scenario_id]["status"] = "completed"
        active_scenarios[scenario_id]["end_time"] = datetime.now().isoformat()
        active_scenarios[scenario_id]["result"] = result

        return {
            "scenario_id": scenario_id,
            "status": "completed",
            "result": result,
            "summary": summary_text,
            "communications": serialized_comms,
            "agent_results": agent_results,
        }

    except ImportError:
        active_scenarios[scenario_id]["status"] = "failed"
        active_scenarios[scenario_id]["error"] = "AutoGen module not available"
        raise HTTPException(status_code=500, detail="AutoGen module not available.")
    except HTTPException:
        active_scenarios[scenario_id]["status"] = "failed"
        raise
    except Exception as e:
        logger.error(f"Scenario execution failed: {e}")
        active_scenarios[scenario_id]["status"] = "failed"
        active_scenarios[scenario_id]["error"] = str(e)
        raise_if_upstream_unavailable(e)
        raise HTTPException(status_code=500, detail=f"Scenario execution failed: {e}")


class CrewAITrackingListener:
    """Records the crew's LLM turns into the shared tracker via CrewAI events."""

    def __init__(
        self,
        agent_id: str,
        agent_name: str,
        specialty: str,
        model: str,
        target_llm: Any,
        patient_id: Optional[str] = None,
        scenario_type: str = "assessment",
    ):
        self.agent_id = agent_id
        self.agent_name = agent_name
        self.specialty = specialty
        self.model = model
        self.target_llm = target_llm
        self.patient_id = patient_id
        self.scenario_type = scenario_type
        self._lock = threading.Lock()
        self._runs: Dict[str, Any] = {}
        self._pending_outcomes: Dict[str, tuple[str, Any, float]] = {}
        self.comm_ids: List[str] = []
        # CrewAI swallows LLM exceptions inside its executor loop and still returns a
        # result string, so the endpoint has to inspect these to notice a dead provider.
        self.succeeded = 0
        self.upstream_error: Optional[LLMUpstreamUnavailable] = None

    @staticmethod
    def _format_messages(messages: Any) -> str:
        if isinstance(messages, str):
            return messages
        if isinstance(messages, list):
            return "\n".join(
                str(m.get("content", m)) if isinstance(m, dict) else str(m)
                for m in messages
            )
        return ""

    def _finalize_completed(
        self, comm_id: str, started: float, finished: float, event: LLMCallCompletedEvent
    ):
        text = str(event.response) if event.response is not None else ""
        tracker.add_message(
            comm_id=comm_id,
            role="assistant",
            content=text,
            tokens=max(1, len(text) // 4) if text else None,
        )
        tracker.complete_communication(
            comm_id=comm_id,
            final_response=text,
            response_time_ms=max(0, int((finished - started) * 1000)),
        )
        self.succeeded += 1

    def _finalize_failed(
        self, comm_id: str, started: float, finished: float, event: LLMCallFailedEvent
    ):
        error_message, error_type, error_code = tracker.parse_openai_error(
            RuntimeError(event.error)
        )
        tracker.complete_communication(
            comm_id=comm_id,
            final_response="",
            response_time_ms=max(0, int((finished - started) * 1000)),
            error_message=error_message,
            error_type=error_type,
            error_code=error_code,
        )
        if error_code == 429:
            self.upstream_error = LLMUpstreamUnavailable(
                "llm_quota_exhausted"
                if error_type == "quota_exceeded"
                else "llm_rate_limited",
                error_message,
            )

    def _on_started(self, source: Any, event: LLMCallStartedEvent):
        if source is not self.target_llm:
            return
        now = time.time()
        with self._lock:
            prompt_text = self._format_messages(event.messages)
            comm_id = tracker.start_communication(
                agent_id=self.agent_id,
                agent_name=self.agent_name,
                agent_specialty=self.specialty,
                framework=AgentFramework.CREWAI,
                provider=LLMProvider.OPENAI,
                model=self.model,
                patient_id=self.patient_id,
                scenario_type=self.scenario_type,
            )
            self.comm_ids.append(comm_id)
            tracker.add_message(
                comm_id=comm_id,
                role="user",
                content=prompt_text,
                tokens=max(1, len(prompt_text) // 4) if prompt_text else None,
            )
            pending = self._pending_outcomes.pop(event.call_id, None)
            if pending is None:
                self._runs[event.call_id] = (comm_id, now)
                return
            kind, outcome_event, finished = pending
            if kind == "completed":
                self._finalize_completed(comm_id, now, finished, outcome_event)
            else:
                self._finalize_failed(comm_id, now, finished, outcome_event)

    def _on_completed(self, source: Any, event: LLMCallCompletedEvent):
        if source is not self.target_llm:
            return
        now = time.time()
        with self._lock:
            run = self._runs.pop(event.call_id, None)
            if run is None:
                self._pending_outcomes[event.call_id] = ("completed", event, now)
                return
            comm_id, started = run
            self._finalize_completed(comm_id, started, now, event)

    def _on_failed(self, source: Any, event: LLMCallFailedEvent):
        if source is not self.target_llm:
            return
        now = time.time()
        with self._lock:
            run = self._runs.pop(event.call_id, None)
            if run is None:
                self._pending_outcomes[event.call_id] = ("failed", event, now)
                return
            comm_id, started = run
            self._finalize_failed(comm_id, started, now, event)

    def attach(self):
        crewai_event_bus.register_handler(LLMCallStartedEvent, self._on_started)
        crewai_event_bus.register_handler(LLMCallCompletedEvent, self._on_completed)
        crewai_event_bus.register_handler(LLMCallFailedEvent, self._on_failed)

    def detach(self):
        crewai_event_bus.off(LLMCallStartedEvent, self._on_started)
        crewai_event_bus.off(LLMCallCompletedEvent, self._on_completed)
        crewai_event_bus.off(LLMCallFailedEvent, self._on_failed)


def build_crewai_crew(manager, scenario_type: str, request: ScenarioExecutionRequest):
    """Map an agent-backend scenario type onto HealthcareAgentManager's crew factories."""
    if scenario_type == "comprehensive_assessment":
        return manager.create_patient_assessment_crew(
            request.patient_id,
            request.scenario_config.chief_complaint,
        )
    if scenario_type == "emergency_triage":
        return manager.create_emergency_assessment_crew(
            request.patient_id,
            request.scenario_config.chief_complaint or "Emergency assessment",
        )
    if scenario_type == "medication_review":
        return manager.create_medication_reconciliation_crew(request.patient_id)
    raise HTTPException(
        status_code=400, detail=f"No CrewAI crew configured for scenario: {scenario_type}"
    )


async def execute_crewai_scenario(
    request: ScenarioExecutionRequest,
    scenario_type: str,
    x_openai_api_key: Optional[str] = Header(None),
):
    """Generic executor for CrewAI scenarios"""
    scenario_id = str(uuid.uuid4())
    start_time = datetime.now()
    fhir_config = get_fhir_config()
    logger.info(f"Executing CrewAI scenario '{scenario_type}' with ID: {scenario_id}")

    active_scenarios[scenario_id] = {
        "status": "running",
        "start_time": start_time.isoformat(),
        "framework": "crewai",
        "scenario_type": scenario_type,
        "patient_id": request.patient_id
    }

    # Get API key (caller override or server environment)
    api_key = (x_openai_api_key or "").strip() or os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(status_code=400, detail="OpenAI API key not configured")

    try:
        from crewai_fhir_agent.agents import HealthcareAgentManager
        
        # Initialize CrewAI system honoring requested model & temperature
        crewai_manager = HealthcareAgentManager(
            api_key,
            fhir_config,
            mcp_url=os.getenv("FHIR_MCP_URL"),
            model=request.agent_config.model,
            temperature=request.agent_config.temperature,
        )

        crew_executor = build_crewai_crew(crewai_manager, scenario_type, request)

        # Every agent in the crew shares the manager's single LLM instance, so
        # filtering events on target_llm covers the whole crew.
        crew_id = f"{scenario_id}-crew"
        tracking = CrewAITrackingListener(
            agent_id=crew_id,
            agent_name=f"{scenario_type}_crew",
            specialty="multi_disciplinary",
            model=request.agent_config.model,
            target_llm=crewai_manager.llm,
            patient_id=request.patient_id,
            scenario_type=scenario_type,
        )
        if request.agent_config.track_communications:
            tracking.attach()
        try:
            result = await asyncio.to_thread(crew_executor.kickoff)
            crewai_event_bus.flush(timeout=5.0)
        finally:
            if request.agent_config.track_communications:
                tracking.detach()

        # A crew whose every LLM call was refused still returns a placebo result string.
        # Surface that as unavailability rather than a completed assessment.
        if tracking.upstream_error and tracking.succeeded == 0:
            raise tracking.upstream_error

        scenario_comms = [
            tracker.communications[cid]
            for cid in tracking.comm_ids
            if cid in tracker.communications
        ]
        serialized_comms = [_serialize_communication(comm) for comm in scenario_comms]

        active_scenarios[scenario_id]["status"] = "completed"
        active_scenarios[scenario_id]["end_time"] = datetime.now().isoformat()
        active_scenarios[scenario_id]["result"] = str(result)

        return {
            "scenario_id": scenario_id,
            "status": "completed",
            "result": str(result),
            "summary": str(result),
            "communications": serialized_comms,
            "agent_results": [],
        }

    except ImportError:
        active_scenarios[scenario_id]["status"] = "failed"
        active_scenarios[scenario_id]["error"] = "CrewAI module not available"
        raise HTTPException(status_code=500, detail="CrewAI module not available.")
    except (HTTPException, LLMUpstreamUnavailable):
        active_scenarios[scenario_id]["status"] = "failed"
        raise
    except Exception as e:
        logger.error(f"Scenario execution failed: {e}")
        active_scenarios[scenario_id]["status"] = "failed"
        active_scenarios[scenario_id]["error"] = str(e)
        raise_if_upstream_unavailable(e)
        raise HTTPException(status_code=500, detail=f"Scenario execution failed: {e}")


@api_router.get("/scenarios")
async def get_scenarios():
    """Get all scenarios"""
    return list(active_scenarios.values())


@api_router.get("/scenarios/{scenario_id}")
async def get_scenario(scenario_id: str):
    """Get a specific scenario"""
    if scenario_id not in active_scenarios:
        raise HTTPException(status_code=404, detail="Scenario not found")
    
    return active_scenarios[scenario_id]


@api_router.delete("/scenarios/{scenario_id}")
async def delete_scenario(scenario_id: str):
    """Delete a scenario"""
    if scenario_id not in active_scenarios:
        raise HTTPException(status_code=404, detail="Scenario not found")
    
    del active_scenarios[scenario_id]
    return {"message": "Scenario deleted successfully"}


@api_router.get("/export/communications")
async def export_communications():
    """Export all communications data"""
    return {"data": tracker.export_communications()}

app.include_router(api_router)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002) 