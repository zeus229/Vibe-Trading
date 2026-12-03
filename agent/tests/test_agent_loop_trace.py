"""AgentRuntime trace integration tests for PR #206 rebase."""

from __future__ import annotations

from src.product.tool_policy import ToolPolicy
from src.config.accessor import get_env_config

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

import src.agent.runtime as loop_mod
from src.product.context import ContextBuilder
from src.agent.runtime import AgentRuntime
from src.agent.tools import BaseTool, ToolRegistry
from tests.recording_helpers import recorder_at, records_at, run_recorded_tool


class _Tool:
    is_readonly = False
    repeatable = True


class _SecretRegistry:
    """Minimal registry returning a JSON result with sensitive fields."""

    def __init__(self) -> None:
        self.policy = ToolPolicy.from_config(get_env_config())

    _tools: dict[str, Any] = {}

    def get(self, tool_name: str) -> _Tool:
        return _Tool()

    def execute(self, tool_name: str, args: dict[str, Any]) -> str:
        del tool_name, args
        return json.dumps(
            {
                "status": "ok",
                "symbol": "AAPL",
                "authorization": "Bearer secret-token",
                "nested": {"api_key": "secret-key"},
            }
        )

    def check_policy(self, name, arguments):
        return self.policy(name, arguments)


def test_tool_call_trace_redacts_args_and_structured_results(tmp_path: Path) -> None:
    """Persistent trace entries should not store raw credentials/account fields."""
    agent = AgentRuntime(
        registry=_SecretRegistry(),  # type: ignore[arg-type]
        llm=SimpleNamespace(),
        max_iterations=1,
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    agent.memory.run_dir = str(run_dir)
    trace = recorder_at(run_dir)
    messages: list[dict[str, Any]] = []
    tc = SimpleNamespace(
        id="tc_secret",
        name="secret_tool",
        arguments={
            "symbol": "AAPL",
            "api_key": "raw-secret",
            "nested": {"authorization": "Bearer raw-secret"},
        },
    )

    run_recorded_tool(agent, tc, ContextBuilder, messages, trace, 1)
    trace.close()

    entries = records_at(run_dir)
    tool_call = next(entry for entry in entries if entry["type"] == "tool_call")
    assert tool_call["args"]["symbol"] == "AAPL"
    assert tool_call["args"]["api_key"] == "[redacted]"
    assert tool_call["args"]["nested"]["authorization"] == "[redacted]"

    tool_result = next(entry for entry in entries if entry["type"] == "tool_result")
    assert "secret-token" not in json.dumps(tool_result)
    assert "secret-key" not in json.dumps(tool_result)
    result_payload = json.loads(tool_result["result"])
    assert result_payload["authorization"] == "[redacted]"
    assert result_payload["nested"]["api_key"] == "[redacted]"
    assert "secret-token" not in messages[0]["content"]
    assert json.loads(messages[0]["content"])["symbol"] == "AAPL"


class _LongAnswerResponse:
    content = "final answer " * 10
    tool_calls: list[Any] = []
    reasoning_content: str | None = None
    has_tool_calls = False
    usage_metadata: dict[str, int] | None = None


class _LongAnswerLLM:
    def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[Any] | None = None,
        on_text_chunk: Callable[[str], None] | None = None,
        on_reasoning_chunk: Callable[[str], None] | None = None,
        timeout: int | None = None,
        idle_timeout_s: float | None = None,
        should_cancel: Callable[[], bool] | None = None,
        on_waiting_chunk=None,
    ) -> _LongAnswerResponse:
        del messages, tools, on_reasoning_chunk
        if on_text_chunk:
            on_text_chunk("final answer ")
        return _LongAnswerResponse()

    def chat(self, messages: list[dict[str, Any]], **_: Any) -> _LongAnswerResponse:
        del messages
        return _LongAnswerResponse()


def test_session_trace_uses_session_dir_and_round_trips_long_answer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Session runs aggregate trace.jsonl under sessions/<id> without truncation."""
    monkeypatch.setattr(loop_mod, "SESSIONS_DIR", tmp_path / "sessions")
    agent = AgentRuntime(
        registry=_SecretRegistry(),  # type: ignore[arg-type]
        llm=_LongAnswerLLM(),
        max_iterations=1,
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    agent.memory.run_dir = str(run_dir)

    result = agent.run(user_message="hello from session", session_id="sid123")

    assert result["status"] == "success"
    trace_dir = tmp_path / "sessions" / "sid123"
    assert (trace_dir / "thread.jsonl").exists()
    assert not list(tmp_path.rglob("trace.jsonl"))
    assert not list(tmp_path.rglob("trace-blobs"))
    records = records_at(trace_dir)
    answer = next(entry for entry in records if entry["type"] == "answer")
    start = next(entry for entry in records if entry["type"] == "start")
    assert answer["content"] == result["content"]
    assert start["prompt"] == "hello from session"


class _CaptureTool(BaseTool):
    """Test tool that records the exact kwargs received by ToolRegistry.execute."""

    description = "capture tool"
    parameters: dict = {"type": "object", "properties": {}}
    is_readonly = False
    repeatable = True

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[dict[str, Any]] = []

    def execute(self, **kwargs: Any) -> str:
        self.calls.append(dict(kwargs))
        return json.dumps({"status": "ok", "tool": self.name})


def test_goal_evidence_runtime_injects_observed_calls_without_trace_pollution(tmp_path: Path) -> None:
    """AgentRuntime injects host-only provenance candidates into add_goal_evidence."""
    market = _CaptureTool("market_data")
    goal_start = _CaptureTool("start_research_goal")
    add = _CaptureTool("add_goal_evidence")
    registry = ToolRegistry(policy=ToolPolicy.from_config(get_env_config()))
    registry.register(market)
    registry.register(goal_start)
    registry.register(add)
    agent = AgentRuntime(registry=registry, llm=SimpleNamespace(), max_iterations=3)

    run_dir = tmp_path / "run-provenance"
    run_dir.mkdir()
    agent.memory.run_dir = str(run_dir)
    trace = recorder_at(run_dir)
    messages: list[dict[str, Any]] = []

    market_tc = SimpleNamespace(id="call_market", name="market_data", arguments={"period": "mtd"})
    goal_tc = SimpleNamespace(id="call_goal", name="start_research_goal", arguments={"objective": "x"})
    add_args = {"text": "metric", "provenance_kind": "single_tool", "tool_call_id": "call_market"}
    add_tc = SimpleNamespace(id="call_add", name="add_goal_evidence", arguments=dict(add_args))

    run_recorded_tool(agent, market_tc, ContextBuilder, messages, trace, 1)
    run_recorded_tool(agent, goal_tc, ContextBuilder, messages, trace, 2)
    before_key = agent.replay._identical_call_key("add_goal_evidence", add_tc.arguments)
    run_recorded_tool(agent, add_tc, ContextBuilder, messages, trace, 3)
    after_key = agent.replay._identical_call_key("add_goal_evidence", add_tc.arguments)
    trace.close()

    assert add.calls == [
        {
            **add_args,
            "run_dir": str(run_dir),
            "_runtime_observed_tool_calls": [
                {"call_id": "call_market", "tool": "market_data", "status": "ok"}
            ],
        }
    ]
    assert add_tc.arguments == add_args
    assert before_key == after_key

    entries = records_at(run_dir)
    add_trace = next(
        entry
        for entry in entries
        if entry.get("type") == "tool_call" and entry.get("call_id") == "call_add"
    )
    assert "_runtime_observed_tool_calls" not in add_trace["args"]
    assert add_trace["args"]["tool_call_id"] == "call_market"


class _ErrorCaptureTool(_CaptureTool):
    """Capture tool that returns a structured error result."""

    def execute(self, **kwargs: Any) -> str:
        self.calls.append(dict(kwargs))
        return json.dumps({"status": "error", "error": "insufficient history"})


def test_goal_evidence_runtime_includes_executed_error_calls(tmp_path: Path) -> None:
    """Negative findings keep provenance to the tool call that returned the error."""
    risk = _ErrorCaptureTool("risk_xray")
    add = _CaptureTool("add_goal_evidence")
    registry = ToolRegistry(policy=ToolPolicy.from_config(get_env_config()))
    registry.register(risk)
    registry.register(add)
    agent = AgentRuntime(registry=registry, llm=SimpleNamespace(), max_iterations=2)

    run_dir = tmp_path / "run-error-provenance"
    run_dir.mkdir()
    agent.memory.run_dir = str(run_dir)
    trace = recorder_at(run_dir)
    messages: list[dict[str, Any]] = []

    risk_tc = SimpleNamespace(id="call_risk_error", name="risk_xray", arguments={"scope": "CEDEARS"})
    add_tc = SimpleNamespace(
        id="call_add_error",
        name="add_goal_evidence",
        arguments={
            "text": "Risk X-Ray unavailable because history is insufficient.",
            "provenance_kind": "single_tool",
            "tool_call_id": "call_risk_error",
        },
    )

    run_recorded_tool(agent, risk_tc, ContextBuilder, messages, trace, 1)
    run_recorded_tool(agent, add_tc, ContextBuilder, messages, trace, 2)
    trace.close()

    assert add.calls[0]["_runtime_observed_tool_calls"] == [
        {"call_id": "call_risk_error", "tool": "risk_xray", "status": "error"}
    ]


def test_refused_calls_are_not_provenance(tmp_path: Path) -> None:
    """A call the policy refused never reached its tool, so it proves nothing."""
    registry = ToolRegistry(policy=ToolPolicy.from_config(get_env_config()))
    registry.register(_CaptureTool("market_data"))
    registry.check_policy = lambda name, args: (False, "denied", args)
    agent = AgentRuntime(registry=registry, llm=SimpleNamespace(), max_iterations=2)
    agent.memory.run_dir = str(tmp_path)
    trace = recorder_at(tmp_path / "thread")
    call = SimpleNamespace(id="call_denied", name="market_data", arguments={})
    run_recorded_tool(agent, call, ContextBuilder, [], trace, 1)
    assert agent.replay.observed_tool_calls == {}
