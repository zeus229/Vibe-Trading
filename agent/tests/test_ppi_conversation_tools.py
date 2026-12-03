"""Focused isolation and calculation contracts for Asistente Casa PPI research."""
from __future__ import annotations

import hashlib
from src.product.tool_policy import ToolPolicy
from src.config.accessor import get_env_config
import json
import asyncio
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.session.thread import ThreadLog
from src.config.schema import AgentConfig, MCPServerConfig
from src.tools.ppi_conversation_scope import (
    allow_ppi_conversation_tools,
    scope_asistente_casa_agent_config,
)
from src.tools.ppi_indicators_tool import CalculatePPIIndicatorsTool

_MCP = "mcp_asistente_casa_consultar_mercado_ppi_instrumento"


def _config(allowed=None):
    return AgentConfig(mcp_servers={
        "asistente-casa": MCPServerConfig(
            type="streamableHttp",
            url="https://example.test/mcp",
            enabled_tools=allowed or [
                "consultar_performance_cartera_scope",
                "consultar_attribution_cartera_scope",
            ],
        )
    })


def test_only_authenticated_conversation_gets_ppi_reads():
    assert allow_ppi_conversation_tools(SimpleNamespace(owner=object(), title="mi cartera"))
    assert not allow_ppi_conversation_tools(SimpleNamespace(owner=None, title="mi cartera"))
    assert not allow_ppi_conversation_tools(SimpleNamespace(owner=object(), title="scheduled-research:123"))
    assert not allow_ppi_conversation_tools(None)


def test_scoped_tools_do_not_mutate_operator_config():
    original = _config()
    conversation = scope_asistente_casa_agent_config(original, conversational=True)
    scheduled = scope_asistente_casa_agent_config(original, conversational=False)
    enabled = conversation.mcp_servers["asistente-casa"].enabled_tools
    assert "consultar_cartera_actual" in enabled
    assert "consultar_mercado_ppi_instrumento" in enabled
    assert "consultar_performance_cartera_scope" in enabled
    assert scheduled.mcp_servers["asistente-casa"].enabled_tools == original.mcp_servers["asistente-casa"].enabled_tools
    assert len(original.mcp_servers["asistente-casa"].enabled_tools) == 2


def test_scheduled_fail_closed_even_if_global_allowlist_expanded():
    config = _config(["consultar_performance_cartera_scope", "consultar_cartera_actual",
                      "consultar_mercado_ppi_instrumento"])
    scheduled = scope_asistente_casa_agent_config(config, conversational=False)
    assert scheduled.mcp_servers["asistente-casa"].enabled_tools == [
        "consultar_performance_cartera_scope"
    ]


def test_wildcard_never_exposes_all_ppi_tools_to_scheduler():
    config = _config(["*"])
    scheduled = scope_asistente_casa_agent_config(config, conversational=False)
    assert "*" not in scheduled.mcp_servers["asistente-casa"].enabled_tools
    assert "consultar_mercado_ppi_instrumento" not in scheduled.mcp_servers["asistente-casa"].enabled_tools


def _payload(n=83):
    first = date(2026, 6, 10)
    bars = [{
        "date": (first + timedelta(days=i)).isoformat(),
        "open": 99 + i, "high": 101 + i, "low": 98 + i,
        "close": 100 + i, "volume": 1000 + i,
    } for i in range(n)]
    return {
        "ok": True, "contract_version": "asistente_casa_ppi_market_data_v1",
        "source": "ppi_marketdata", "market": "BYMA",
        "instrument_type": "CEDEARS", "symbol": "XLV", "requested_symbol": "XLV.BA",
        "currency": "ARS", "currency_label": "Pesos",
        "currency_source": "ppi_instrument_catalog", "quality_issues": [],
        "indicator_eligible": True, "history_status": "sufficient",
        "observation_count": len(bars), "bars": bars,
    }



def _record(log, turn, call_id, content, *, calculation="call_calc1234"):
    log.append("turn_start", turn, prompt="test")
    log.append("tool_result", turn, tool_call_id=call_id, name=_MCP, content=content, status="ok")
    log.append("assistant", turn, tool_calls=[
        {"id": calculation, "type": "function", "function": {"name": "calculate_ppi_indicators", "arguments": "{}"}},
    ])


@pytest.fixture
def observed_ppi(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.tools.ppi_indicators_tool.get_sessions_dir", lambda: tmp_path)

    def make_tool(data, *, status="ok"):
        directory = tmp_path / "test-session"
        directory.mkdir(exist_ok=True)
        wrapper = {"status": status, "data": data}
        log = ThreadLog(directory / "thread.jsonl")
        _record(log, "turn-1", "call_abcdef1234", json.dumps(wrapper))
        return CalculatePPIIndicatorsTool(default_session_id="test-session"), wrapper

    return make_tool


def test_ppi_indicators_are_computed_from_real_mcp_wrapper(observed_ppi):
    tool, wrapper = observed_ppi(_payload())
    result = json.loads(tool.execute(_runtime_call_id="call_calc1234"))
    assert result["ok"] is True
    assert result["bar_count"] == 83
    assert result["indicators"]["sma_20"] is not None
    assert result["indicators"]["sma_50"] is not None
    assert result["indicators"]["sma_200"] is None
    assert result["indicators"]["rsi_14"] is not None
    assert result["indicators"]["macd"] is not None
    assert result["currency"] == "ARS"
    assert result["source_call_id"] == "call_abcdef1234"
    assert result["calculation_call_id"] == "call_calc1234"
    assert result["symbol"] == "XLV.BA"
    assert result["ppi_symbol"] == "XLV"



@pytest.mark.parametrize("status", ["ok", "success", "available"])
def test_wrapped_mcp_response_indicators(status, observed_ppi):
    tool, _ = observed_ppi(_payload(), status=status)
    result = json.loads(tool.execute(symbol="XLV.BA", _runtime_call_id="call_calc1234"))
    assert result["ok"] is True
    assert result["symbol"] == "XLV.BA"
    assert result["ppi_symbol"] == "XLV"
    assert result["indicators"]["sma_20"] is not None
    assert result["indicators"]["rsi_14"] is not None
    assert result["indicators"]["macd"] is not None


@pytest.mark.parametrize("status,data", [
    ("error", _payload()),
    ("success", None),
    ("success", {"ok": False}),
    ("success", {"ok": True, "source": "yahoo"}),
])
def test_invalid_mcp_wrapper_fails_closed(status, data, observed_ppi):
    tool, _ = observed_ppi(data, status=status)
    result = json.loads(tool.execute(_runtime_call_id="call_calc1234"))
    assert result["ok"] is False


@pytest.mark.parametrize("mutation", [
    lambda p: p.update(indicator_eligible=False),
    lambda p: p.update(quality_issues=["invalid_ohlc"]),
    lambda p: p.update(currency="unknown"),
    lambda p: p.update(source="yahoo"),
    lambda p: p["bars"][0].update(volume=True),
    lambda p: p["bars"][0].update(close=-1),
    lambda p: p["bars"][1].update(date=p["bars"][0]["date"]),
    lambda p: p.update(observation_count=1),
])
def test_ppi_indicators_fail_closed_for_invalid_data(mutation, observed_ppi):
    payload = _payload()
    mutation(payload)
    tool, wrapper = observed_ppi(payload)
    output = json.loads(tool.execute(_runtime_call_id="call_calc1234"))
    assert output["ok"] is False


def test_ppi_indicators_do_not_use_yahoo(monkeypatch, observed_ppi):
    import src.market_data
    monkeypatch.setattr(src.market_data, "fetch_market_data",
                        lambda **kwargs: pytest.fail("Yahoo/loader invoked"))
    tool, wrapper = observed_ppi(_payload())
    result = json.loads(tool.execute(_runtime_call_id="call_calc1234"))
    assert result["ok"]


def test_ppi_indicators_reject_fabricated_or_stale_bars(observed_ppi, tmp_path):
    tool, wrapper = observed_ppi(_payload())
    forged = json.loads(json.dumps(wrapper))
    forged["data"]["bars"][-1]["close"] += 1
    trusted = json.loads(tool.execute(payload=forged, source_call_id="call_wrong",
                                      _runtime_call_id="call_calc1234"))
    assert trusted["ok"] is True
    assert trusted["latest_close"] == wrapper["data"]["bars"][-1]["close"]
    assert not json.loads(tool.execute(symbol="MSFT.BA", _runtime_call_id="call_calc1234"))["ok"]
    ThreadLog(tmp_path / "test-session/thread.jsonl").append("turn_start", "turn-2", prompt="later")
    assert not json.loads(tool.execute(_runtime_call_id="call_calc1234"))["ok"]


def test_ppi_indicators_reject_ambiguous_instruments(observed_ppi, tmp_path):
    tool, wrapper = observed_ppi(_payload())
    other = json.loads(json.dumps(wrapper))
    other["data"]["requested_symbol"] = "MSFT.BA"
    other["data"]["symbol"] = "MSFT"
    ThreadLog(tmp_path / "test-session/thread.jsonl").append(
        "tool_result", "turn-1", tool_call_id="call_msft", name=_MCP,
        content=json.dumps(other), status="ok")
    assert not json.loads(tool.execute(_runtime_call_id="call_calc1234"))["ok"]
    selected = json.loads(tool.execute(symbol="XLV.BA", instrument_type="CEDEARS",
                                       _runtime_call_id="call_calc1234"))
    assert selected["ok"] is True
    assert selected["source_call_id"] == "call_abcdef1234"


def test_ppi_indicator_tool_is_registered_for_session_only(observed_ppi):
    from src.tools import build_registry

    tool, wrapper = observed_ppi(_payload())
    assert tool.session_id == "test-session"
    registry = build_registry(policy=ToolPolicy.from_config(get_env_config()), session_id="test-session")
    assert registry.get("calculate_ppi_indicators").session_id == "test-session"
    result = json.loads(registry.execute("calculate_ppi_indicators", {}))
    assert result["ok"] is False
    result = json.loads(registry.execute("calculate_ppi_indicators", {
        "_runtime_call_id": "call_calc1234",
    }))
    assert result["ok"] is True


def _oversized(tmp_path, wrapper):
    raw = json.dumps(wrapper)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    saved = tmp_path / "test-session/workspace/tool-results" / digest / "result.json"
    saved.parent.mkdir(parents=True)
    saved.write_text(raw)
    return saved, json.dumps({"_result_file": {"path": "/ignored/by/reader", "sha256": digest}})


def test_ppi_indicators_follow_oversized_result_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr("src.tools.ppi_indicators_tool.get_sessions_dir", lambda: tmp_path)
    saved, receipt = _oversized(tmp_path, {"status": "ok", "data": _payload()})
    _record(ThreadLog(tmp_path / "test-session/thread.jsonl"), "turn-1", "call_big", receipt)
    tool = CalculatePPIIndicatorsTool(default_session_id="test-session")
    result = json.loads(tool.execute(_runtime_call_id="call_calc1234"))
    assert result["ok"] is True and result["source_call_id"] == "call_big"
    saved.write_text(saved.read_text().replace("XLV", "MSFT"))
    assert not json.loads(tool.execute(_runtime_call_id="call_calc1234"))["ok"]


@pytest.mark.parametrize("digest", ["../../escape", "a" * 64, "", None])
def test_ppi_indicators_reject_unverifiable_receipts(digest, tmp_path, monkeypatch):
    monkeypatch.setattr("src.tools.ppi_indicators_tool.get_sessions_dir", lambda: tmp_path)
    _record(ThreadLog(tmp_path / "test-session/thread.jsonl"), "turn-1", "call_big",
            json.dumps({"_result_file": {"sha256": digest}}))
    tool = CalculatePPIIndicatorsTool(default_session_id="test-session")
    assert not json.loads(tool.execute(_runtime_call_id="call_calc1234"))["ok"]


def test_runtime_overrides_model_supplied_calculator_call_id():
    from src.agent.runtime import AgentRuntime
    from src.agent.tools import BaseTool, ToolRegistry

    seen = []

    class Calculator(BaseTool):
        name = "calculate_ppi_indicators"
        description = "capture"
        parameters = {"type": "object", "properties": {}}
        is_readonly = True

        def execute(self, **kwargs):
            seen.append(kwargs)
            return '{"ok": true}'

    registry = ToolRegistry(policy=ToolPolicy.from_config(get_env_config()))
    registry.register(Calculator())
    agent = AgentRuntime(registry=registry, llm=SimpleNamespace())
    result, _ = agent.invocation._invoke_tool(
        "calculate_ppi_indicators", {"_runtime_call_id": "call_forged"}, call_id="call_host_exact")
    assert json.loads(result)["ok"] is True
    assert seen[0]["_runtime_call_id"] == "call_host_exact"


def test_child_agents_never_get_the_session_calculator(observed_ppi, tmp_path):
    from src.tools import build_registry
    from src.tools.spawn_agent_tool import child_registry

    parent = build_registry(policy=ToolPolicy.from_config(get_env_config()), session_id="test-session")
    assert parent.get("calculate_ppi_indicators") is not None
    assert child_registry(parent, tmp_path).get("calculate_ppi_indicators") is None


def test_real_session_service_scopes_api_and_scheduled_attempts(tmp_path, monkeypatch):
    from src.agent.tools import ToolRegistry
    from src.session.events import EventBus
    from src.session.models import Attempt, AuthMethod, Principal
    from src.session.service import SessionService
    from src.session.store import SessionStore

    class Index:
        def index_session(self, *args): pass
        def index_message(self, *args): pass

    seen = []

    def build_registry(**kwargs):
        allowed = kwargs["agent_config"].mcp_servers["asistente-casa"].enabled_tools
        registry = ToolRegistry(policy=ToolPolicy.from_config(get_env_config()))
        registry._tools["calculate_ppi_indicators"] = object()
        seen.append({"allowed": allowed, "registry": registry})
        return registry

    class Agent:
        def __init__(self, *, registry, **kwargs):
            seen[-1]["has_indicator"] = registry.get("calculate_ppi_indicators") is not None

        def run(self, **kwargs):
            return {"status": "success", "content": "ok"}

    monkeypatch.setattr("src.session.service.get_shared_index", lambda: Index())
    monkeypatch.setattr("src.tools.build_registry", build_registry)
    monkeypatch.setattr("src.agent.runtime.AgentRuntime", Agent)
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    llm = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr("src.session.model_selection.chat_llm_for_session", lambda *a, **k: llm)
    monkeypatch.setattr("src.memory.persistent.PersistentMemory", lambda: object())
    monkeypatch.setattr("src.config.loader.load_runtime_agent_config", lambda overrides=None: _config())
    service = SessionService(policy=ToolPolicy.from_config(get_env_config()), store=SessionStore(tmp_path / "sessions"),
                             event_bus=EventBus(), runs_dir=tmp_path / "runs")
    principal = Principal(subject="shared-key-holder", auth_method=AuthMethod.SHARED_KEY)
    interactive = service.create_session(title="PPI audit", owner=principal)
    scheduled = service.create_session(title="scheduled-research:job")

    async def exercise():
        for session in (interactive, scheduled):
            await service._factory.run(Attempt(session_id=session.session_id, prompt="test"),
                                          messages=[], session_config={})

    asyncio.run(exercise())
    assert "consultar_cartera_actual" in seen[0]["allowed"]
    assert "consultar_mercado_ppi_instrumento" in seen[0]["allowed"]
    assert seen[0]["has_indicator"] is True
    assert "consultar_cartera_actual" not in seen[1]["allowed"]
    assert "consultar_mercado_ppi_instrumento" not in seen[1]["allowed"]
    assert seen[1]["has_indicator"] is False
