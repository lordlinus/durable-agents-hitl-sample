"""Central configuration for the AI Incident Responder sample.

All configurable constants and environment variable lookups live here.
Override via environment variables or local.settings.json.
"""

import os

# =============================================================================
# Azure OpenAI (read automatically by AzureOpenAIChatClient via env vars)
#   AZURE_OPENAI_ENDPOINT
#   AZURE_OPENAI_CHAT_DEPLOYMENT_NAME
#   AZURE_OPENAI_API_KEY
# =============================================================================

# =============================================================================
# SignalR
# =============================================================================
SIGNALR_HUB_NAME = "incidenthub"
SIGNALR_CONNECTION_SETTING = "AzureSignalRConnectionString"

# =============================================================================
# Orchestration tunables
# =============================================================================
APPROVAL_TIMEOUT_HOURS = int(os.getenv("APPROVAL_TIMEOUT_HOURS", "72"))
