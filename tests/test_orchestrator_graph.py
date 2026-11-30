"""The LangGraph orchestrator: stage order, result shape, and the low-confidence feedback loop."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.agent.llm_client import LLMClient
from src.agent.message_bus import AgentMessage, MessageBus, MessageType
from src.agent.orchestrator import OrchestratorAgent

RESULT_TYPE = {
    "triage": MessageType.TRIAGE_RESULT,
    "diagnostics": MessageType.DIAGNOSTICS_RESULT,
    "rca": MessageType.RCA_RESULT,
    "remediation": MessageType.REMEDIATION_RESULT,
    "comms": MessageType.COMMS_RESULT,
}


def make_orchestrator(monkeypatch, tmp_path, rca_confidences, fail=()):
    """Orchestrator whose agents are replaced by scripted fakes on the bus."""
    monkeypatch.setenv("CHROMA_PATH", str(tmp_path / "chroma"))
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    bus = MessageBus()
    orch = OrchestratorAgent(bus=bus, llm_client=LLMClient())
    calls = []
    confidences = iter(rca_confidences)

    def fake(name):
        def handle(msg: AgentMessage):
            calls.append((name, msg.payload))
            if name in fail and sum(1 for c in calls if c[0] == name) > 1:
                return None
            payload = {
                "triage": {"severity": "P1", "symptoms": ["cpu"]},
                "diagnostics": {"error_patterns": ["e"], "readable_summary": "s",
                                "correlated_symptoms": ["latency"]},
                "rca": None,
                "remediation": {"recommended_action": "restart", "needs_approval": False},
                "comms": {"slack_sent": True, "jira_ticket_key": "KAN-1"},
            }[name]
            if name == "rca":
                payload = {"hypotheses": [{}],
                           "top_root_cause": {"root_cause": "x", "confidence": next(confidences, 0.9)}}
            return AgentMessage(type=RESULT_TYPE[name], sender=name, recipient="orchestrator",
                                incident_id=msg.incident_id, payload=payload)
        return handle

    for name in RESULT_TYPE:
        bus.register(name, fake(name))
    return orch, calls


def run(orch):
    return orch.process_incident({"cpu_percent": 95}, {"errors": 3}, "INC-1",
                                 {"incident_type": "cpu_spike"})


def test_confident_rca_runs_each_agent_once(monkeypatch, tmp_path):
    orch, calls = make_orchestrator(monkeypatch, tmp_path, [0.9])
    res = run(orch)
    assert [c[0] for c in calls] == ["triage", "diagnostics", "rca", "remediation", "comms"]
    assert res["severity"] == "P1" and res["top_recommendation"] == "restart"
    assert res["jira_ticket_key"] == "KAN-1" and res["slack_sent"] is True
    assert set(res["workflow_stages"]) == set(RESULT_TYPE)
    assert res["workflow_stages"]["rca"]["retried"] is False
    assert len(res["agent_conversation"]) == 10   # 5 requests + 5 responses


def test_low_confidence_reruns_diagnostics_and_rca_once(monkeypatch, tmp_path):
    orch, calls = make_orchestrator(monkeypatch, tmp_path, [0.1, 0.1])
    res = run(orch)
    assert [c[0] for c in calls] == ["triage", "diagnostics", "rca", "diagnostics", "rca",
                                     "remediation", "comms"]
    expanded = calls[3][1]["triage_report"]
    assert expanded["symptoms"] == ["cpu", "latency"] and expanded["log_features"] == {"errors": 3}
    assert calls[4][1]["triage_report"] is not None and calls[4][1]["triage_report"]["symptoms"] == ["cpu", "latency"]
    assert res["workflow_stages"]["rca"]["retried"] is True
    assert res["workflow_stages"]["rca"]["status"] == "complete"


def test_failed_expanded_diagnostics_skips_rca_rerun(monkeypatch, tmp_path):
    orch, calls = make_orchestrator(monkeypatch, tmp_path, [0.1], fail=("diagnostics",))
    res = run(orch)
    assert [c[0] for c in calls] == ["triage", "diagnostics", "rca", "diagnostics",
                                     "remediation", "comms"]
    assert res["workflow_stages"]["rca"]["retried"] is True
    assert res["summary"] == "s"   # first diagnostics result kept


def test_graph_is_built_lazily(monkeypatch, tmp_path):
    orch, _ = make_orchestrator(monkeypatch, tmp_path, [0.9])
    assert orch._graph is None
    run(orch)
    assert orch._graph is not None
