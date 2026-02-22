"""AI Incident Responder - Azure Durable Functions with Microsoft Agent Framework.

Entry point for the Azure Functions app. Registers:
  - Two AI agents via Agent Framework (IncidentAnalyzer, RemediationExecutor)
  - Durable orchestration for incident response with HITL approval
  - SignalR activities for real-time frontend streaming
  - HTTP endpoints for incident management and the UI
"""

import json
import logging
import os
from pathlib import Path

import azure.functions as func

from agent_framework.azure import AgentFunctionApp, AzureOpenAIChatClient

from config import SIGNALR_HUB_NAME, SIGNALR_CONNECTION_SETTING
from activities.signalr import register_signalr_activities
from orchestrators.incident_response import register_orchestrator


# =============================================================================
# Agent Setup -- Microsoft Agent Framework
# =============================================================================

# AzureOpenAIChatClient reads from environment variables:
#   AZURE_OPENAI_ENDPOINT
#   AZURE_OPENAI_CHAT_DEPLOYMENT_NAME
#   AZURE_OPENAI_API_KEY (or use managed identity)
chat_client = AzureOpenAIChatClient(
    api_key=os.getenv("AZURE_OPENAI_API_KEY"),
)

analyzer_agent = chat_client.as_agent(
    name="IncidentAnalyzer",
    instructions=(
        "You are an expert production incident response analyst. "
        "When given an incident report, you analyze logs, metrics, and system state "
        "to diagnose the root cause and propose a remediation plan. "
        "You always respond with well-structured JSON as requested. "
        "You are thorough, precise, and include confidence levels in your assessments. "
        "Your remediation steps are ordered by priority and include risk assessments."
    ),
)

remediator_agent = chat_client.as_agent(
    name="RemediationExecutor",
    instructions=(
        "You are a remediation execution specialist for production systems. "
        "When given a remediation step, you describe how you would execute it, "
        "including the specific commands, API calls, or configuration changes needed. "
        "You simulate the execution and report the outcome realistically. "
        "You always respond with well-structured JSON as requested. "
        "You are careful about risk assessment and rollback procedures."
    ),
)

# =============================================================================
# App Setup -- AgentFunctionApp (extends df.DFApp)
# =============================================================================

app = AgentFunctionApp(
    agents=[analyzer_agent, remediator_agent],
    enable_health_check=True,
)

# Register orchestration + activities
register_orchestrator(app)
register_signalr_activities(app, SIGNALR_HUB_NAME, SIGNALR_CONNECTION_SETTING)


# =============================================================================
# UI - Serve index.html
# =============================================================================


@app.route(route="index", methods=["GET"])
async def http_index(req: func.HttpRequest) -> func.HttpResponse:
    """Serve the main UI page."""
    html_path = Path(__file__).parent / "content" / "index.html"
    try:
        with open(html_path) as f:
            return func.HttpResponse(f.read(), mimetype="text/html")
    except FileNotFoundError:
        return func.HttpResponse(
            body="<h1>AI Incident Responder</h1><p>UI not found.</p>",
            status_code=200,
            mimetype="text/html",
        )


# =============================================================================
# SignalR - Negotiate Endpoint
# =============================================================================


@app.route(route="negotiate", methods=["POST", "GET"])
@app.generic_input_binding(
    arg_name="connectionInfo",
    type="signalRConnectionInfo",
    hub_name=SIGNALR_HUB_NAME,
    connection_string_setting=SIGNALR_CONNECTION_SETTING,
    user_id="{headers.x-user-id}",
)
async def negotiate(
    req: func.HttpRequest,
    connectionInfo: str,
) -> func.HttpResponse:
    """Returns SignalR connection URL and access token for clients."""
    return func.HttpResponse(
        body=connectionInfo,
        status_code=200,
        mimetype="application/json",
    )


# =============================================================================
# Incident Report - Start Orchestration
# =============================================================================


@app.route(route="incident/report", methods=["POST"])
@app.durable_client_input(client_name="client")
async def report_incident(req: func.HttpRequest, client) -> func.HttpResponse:
    """Start a new incident response orchestration.

    Request body:
    {
        "user_id": "user123",
        "title": "API latency spike in payment service",
        "description": "P99 latency increased from 200ms to 5s...",
        "severity": "critical",
        "affected_service": "payment-api"
    }
    """
    try:
        body = req.get_json()
    except ValueError:
        return func.HttpResponse(
            body=json.dumps({"error": "Invalid JSON body"}),
            status_code=400,
            mimetype="application/json",
        )

    required_fields = ["title", "description"]
    missing = [f for f in required_fields if not body.get(f)]
    if missing:
        return func.HttpResponse(
            body=json.dumps({"error": f"Missing required fields: {missing}"}),
            status_code=400,
            mimetype="application/json",
        )

    # Default user_id from header or body
    user_id = body.get("user_id") or req.headers.get("x-user-id", "anonymous")
    body["user_id"] = user_id

    instance_id = await client.start_new(
        "incident_response_orchestrator",
        client_input=body,
    )

    logging.info(
        "Started incident response %s: '%s' for user %s",
        instance_id, body.get("title"), user_id,
    )

    return func.HttpResponse(
        body=json.dumps({
            "instance_id": instance_id,
            "status": "started",
            "title": body.get("title"),
        }),
        status_code=202,
        mimetype="application/json",
    )


# =============================================================================
# HITL Decision - Approve/Reject Remediation
# =============================================================================


@app.route(route="incident/{instanceId}/decide", methods=["POST"])
@app.durable_client_input(client_name="client")
async def submit_decision(req: func.HttpRequest, client) -> func.HttpResponse:
    """Submit an approval decision for a waiting incident orchestration.

    Request body:
    {
        "decision": "approve" | "reject",
        "notes": "Optional operator notes"
    }
    """
    instance_id = req.route_params.get("instanceId")

    try:
        body = req.get_json()
    except ValueError:
        return func.HttpResponse(
            body=json.dumps({"error": "Invalid JSON body"}),
            status_code=400,
            mimetype="application/json",
        )

    decision = body.get("decision")
    if decision not in ("approve", "reject"):
        return func.HttpResponse(
            body=json.dumps({"error": "decision must be 'approve' or 'reject'"}),
            status_code=400,
            mimetype="application/json",
        )

    # Check if instance exists and is running
    status = await client.get_status(instance_id)
    if not status:
        return func.HttpResponse(
            body=json.dumps({"error": "Incident not found"}),
            status_code=404,
            mimetype="application/json",
        )

    if status.runtime_status.name != "Running":
        return func.HttpResponse(
            body=json.dumps({
                "error": "Incident is not waiting for input",
                "status": status.runtime_status.name,
            }),
            status_code=400,
            mimetype="application/json",
        )

    # Raise the external event -- this is what resumes the orchestrator
    await client.raise_event(instance_id, "ApprovalDecision", body)

    logging.info("Decision '%s' submitted for incident %s", decision, instance_id)

    return func.HttpResponse(
        body=json.dumps({
            "instance_id": instance_id,
            "status": "decision_submitted",
            "decision": decision,
        }),
        status_code=200,
        mimetype="application/json",
    )


# =============================================================================
# Incident Status - Poll current state
# =============================================================================


@app.route(route="incident/{instanceId}/status", methods=["GET"])
@app.durable_client_input(client_name="client")
async def get_incident_status(req: func.HttpRequest, client) -> func.HttpResponse:
    """Get the current status of an incident orchestration."""
    instance_id = req.route_params.get("instanceId")

    status = await client.get_status(instance_id, show_input=True)
    if not status:
        return func.HttpResponse(
            body=json.dumps({"error": "Incident not found"}),
            status_code=404,
            mimetype="application/json",
        )

    return func.HttpResponse(
        body=json.dumps({
            "instance_id": instance_id,
            "runtime_status": status.runtime_status.name,
            "custom_status": status.custom_status,
            "input": status.input_ if hasattr(status, "input_") else None,
            "output": status.output if hasattr(status, "output") else None,
            "created_time": status.created_time.isoformat() if status.created_time else None,
            "last_updated_time": status.last_updated_time.isoformat() if status.last_updated_time else None,
        }),
        status_code=200,
        mimetype="application/json",
    )


# =============================================================================
# List All Incidents
# =============================================================================


@app.route(route="incidents", methods=["GET"])
@app.durable_client_input(client_name="client")
async def list_incidents(req: func.HttpRequest, client) -> func.HttpResponse:
    """List all incident orchestration instances."""
    try:
        instances = await client.get_status_all()
    except Exception as e:
        logging.warning("get_status_all failed: %s", e)
        instances = []

    results = []
    for inst in instances:
        # Only include our orchestrator instances
        name = getattr(inst, "name", None) or ""
        if name and name != "incident_response_orchestrator":
            continue
        results.append({
            "instance_id": inst.instance_id,
            "runtime_status": inst.runtime_status.name if inst.runtime_status else None,
            "custom_status": inst.custom_status,
            "created_time": inst.created_time.isoformat() if inst.created_time else None,
            "last_updated_time": inst.last_updated_time.isoformat() if inst.last_updated_time else None,
            "input": inst.input_ if hasattr(inst, "input_") else None,
        })

    # Sort by created_time descending (newest first)
    results.sort(key=lambda x: x.get("created_time") or "", reverse=True)

    return func.HttpResponse(
        body=json.dumps(results),
        status_code=200,
        mimetype="application/json",
    )
