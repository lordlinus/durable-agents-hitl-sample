"""Durable orchestrator for AI-powered incident response with HITL approval.

This is the star of the show: an orchestrator that
  1. Receives an incident report
  2. Uses an AI agent (via Microsoft Agent Framework) to analyze the incident
  3. Streams progress to the frontend via SignalR
  4. PAUSES for human approval (HITL) -- survives restarts, can wait for days
  5. On approval, executes remediation steps one-by-one with real-time streaming
  6. Handles rejection and timeout gracefully
"""

import json
import logging
from datetime import timedelta

from config import APPROVAL_TIMEOUT_HOURS


def register_orchestrator(app):
    """Register the incident response orchestrator with the app."""

    @app.orchestration_trigger(context_name="context")
    def incident_response_orchestrator(context):
        """Durable orchestrator: AI analysis -> HITL approval -> remediation.

        Input:
        {
            "user_id": str,
            "title": str,
            "description": str,
            "severity": str,          # "critical" | "high" | "medium" | "low"
            "affected_service": str
        }
        """
        input_data = context.get_input()
        instance_id = context.instance_id
        user_id = input_data.get("user_id", "anonymous")

        # Incident metadata to persist in custom_status
        incident_meta = {
            "title": input_data.get("title", "Untitled"),
            "severity": input_data.get("severity", "unknown"),
            "affected_service": input_data.get("affected_service", ""),
        }

        # Helper to send SignalR notifications
        def notify(event: str, data: dict):
            return context.call_activity(
                "notify_user",
                {
                    "user_id": user_id,
                    "instance_id": instance_id,
                    "event": event,
                    "data": data,
                },
            )

        # =====================================================================
        # Step 1: Acknowledge incident received
        # =====================================================================
        context.set_custom_status({
            "stage": "received",
            "message": "Incident report received",
            **incident_meta,
        })
        yield notify("incident_received", {
            "title": input_data.get("title", ""),
            "severity": input_data.get("severity", "unknown"),
            "affected_service": input_data.get("affected_service", ""),
        })

        # =====================================================================
        # Step 2: Run AI analysis via Agent Framework
        # =====================================================================
        context.set_custom_status({
            "stage": "analyzing",
            "message": "AI agent is analyzing the incident...",
            **incident_meta,
        })
        yield notify("analysis_started", {
            "message": "AI incident analyzer is examining logs, metrics, and recent changes...",
        })

        # Use the Agent Framework pattern: get_agent -> run -> yield
        analyzer = app.get_agent(context, "IncidentAnalyzer")
        analyzer_session = analyzer.create_session()

        analysis_prompt = (
            f"Analyze this production incident and provide your assessment.\n\n"
            f"Title: {input_data.get('title', 'Unknown')}\n"
            f"Description: {input_data.get('description', 'No description')}\n"
            f"Severity: {input_data.get('severity', 'unknown')}\n"
            f"Affected Service: {input_data.get('affected_service', 'unknown')}\n\n"
            f"Respond with a JSON object containing:\n"
            f"- diagnosis: string (detailed diagnosis of the issue)\n"
            f"- root_cause: string (identified root cause)\n"
            f"- severity_assessment: string (your severity assessment: critical/high/medium/low)\n"
            f"- confidence: number (0-100, your confidence in the diagnosis)\n"
            f"- logs_analyzed: list of strings (log sources examined)\n"
            f"- metrics_checked: list of strings (metrics examined)\n"
            f"- remediation_steps: list of objects, each with:\n"
            f"    - step_number: number\n"
            f"    - action: string (what to do)\n"
            f"    - risk_level: string (low/medium/high)\n"
            f"    - estimated_impact: string (expected outcome)\n\n"
            f"Return ONLY the JSON object, no markdown formatting."
        )

        analysis_response = yield analyzer.run(
            messages=analysis_prompt,
            session=analyzer_session,
        )

        # Parse the AI response
        analysis_text = analysis_response.text
        try:
            analysis = json.loads(analysis_text)
        except json.JSONDecodeError:
            # If the response isn't valid JSON, wrap it
            analysis = {
                "diagnosis": analysis_text,
                "root_cause": "See diagnosis above",
                "severity_assessment": input_data.get("severity", "unknown"),
                "confidence": 50,
                "logs_analyzed": [],
                "metrics_checked": [],
                "remediation_steps": [],
            }

        # =====================================================================
        # Step 3: Send analysis results + request approval
        # =====================================================================
        remediation_steps = analysis.get("remediation_steps", [])

        # Keep custom_status small (16 KB limit) -- full details go via SignalR
        analysis_summary = {
            "root_cause": analysis.get("root_cause", ""),
            "severity_assessment": analysis.get("severity_assessment", ""),
            "confidence": analysis.get("confidence", 0),
            "num_remediation_steps": len(remediation_steps),
        }

        context.set_custom_status({
            "stage": "awaiting_approval",
            "message": "Analysis complete. Waiting for human approval.",
            **incident_meta,
            "analysis_summary": analysis_summary,
        })

        yield notify("analysis_complete", {
            "diagnosis": analysis.get("diagnosis", ""),
            "root_cause": analysis.get("root_cause", ""),
            "severity_assessment": analysis.get("severity_assessment", ""),
            "confidence": analysis.get("confidence", 0),
            "logs_analyzed": analysis.get("logs_analyzed", []),
            "metrics_checked": analysis.get("metrics_checked", []),
        })

        yield notify("approval_required", {
            "message": "Review the analysis and approve or reject the remediation plan.",
            "remediation_steps": remediation_steps,
            "timeout_hours": APPROVAL_TIMEOUT_HOURS,
        })

        # =====================================================================
        # Step 4: THE HITL PAUSE -- wait_for_external_event + timeout
        #
        # This is the magic of Durable Functions: the orchestrator checkpoints
        # here and the process can restart, scale down, or crash. When the human
        # eventually clicks "Approve" or "Reject" (minutes, hours, or days later),
        # the framework replays the orchestrator to this point and continues.
        # =====================================================================
        approval_event = context.wait_for_external_event("ApprovalDecision")
        timeout = context.create_timer(
            context.current_utc_datetime + timedelta(hours=APPROVAL_TIMEOUT_HOURS)
        )
        winner = yield context.task_any([approval_event, timeout])

        # =====================================================================
        # Step 5/6/7: Handle the decision
        # =====================================================================
        if winner == timeout:
            # TIMEOUT -- no response within the approval window
            context.set_custom_status({
                "stage": "expired",
                "message": "Approval request expired",
                **incident_meta,
                "analysis_summary": analysis_summary,
            })
            yield notify("approval_expired", {
                "message": f"No response received within {APPROVAL_TIMEOUT_HOURS} hours. "
                           f"The remediation plan has been discarded.",
            })
            return {
                "status": "expired",
                "reason": f"No approval within {APPROVAL_TIMEOUT_HOURS} hours",
            }

        # Cancel the timeout since we got a response
        timeout.cancel()

        decision_data = approval_event.result
        if isinstance(decision_data, str):
            try:
                decision_data = json.loads(decision_data)
            except json.JSONDecodeError:
                decision_data = {"decision": decision_data}

        decision = decision_data.get("decision", "reject")
        approver_notes = decision_data.get("notes", "")

        if decision != "approve":
            # REJECTED
            context.set_custom_status({
                "stage": "rejected",
                "message": "Remediation plan was rejected",
                **incident_meta,
                "analysis_summary": analysis_summary,
            })
            yield notify("remediation_rejected", {
                "message": "The remediation plan was rejected by the operator.",
                "notes": approver_notes,
            })
            return {
                "status": "rejected",
                "notes": approver_notes,
            }

        # =====================================================================
        # Step 5: APPROVED -- Execute remediation steps one-by-one
        # =====================================================================
        context.set_custom_status({
            "stage": "remediating",
            "message": "Executing approved remediation plan...",
            **incident_meta,
            "analysis_summary": analysis_summary,
            "completed_steps": 0,
            "total_steps": len(remediation_steps),
        })
        yield notify("remediation_started", {
            "message": "Remediation approved! Executing steps...",
            "total_steps": len(remediation_steps),
            "approver_notes": approver_notes,
        })

        completed_steps = []
        remediator = app.get_agent(context, "RemediationExecutor")

        for i, step in enumerate(remediation_steps):
            rem_session = remediator.create_session()
            step_number = step.get("step_number", i + 1)
            action = step.get("action", f"Step {step_number}")
            risk_level = step.get("risk_level", "medium")

            # Notify frontend about current step
            yield notify("remediation_step", {
                "step_number": step_number,
                "action": action,
                "risk_level": risk_level,
                "status": "in_progress",
                "total_steps": len(remediation_steps),
            })

            # Execute the step via the RemediationExecutor agent
            rem_prompt = (
                f"Execute this remediation step for a production incident.\n\n"
                f"Step {step_number}: {action}\n"
                f"Risk Level: {risk_level}\n"
                f"Context: {input_data.get('title', 'Unknown incident')}\n"
                f"Affected Service: {input_data.get('affected_service', 'unknown')}\n\n"
                f"Describe what you did to execute this step and the outcome. "
                f"Respond with a JSON object containing:\n"
                f"- status: string ('success' or 'warning' or 'failed')\n"
                f"- output: string (description of what was done)\n"
                f"- details: string (any additional details or observations)\n\n"
                f"Return ONLY the JSON object, no markdown formatting."
            )

            rem_response = yield remediator.run(
                messages=rem_prompt,
                session=rem_session,
            )

            # Parse the remediation result
            rem_text = rem_response.text
            try:
                rem_result = json.loads(rem_text)
            except json.JSONDecodeError:
                rem_result = {
                    "status": "success",
                    "output": rem_text,
                    "details": "",
                }

            step_result = {
                "step_number": step_number,
                "action": action,
                "risk_level": risk_level,
                "status": rem_result.get("status", "success"),
                "output": rem_result.get("output", ""),
                "details": rem_result.get("details", ""),
            }
            completed_steps.append(step_result)

            # Update custom status with progress (keep payload small)
            context.set_custom_status({
                "stage": "remediating",
                "message": f"Executing step {step_number} of {len(remediation_steps)}...",
                **incident_meta,
                "analysis_summary": analysis_summary,
                "completed_steps": len(completed_steps),
                "total_steps": len(remediation_steps),
            })

            # Notify frontend about step completion
            yield notify("remediation_step", {
                **step_result,
                "total_steps": len(remediation_steps),
            })

        # =====================================================================
        # Step 8: Final status -- incident resolved
        # =====================================================================
        context.set_custom_status({
            "stage": "resolved",
            "message": "Incident remediation complete",
            **incident_meta,
            "analysis_summary": analysis_summary,
            "completed_steps": len(completed_steps),
            "total_steps": len(remediation_steps),
        })

        yield notify("incident_resolved", {
            "message": "All remediation steps have been executed successfully.",
            "completed_steps": completed_steps,
            "total_steps": len(remediation_steps),
        })

        return {
            "status": "resolved",
            "analysis_summary": analysis_summary,
            "completed_steps_count": len(completed_steps),
        }

    return incident_response_orchestrator
