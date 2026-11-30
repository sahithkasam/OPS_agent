"""
Orchestrator Agent - Central coordinator for the multi-agent incident response pipeline.

The workflow is a LangGraph StateGraph:

    START -> triage -> diagnostics -> rca --(confident)--------------------> remediation -> comms -> END
                                       |                                       ^
                                       +--(confidence < 0.3, once)--> expand_diagnostics
                                                                         |  (ok)  -> rca
                                                                         |  (fail)-> remediation

Each node still talks to its agent through the MessageBus, so the agent
conversation log shown on the dashboard is unchanged.
"""

import threading
import time
from datetime import datetime
from typing import Annotated, Any, Dict, Optional, TypedDict

from .message_bus import MessageBus, AgentMessage, MessageType
from .llm_client import LLMClient
from .triage_agent import TriageAgent
from .diagnostics_agent import DiagnosticsAgent
from .rca_agent import RCAAgent
from .remediation_agent import RemediationAgent
from .comms_agent import CommunicationsAgent

LOW_CONFIDENCE = 0.3


def _merge(left: dict, right: dict) -> dict:
    """Reducer for workflow_stages: each node adds/overwrites its own stage."""
    return {**(left or {}), **(right or {})}


class PipelineState(TypedDict, total=False):
    # inputs
    incident_id: str
    metrics_snapshot: dict
    log_features: dict
    context: dict
    # per-agent outputs
    triage: dict
    diagnostics: dict
    rca: dict
    rca_triage: dict          # triage report handed to RCA (expanded on retry)
    remediation: dict
    comms: dict
    # feedback-loop bookkeeping
    retried: bool             # expand_diagnostics has run
    rerun_rca: bool           # expanded diagnostics succeeded, so RCA runs again
    rca_started: float
    workflow_stages: Annotated[Dict[str, Any], _merge]


class OrchestratorAgent:
    """
    Central coordinator. Runs the incident analysis workflow as a LangGraph
    graph: Triage -> Diagnostics -> RCA -> Remediation -> Communications, with
    a feedback loop that re-runs diagnostics and RCA once when RCA confidence
    is below 0.3. Returns the same dict shape the engine and dashboard expect.
    """

    def __init__(self, bus: MessageBus,
                 slack_notifier=None, jira_connector=None,
                 llm_client: Optional[LLMClient] = None):
        self.bus = bus
        self.llm = llm_client or LLMClient()
        self._logs = []
        self._graph = None              # compiled on first use: importing langgraph takes ~2s
        self._graph_lock = threading.Lock()

        # Initialize all specialized agents
        self.triage = TriageAgent("triage", bus, llm_client=self.llm)
        self.diagnostics = DiagnosticsAgent("diagnostics", bus, llm_client=self.llm)
        self.rca = RCAAgent("rca", bus, llm_client=self.llm)
        self.remediation = RemediationAgent("remediation", bus, llm_client=self.llm)
        self.comms = CommunicationsAgent("comms", bus,
                                          slack_notifier=slack_notifier,
                                          jira_connector=jira_connector)

        self.log("Multi-agent system initialized with 5 agents")
        self.log(f"LLM Mode: {'Active (' + self.llm.model + ')' if self.llm.is_active else 'Mock (rule-based)'}")

    def log(self, msg: str):
        timestamp = datetime.now().strftime("%H:%M:%S")
        entry = f"[{timestamp}] [orchestrator] {msg}"
        print(entry)
        self._logs.append(entry)
        if len(self._logs) > 100:
            self._logs.pop(0)

    # ------------------------------------------------------------------
    # Graph
    # ------------------------------------------------------------------
    @property
    def graph(self):
        """The compiled LangGraph workflow (built on first access)."""
        if self._graph is None:
            with self._graph_lock:
                if self._graph is None:
                    self._graph = self._build_graph()
        return self._graph

    def _build_graph(self):
        from langgraph.graph import StateGraph, START, END

        g = StateGraph(PipelineState)
        g.add_node("triage", self._triage_node)
        g.add_node("diagnostics", self._diagnostics_node)
        g.add_node("rca", self._rca_node)
        g.add_node("expand_diagnostics", self._expand_diagnostics_node)
        g.add_node("remediation", self._remediation_node)
        g.add_node("comms", self._comms_node)

        g.add_edge(START, "triage")
        g.add_edge("triage", "diagnostics")
        g.add_edge("diagnostics", "rca")
        g.add_conditional_edges("rca", self._route_after_rca,
                                ["expand_diagnostics", "remediation"])
        g.add_conditional_edges("expand_diagnostics", self._route_after_expand,
                                ["rca", "remediation"])
        g.add_edge("remediation", "comms")
        g.add_edge("comms", END)
        return g.compile()

    def _send(self, state: PipelineState, msg_type: MessageType,
              recipient: str, payload: dict) -> Optional[AgentMessage]:
        return self.bus.send(AgentMessage(
            type=msg_type, sender="orchestrator", recipient=recipient,
            incident_id=state["incident_id"], payload=payload,
        ))

    @staticmethod
    def _ms_since(start: float) -> float:
        return round((time.time() - start) * 1000, 1)

    # ---- nodes ----
    def _triage_node(self, state: PipelineState) -> dict:
        start = time.time()
        self.log("[Phase 1/5] Triage Agent - Classifying severity...")
        result = self._send(state, MessageType.TRIAGE_REQUEST, "triage", {
            'metrics_snapshot': state["metrics_snapshot"],
            'log_features': state["log_features"],
            'severity_hint': state["context"].get('severity_hint'),
        })
        p = result.payload if result else {}
        return {"triage": p, "rca_triage": p, "workflow_stages": {"triage": {
            'status': 'complete' if result else 'error',
            'duration_ms': self._ms_since(start),
            'output_summary': f"Severity: {p.get('severity', '?')}, "
                              f"Symptoms: {len(p.get('symptoms', []))}",
        }}}

    def _diagnostics_node(self, state: PipelineState) -> dict:
        start = time.time()
        self.log("[Phase 2/5] Diagnostics Agent - Analyzing patterns...")
        result = self._send(state, MessageType.DIAGNOSTICS_REQUEST, "diagnostics",
                            {'triage_report': state["triage"]})
        p = result.payload if result else {}
        return {"diagnostics": p, "workflow_stages": {"diagnostics": {
            'status': 'complete' if result else 'error',
            'duration_ms': self._ms_since(start),
            'output_summary': f"Patterns: {len(p.get('error_patterns', []))}, "
                              f"Services: {p.get('affected_services', [])}",
        }}}

    def _rca_node(self, state: PipelineState) -> dict:
        rerun = state.get("rerun_rca", False)
        start = state["rca_started"] if rerun else time.time()
        if not rerun:
            self.log("[Phase 3/5] RCA Agent - Searching knowledge base...")
        result = self._send(state, MessageType.RCA_REQUEST, "rca", {
            'diagnostic_report': state["diagnostics"],
            'triage_report': state["rca_triage"],
            'incident_type': state["context"].get('incident_type'),
        })
        if rerun:
            # Keep the first run's answer and status if the re-run fails.
            p = result.payload if result else state.get("rca", {})
            status = state["workflow_stages"]["rca"]["status"]
            if result:
                self.log("[Feedback] RCA re-run complete with expanded context")
        else:
            p = result.payload if result else {}
            status = 'complete' if result else 'error'
        return {"rca": p, "rca_started": start,
                "workflow_stages": {"rca": self._rca_stage(p, status, start, rerun)}}

    def _rca_stage(self, rca: dict, status: str, start: float, retried: bool) -> dict:
        return {
            'status': status,
            'duration_ms': self._ms_since(start),
            'retried': retried,
            'output_summary': f"Hypotheses: {len(rca.get('hypotheses', []))}, "
                              f"Top confidence: {(rca.get('top_root_cause') or {}).get('confidence', 0):.2f}",
        }

    def _expand_diagnostics_node(self, state: PipelineState) -> dict:
        self.log(f"[Feedback] Low RCA confidence (<{LOW_CONFIDENCE}). Requesting expanded diagnostics...")
        triage, diag = state["triage"], state["diagnostics"]
        expanded = dict(triage)
        expanded['log_features'] = state["log_features"]
        expanded['symptoms'] = triage.get('symptoms', []) + diag.get('correlated_symptoms', [])

        result = self._send(state, MessageType.DIAGNOSTICS_REQUEST, "diagnostics",
                            {'triage_report': expanded})
        if result:
            return {"retried": True, "rerun_rca": True,
                    "diagnostics": result.payload, "rca_triage": expanded}
        # Expanded diagnostics failed: skip the RCA re-run but record the attempt.
        stage = self._rca_stage(state["rca"], state["workflow_stages"]["rca"]["status"],
                                state["rca_started"], True)
        return {"retried": True, "rerun_rca": False, "workflow_stages": {"rca": stage}}

    def _remediation_node(self, state: PipelineState) -> dict:
        start = time.time()
        self.log("[Phase 4/5] Remediation Agent - Checking safety & selecting action...")
        result = self._send(state, MessageType.REMEDIATION_REQUEST, "remediation", {
            'rca_report': state["rca"],
            'triage_report': state["triage"],
            'incident_type': state["context"].get('incident_type', 'unknown'),
        })
        p = result.payload if result else {}
        return {"remediation": p, "workflow_stages": {"remediation": {
            'status': 'complete' if result else 'error',
            'duration_ms': self._ms_since(start),
            'output_summary': f"Action: {p.get('recommended_action', '?')}, "
                              f"Safety: {p.get('safety_status', '?')}",
        }}}

    def _comms_node(self, state: PipelineState) -> dict:
        start = time.time()
        self.log("[Phase 5/5] Communications Agent - Sending notifications...")
        ctx = state["context"]
        result = self._send(state, MessageType.COMMS_REQUEST, "comms", {
            'summary': state["diagnostics"].get('readable_summary', 'No details.'),
            'severity': state["triage"].get('severity', 'P2'),
            'top_recommendation': state["remediation"].get('recommended_action', 'Escalate'),
            'top_hypothesis': state["rca"].get('top_root_cause') or {},
            'already_slack_sent': ctx.get('slack_sent', False),
            'existing_jira_key': ctx.get('jira_ticket_key', None),
            'incident_type': ctx.get('incident_type', 'unknown'),
        })
        p = result.payload if result else {}
        return {"comms": p, "workflow_stages": {"comms": {
            'status': 'complete' if result else 'error',
            'duration_ms': self._ms_since(start),
            'output_summary': f"Slack: {'✓' if p.get('slack_sent') else '✗'}, "
                              f"Jira: {p.get('jira_ticket_key', 'N/A')}",
        }}}

    # ---- routing ----
    @staticmethod
    def _route_after_rca(state: PipelineState) -> str:
        top = state.get("rca", {}).get('top_root_cause') or {}
        if (not state.get("retried") and state.get("diagnostics")
                and top.get('confidence', 0) < LOW_CONFIDENCE):
            return "expand_diagnostics"
        return "remediation"

    @staticmethod
    def _route_after_expand(state: PipelineState) -> str:
        return "rca" if state.get("rerun_rca") else "remediation"

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    def process_incident(self, metrics_snapshot: dict, log_features: dict,
                         incident_id: str, context: Optional[Dict] = None) -> dict:
        """
        Runs the full multi-agent graph synchronously.

        Args:
            metrics_snapshot: Current system metrics
            log_features: Extracted log features from ObservationWindow
            incident_id: The incident being analyzed
            context: Optional dict with {slack_sent, jira_ticket_key, incident_type}

        Returns:
            Dict compatible with the legacy analyze_incident() output shape,
            plus additional multi-agent fields.
        """
        graph = self.graph  # build before timing so the first run isn't charged for the import
        pipeline_start = time.time()

        self.log(f"=== Starting Multi-Agent Pipeline for Incident {incident_id} ===")

        # Clear any previous conversation for this incident (re-analysis)
        self.bus.clear_conversation(incident_id)

        final = graph.invoke({
            "incident_id": incident_id,
            "metrics_snapshot": metrics_snapshot,
            "log_features": log_features,
            "context": context or {},
            "retried": False,
            "rerun_rca": False,
            "workflow_stages": {},
        })

        triage_payload = final.get("triage", {})
        diag_payload = final.get("diagnostics", {})
        rca_payload = final.get("rca", {})
        rem_payload = final.get("remediation", {})
        comms_payload = final.get("comms", {})
        workflow_stages = final.get("workflow_stages", {})

        total_time = self._ms_since(pipeline_start)
        self.log(f"=== Pipeline Complete ({total_time}ms) ===")

        # Build agent conversation for dashboard
        conversation = self._build_conversation_log(incident_id)

        return {
            # Legacy-compatible fields (same as old RCAAgent.analyze_incident)
            "incident_id": incident_id,
            "hypotheses": rca_payload.get('hypotheses', []),
            "top_recommendation": rem_payload.get('recommended_action', 'Escalate to L3'),
            "severity": triage_payload.get('severity', 'P2'),
            "needs_approval": rem_payload.get('needs_approval', True),
            "summary": diag_payload.get('readable_summary', 'No details.'),
            "evidence": diag_payload.get('query_context', ''),

            # Multi-agent fields
            "jira_ticket_key": comms_payload.get('jira_ticket_key'),
            "slack_sent": comms_payload.get('slack_sent', False),
            "workflow_stages": workflow_stages,
            "agent_conversation": conversation,
            "pipeline_duration_ms": total_time,

            # Per-agent reports (for detailed dashboard)
            "triage_report": triage_payload,
            "diagnostic_report": diag_payload,
            "rca_report": rca_payload,
            "remediation_plan": rem_payload,
            "comms_report": comms_payload,

            # LLM metadata
            "llm_active": self.llm.is_active if self.llm else False,
        }

    def _build_conversation_log(self, incident_id: str) -> list:
        """Build a serializable conversation log for the dashboard."""
        messages = self.bus.get_conversation(incident_id)
        conversation = []
        for msg in messages:
            conversation.append({
                'id': msg.id,
                'type': msg.type.value,
                'sender': msg.sender,
                'recipient': msg.recipient,
                'timestamp': msg.timestamp,
                'duration_ms': msg.duration_ms,
                'payload_keys': list(msg.payload.keys()) if msg.payload else [],
                'payload_summary': self._summarize_payload(msg)
            })
        return conversation

    def _summarize_payload(self, msg: AgentMessage) -> str:
        """Create a one-line summary of a message's payload."""
        p = msg.payload
        if msg.type == MessageType.TRIAGE_RESULT:
            return f"Severity={p.get('severity')}, {len(p.get('symptoms',[]))} symptoms, urgency={p.get('urgency_score',0):.2f}"
        elif msg.type == MessageType.DIAGNOSTICS_RESULT:
            return f"{len(p.get('error_patterns',[]))} patterns, services={p.get('affected_services',[])}"
        elif msg.type == MessageType.RCA_RESULT:
            top = p.get('top_root_cause') or {}
            return f"{len(p.get('hypotheses',[]))} hypotheses, top={top.get('root_cause','?')[:50]}"
        elif msg.type == MessageType.REMEDIATION_RESULT:
            return f"Action='{p.get('recommended_action')}', safety={p.get('safety_status')}"
        elif msg.type == MessageType.COMMS_RESULT:
            return f"Slack={'✓' if p.get('slack_sent') else '✗'}, Jira={p.get('jira_ticket_key','N/A')}"
        else:
            return f"{len(p)} fields"

    def get_agent_stats(self) -> dict:
        """Get performance stats for all agents."""
        return {
            "triage": self.triage.get_stats(),
            "diagnostics": self.diagnostics.get_stats(),
            "rca": self.rca.get_stats(),
            "remediation": self.remediation.get_stats(),
            "comms": self.comms.get_stats(),
            "bus": self.bus.get_stats(),
            "llm": self.llm.get_stats() if self.llm else {}
        }

    def get_all_logs(self) -> list:
        """Get logs from all agents combined."""
        all_logs = list(self._logs)
        for agent in [self.triage, self.diagnostics, self.rca,
                      self.remediation, self.comms]:
            all_logs.extend(agent._logs)
        all_logs.sort()
        return all_logs[-50:]
