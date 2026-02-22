# AI Incident Responder

A sample project demonstrating **Azure Durable Functions** with **Human-in-the-Loop (HITL)** and **SignalR real-time streaming**, built on the **Microsoft Agent Framework**.

An AI agent analyzes a production incident, streams progress to the browser in real time, then **pauses for human approval** before executing remediation. The operator can close their browser, walk away for hours or days, and the orchestration **resumes exactly where it left off** when they come back.

## Architecture

```
Browser (SignalR)        Azure Functions            Azure OpenAI
       |                       |                        |
       |-- POST /incident ---> |                        |
       |                       |-- start orchestrator   |
       |<-- incident_received--|                        |
       |<-- analysis_started --|                        |
       |                       |-- IncidentAnalyzer --->|
       |                       |<-- diagnosis ----------|
       |<-- analysis_complete--|                        |
       |<-- approval_required--|                        |
       |                       |                        |
       |   (HITL PAUSE -- can last minutes, hours, or days)
       |   (orchestrator checkpoints and goes dormant)
       |                       |                        |
       |-- POST /decide -----> |                        |
       |                       |-- raise_event          |
       |<-- remediation_started|                        |
       |                       |-- RemediationExecutor->|
       |<-- remediation_step --|<-- step result --------|
       |<-- incident_resolved--|                        |
```

### Key Components

| Component | Technology | Purpose |
|-----------|-----------|---------|
| `IncidentAnalyzer` agent | Agent Framework + Azure OpenAI | Analyzes incidents, proposes remediation |
| `RemediationExecutor` agent | Agent Framework + Azure OpenAI | Executes individual remediation steps |
| Durable orchestrator | Azure Durable Functions | Manages the full workflow with HITL pause |
| SignalR activities | Azure SignalR Service | Real-time event streaming to frontend |
| Frontend | Single HTML file | Live progress, approval UI, session restore |

## Prerequisites

- Python 3.10+
- [Azure Functions Core Tools](https://learn.microsoft.com/azure/azure-functions/functions-run-local) v4+
- [Azure SignalR Service](https://learn.microsoft.com/azure/azure-signalr/) (Serverless mode)
- [Azure OpenAI](https://learn.microsoft.com/azure/ai-services/openai/) with a deployed model (e.g., `gpt-4o`)
- [Durable Task Scheduler](https://learn.microsoft.com/azure/azure-functions/durable/durable-functions-scheduler) or Azurite for local storage

## Quick Start

1. **Clone and install dependencies:**

   ```bash
   cd durable-agents-hitl-sample
   python -m venv .venv
   source .venv/bin/activate   # or .venv\Scripts\activate on Windows
   pip install -r requirements.txt
   ```

2. **Configure environment:**

   ```bash
   cp local.settings.json.template local.settings.json
   ```

   Edit `local.settings.json` with your values:
   - `AZURE_OPENAI_ENDPOINT` -- your Azure OpenAI endpoint
   - `AZURE_OPENAI_CHAT_DEPLOYMENT_NAME` -- your deployment name (e.g., `gpt-4o`)
   - `AZURE_OPENAI_API_KEY` -- your API key
   - `AzureSignalRConnectionString` -- your SignalR connection string

3. **Start the Durable Task Scheduler (if using local scheduler):**

   ```bash
   # Option A: Use the Durable Task Scheduler emulator
   docker run -p 8080:8080 mcr.microsoft.com/durable-task/scheduler:latest

   # Option B: Use Azurite for Azure Storage-based backend
   azurite --silent
   ```

4. **Run the function app:**

   ```bash
   func start
   ```

5. **Open the UI:**

   Navigate to [http://localhost:7071/api/index](http://localhost:7071/api/index)

## How It Works

### The Orchestrator Flow

1. **Incident Received** -- Operator submits an incident report via the UI (or an event-driven trigger fires automatically -- see below)
2. **AI Analysis** -- The `IncidentAnalyzer` agent examines the incident and produces a diagnosis with a remediation plan
3. **HITL Pause** -- The orchestrator calls `wait_for_external_event("ApprovalDecision")` and checkpoints. The process can restart, scale down, or crash -- the state is preserved.
4. **Human Decision** -- The operator reviews the analysis and clicks Approve or Reject. This calls `raise_event` via the HTTP API, which wakes up the orchestrator.
5. **Remediation** -- If approved, the `RemediationExecutor` agent executes each step one-by-one, streaming progress via SignalR.
6. **Resolution** -- Final status is reported to the frontend.

### Event-Driven Triggers

The sample uses an HTTP endpoint to start orchestrations, but the orchestrator is decoupled from its trigger. In production, you can auto-start incident response from:

- **Azure Monitor / Alert Rules** -- Action Groups invoke a Function when an alert fires (latency spike, error rate threshold, health check failure)
- **Event Grid** -- React to Azure resource events, Defender for Cloud security alerts, or custom app events
- **Service Bus / Event Hubs** -- Integrate with existing observability pipelines (Datadog, Grafana, custom systems)

See the [companion blog post](blog/post.md) for code examples of each trigger type.

### How Durable Replay Works

Think of the orchestrator like a **bookmark in a book**. When the orchestrator reaches `wait_for_external_event`, it saves its position (the bookmark) and goes dormant. The Azure Functions runtime can release all resources.

When the external event arrives (even days later), the framework:
1. Reads the execution history from storage
2. **Replays** the orchestrator function from the beginning
3. For completed activities, it returns the cached results (no re-execution)
4. When it reaches the `wait_for_external_event` call, the event is already available
5. Execution continues from exactly where it left off

This is why the orchestrator code must be **deterministic** -- no random numbers, no `datetime.now()`, no direct I/O. All side effects happen in **activities**.

## API Reference

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/index` | GET | Serve the frontend UI |
| `/api/negotiate` | POST | SignalR connection handshake |
| `/api/incident/report` | POST | Start a new incident response |
| `/api/incident/{id}/decide` | POST | Submit approval decision (approve/reject) |
| `/api/incident/{id}/status` | GET | Poll orchestration status |
| `/api/agents/IncidentAnalyzer/run` | POST | Direct agent endpoint (auto-created by Agent Framework) |
| `/api/agents/RemediationExecutor/run` | POST | Direct agent endpoint (auto-created by Agent Framework) |

## Project Structure

```
function_app.py                  # App entry point, agents, HTTP endpoints
config.py                        # Configuration constants
orchestrators/
  incident_response.py           # Durable orchestrator with HITL
activities/
  signalr.py                     # SignalR notification activity
content/
  index.html                     # Frontend UI
host.json                        # Azure Functions host config
requirements.txt                 # Python dependencies
local.settings.json.template     # Environment variable template
blog/
  post.md                        # Companion blog post
```

## Tips & Gotchas

### 16 KB Payload Limit

Durable Functions enforces a **16 KB limit** on JSON-serialized payloads for `custom_status`, return values, and activity inputs/outputs. AI agents tend to produce verbose responses, so it's easy to exceed this.

The orchestrator in this sample keeps only **summary data** in `custom_status` (root cause, severity, confidence, step counts) and sends full details to the browser via **SignalR notifications**, which have no size limit.

For production use, persist full incident data to **Azure Table Storage** or **Blob Storage** using the `instance_id` as the key. See the [blog post](blog/post.md) for a complete Table Storage activity example.

### Deterministic Orchestrator Code

Orchestrator functions are replayed on resume. Never use non-deterministic operations directly:

| Don't use | Use instead |
|-----------|-------------|
| `datetime.now()` | `context.current_utc_datetime` |
| `random()` | `context.new_uuid()` |
| Direct HTTP calls | Activities |
| File I/O | Activities |

## Built With

- [Microsoft Agent Framework](https://github.com/microsoft/agent-framework) -- Agent abstraction + durable execution
- [Azure Durable Functions](https://learn.microsoft.com/azure/azure-functions/durable/) -- Stateful orchestration with HITL
- [Azure SignalR Service](https://learn.microsoft.com/azure/azure-signalr/) -- Real-time event streaming
- [Azure OpenAI](https://learn.microsoft.com/azure/ai-services/openai/) -- AI-powered incident analysis

## References

- [Azure Functions Python Developer Guide](https://learn.microsoft.com/en-us/azure/azure-functions/functions-reference-python) -- Getting started with Python on Azure Functions
- [Agent Framework -- Azure Functions hosting sample](https://github.com/microsoft/agent-framework/tree/main/python/samples/04-hosting/azure_functions) -- Running agents inside Azure Functions
- [Agent Framework -- Durable Task hosting sample](https://github.com/microsoft/agent-framework/tree/main/python/samples/04-hosting/durabletask) -- Running agents with durable orchestration
