from src.product.tool_policy import ToolPolicy
from src.config.accessor import get_env_config
import json
from types import SimpleNamespace

import pytest

from src.agent.tools import ToolRegistry
from src.portfolio import sealed_report

ID = "report.v2:weekly:2026-11-27:official"
HASH = "a" * 64


def _result(kind="weekly"):
    return {
        "result_id": ID,
        "content_hash": HASH,
        "payload": {"kind": kind, "period": ["2026-11-20", "2026-11-27"], "documents": []},
    }


def test_exact_result_loaded_by_existing_readonly_connector(monkeypatch):
    requested = []
    connector = SimpleNamespace(profile=SimpleNamespace(config={}))
    monkeypatch.setattr(sealed_report, "plugin_by_profile_id", lambda _: connector)
    env = {
        "ASISTENTE_CASA_SEALED_REPORTS_ENABLED": "true",
        "ASISTENTE_CASA_BASE_URL": "http://example.invalid",
        "ASISTENTE_CASA_API_KEY": "fixture",
    }
    monkeypatch.setattr(sealed_report, "get_env_value", lambda key: env.get(key, ""))

    def read(**kwargs):
        requested.append(kwargs)
        return _result()

    monkeypatch.setattr(sealed_report, "load_adapter", lambda _: SimpleNamespace(get_financial_result=read))
    with pytest.raises(ValueError):
        sealed_report.load_report("latest", HASH)
    assert requested == []
    assert sealed_report.load_report(ID, HASH) == _result()
    assert requested[0]["result_id"] == ID
    with pytest.raises(ValueError, match="does not match"):
        sealed_report.load_report(ID, "b" * 64)
    env["ASISTENTE_CASA_SEALED_REPORTS_ENABLED"] = ""
    with pytest.raises(ValueError, match="disabled"):
        sealed_report.load_report(ID, HASH)


@pytest.mark.parametrize("kind", ["intraday", "eod", "weekly"])
def test_scoped_registry_does_not_offer_live_or_trading_tools(kind):
    class LiveTool(sealed_report.SealedFinancialFacts):
        name = "trading_account"

    registry = ToolRegistry(policy=ToolPolicy.from_config(get_env_config()))
    registry.register(LiveTool(_result(kind)))
    scoped, instruction = sealed_report.prepare_registry(registry, _result(kind))
    assert "trading_account" not in scoped
    assert ("sealed_weekly_risk" in scoped) == (kind == "weekly")
    assert "sealed_ppi_document" not in scoped
    assert "cifras" in instruction
    evidence = json.loads(scoped.execute("sealed_financial_facts", {}))["data"]
    assert evidence["result_id"] == ID and evidence["content_hash"] == HASH
    assert evidence["payload"]["kind"] == kind


def test_weekly_risk_uses_sealed_weights_and_persisted_history(monkeypatch):
    from src.tools import portfolio_risk_tool

    result = _result()
    result["payload"]["positions"] = [
        {"instrument_id": "a", "ticker": "A", "weight_pct": 30},
        {"instrument_id": "b", "ticker": "B", "weight_pct": 55},
        {"instrument_id": "c", "ticker": "C", "weight_pct": 15},
    ]
    result["payload"]["close_details"] = [
        {"instrument_id": "a", "currency": "ARS"},
        {"instrument_id": "b", "currency": "ARS"},
        {"instrument_id": "c", "currency": "USD"},
    ]
    seen = []

    def native(self, **kwargs):
        seen.append(kwargs)
        return '{"status":"ok","data":{"volatility":0.1}}'

    monkeypatch.setattr(portfolio_risk_tool.PortfolioRiskXrayTool, "execute", native)
    scoped, _ = sealed_report.prepare_registry(ToolRegistry(policy=ToolPolicy.from_config(get_env_config())), result)
    output = scoped.execute("sealed_weekly_risk", {})
    assert scoped.execute("sealed_weekly_risk", {}) == output
    assert seen == [
        dict(
            symbols=["A", "B"],
            weights={"A": 0.3, "B": 0.55},
            end_date="2026-11-27",
            source="asistente-casa",
            expected_instruments={"A": "a", "B": "b"},
            interval="1D",
        )
    ]
    assert json.loads(output)["seal"]["covered_portfolio_weight_pct"] == 85


def test_ppi_document_lookup_is_bound_to_result(monkeypatch):
    from src.tools import doc_reader_tool

    pytest.importorskip("pypdfium2")
    from weasyprint import HTML

    result = _result()
    result["payload"]["documents"] = [{"document_id": HASH}]
    document = HTML(
        string="<p>Newsletter PPI de prueba para verificar extracción local de texto y procedencia.</p>"
    ).write_pdf()
    reads = []

    def read(operation, result_id, **args):
        reads.append((operation, result_id, args))
        return document

    monkeypatch.setattr(sealed_report, "_read_sealed", read)

    def deny_ocr():
        pytest.fail("an authenticated PDF attachment must not call an OCR provider")

    monkeypatch.setattr(doc_reader_tool, "_get_ocr", deny_ocr)
    scoped, _ = sealed_report.prepare_registry(ToolRegistry(policy=ToolPolicy.from_config(get_env_config())), result)
    assert json.loads(scoped.execute("sealed_ppi_document", {"document_id": "other"}))["status"] == "error"
    assert not reads
    good = scoped.execute("sealed_ppi_document", {"document_id": HASH})
    assert "Newsletter PPI" in json.loads(good)["text"]
    assert scoped.execute("sealed_ppi_document", {"document_id": HASH}) == good
    assert reads == [("get_financial_document", ID, {"document_id": HASH})]


def test_tool_projection_keeps_amounts_out_of_model_context():
    result = _result()
    result["payload"].update(
        valuation={"end_ars": 123456789},
        equity_eod=[{"date": "2026-11-27", "value_ars": 123456789}],
        flows={"inflows_ars": 123456789},
        close_context=[{"message": "Saldo personal 123456789"}],
        positions=[{"ticker": "A", "value_ars": 123456789, "pnl_ars": 123456789, "weight_pct": 37}],
        close_details=[{"price": 123456789, "pnl_pct": 2, "period_return_pct": 3}],
    )
    scoped, _ = sealed_report.prepare_registry(ToolRegistry(policy=ToolPolicy.from_config(get_env_config())), result)
    response = scoped.execute("sealed_financial_facts", {})
    assert "123456789" not in response
    evidence = json.loads(response)["data"]["payload"]
    assert evidence["positions"] == [{"ticker": "A", "weight_pct": 37}]
    assert evidence["period_returns"] == [{"pnl_pct": 2, "period_return_pct": 3}]


@pytest.mark.parametrize("owner,title", [(None, "research"), (object(), "scheduled-research:test")])
def test_sealed_attempt_rejects_unowned_or_scheduled_sessions_before_fetch(owner, title, monkeypatch):
    import asyncio

    from src.session.factory import SessionAgentFactory

    def unexpected(*args):
        pytest.fail("a disallowed session must not load financial evidence")

    monkeypatch.setattr(sealed_report, "load_report", unexpected)
    service = SimpleNamespace(store=SimpleNamespace(get_session=lambda _: SimpleNamespace(owner=owner, title=title)))
    outcome = asyncio.run(
        SessionAgentFactory.run(
            service,
            SimpleNamespace(session_id="test"),
            session_config={"asistente_casa_result_id": ID, "asistente_casa_content_hash": HASH},
        )
    )
    assert outcome["reason"] == "sealed_financial_report_requires_authenticated_session"


def test_session_with_only_hash_fails_closed(monkeypatch):
    import asyncio

    from src.session.factory import SessionAgentFactory

    monkeypatch.setattr(sealed_report, "get_env_value", lambda _: "true")
    service = SimpleNamespace(
        store=SimpleNamespace(get_session=lambda _: SimpleNamespace(owner=object(), title="financial report"))
    )
    outcome = asyncio.run(
        SessionAgentFactory.run(
            service,
            SimpleNamespace(session_id="test"),
            session_config={"asistente_casa_content_hash": HASH},
        )
    )
    assert outcome["reason"] == "sealed_financial_report_unavailable"


@pytest.mark.parametrize("identity,currency", [("wrong", "ARS"), ("a", "USD")])
def test_sealed_risk_rejects_other_identity_or_currency(identity, currency, monkeypatch):
    import io

    from src.tools import portfolio_risk_tool as risk

    payload = {
        "ok": True,
        "numeric_format": "json_number",
        "policy": "persisted_only",
        "interval": "1D",
        "complete": True,
        "series": {
            "A": {
                "instrument_id": identity,
                "observations": [{"date": "2026-11-27", "currency": currency, "close": 10}],
            }
        },
    }
    monkeypatch.setattr(
        risk, "get_env_value", lambda key: "http://example.invalid" if key.endswith("BASE_URL") else "test"
    )
    monkeypatch.setattr(
        risk,
        "build_opener",
        lambda *_: SimpleNamespace(open=lambda *_a, **_k: io.BytesIO(json.dumps(payload).encode())),
    )
    with pytest.raises(ValueError, match="history incomplete"):
        risk._fetch_asistente_casa_history(
            codes=["A"], start_date="2026-11-20", end_date="2026-11-27", interval="1D", expected_instruments={"A": "a"}
        )


def test_reply_seal_requires_successful_grounding_from_runtime_tool():
    result = {**_result(), "input_manifest_hash": "b" * 64}
    attested = [{"tool": "sealed_financial_facts", "status": "ok"}]
    seal = sealed_report.successful_report_seal
    assert seal(result, "success", []) is None
    assert seal(result, "error", attested) is None
    assert seal(result, "success", [{"tool": "sealed_financial_facts", "status": "error"}]) is None
    assert seal(result, "success", attested) == {
        "result_id": ID,
        "content_hash": HASH,
        "input_manifest_hash": "b" * 64,
    }


@pytest.mark.parametrize("tool, arguments", [
    ("sealed_financial_facts", {}),
    ("sealed_ppi_document", {"document_id": HASH}),
    ("sealed_weekly_risk", {}),
    (None, {}),
])
def test_sealed_tools_through_agent_loop(tmp_path, monkeypatch, tool, arguments):
    from src.agent.runtime import AgentRuntime
    from src.memory.persistent import PersistentMemory
    from src.kernel.contracts import LLMResponse, ToolCallRequest
    from src.session.runtime import SessionRuntime
    from src.session.thread import ThreadLog
    from src.tools import doc_reader_tool

    result = _result("weekly" if tool == "sealed_weekly_risk" else "intraday")
    result["input_manifest_hash"] = "b" * 64
    if tool == "sealed_ppi_document":
        result["payload"]["documents"] = [{"document_id": HASH}]
    monkeypatch.setattr(sealed_report, "_read_sealed", lambda *a, **k: b"fixture")
    monkeypatch.setattr(doc_reader_tool, "read_verified_pdf_bytes",
                        lambda *a: '{"status":"ok","text":"verified fixture"}')
    monkeypatch.setattr(sealed_report.SealedWeeklyRisk, "_risk",
                        '{"status":"ok","data":{"coverage":100}}')
    registry, briefing = sealed_report.prepare_registry(ToolRegistry(policy=ToolPolicy.from_config(get_env_config())), result)
    offered = []
    systems = []

    class ScriptedProvider:
        def stream_chat(self, messages, tools=None, **kwargs):
            offered.append(tools)
            systems.append(messages[0]["content"])
            if tool is not None and len(offered) == 1:
                return LLMResponse(content="", tool_calls=[
                    ToolCallRequest(id="fixture-call", name=tool, arguments=arguments),
                ])
            return LLMResponse(content="Observación de prueba sin montos ni órdenes.")

    runtime = SessionRuntime(ThreadLog(tmp_path / "session" / "thread.jsonl"), "session")
    recorder = runtime.begin_turn("turn-1")
    agent = AgentRuntime(registry=registry, llm=ScriptedProvider(), max_iterations=3,
                         thread_recorder=recorder, system_instructions=briefing,
                      persistent_memory=PersistentMemory(memory_dir=tmp_path / "memory"))
    (tmp_path / "run").mkdir()
    agent.memory.run_dir = str(tmp_path / "run")
    reply = agent.run("Describe la evidencia de la sesión sellada.")
    assert reply["status"] == "success"
    assert "trading_account" not in registry
    assert systems[0].endswith(briefing)
    trail = [{"tool": item.get("name"), "status": item.get("status")}
             for item in runtime.thread.turn_items("turn-1") if item.type == "tool_result"]
    if tool is not None:
        assert [(item["tool"], item["status"]) for item in trail] == [(tool, "ok")]
        assert "run_dir" not in registry.get(tool).parameters["properties"]
    seal = sealed_report.successful_report_seal(result, reply["status"], trail)
    assert seal == ({key: result[key] for key in ("result_id", "content_hash", "input_manifest_hash")}
                    if tool == "sealed_financial_facts" else None)


@pytest.mark.parametrize("consume", [True, False])
def test_sealed_turn_through_session_service_is_isolated_and_attested(consume, tmp_path, monkeypatch):
    """The whole attempt path keeps the sealed scope and only attests consumed evidence."""
    import asyncio
    from unittest.mock import AsyncMock

    from src.agent.tools import BaseTool
    from src.config.schema import AgentConfig
    from src.session.events import EventBus
    from src.session.models import Attempt, AuthMethod, Principal
    from src.session.service import SessionService
    from src.session.store import SessionStore

    seen = {}

    class Trading(BaseTool):
        name = "trading_account"
        description = "live"
        parameters = {"type": "object", "properties": {}}

        def execute(self, **kwargs):
            pytest.fail("live tools must not run in a sealed session")

    def build_registry(**kwargs):
        seen["build"] = kwargs
        registry = ToolRegistry(policy=kwargs["policy"])
        registry.register(Trading())
        return registry

    class Agent:
        def __init__(self, **kwargs):
            seen["agent"] = kwargs

        def run(self, *, user_message, history, session_id):
            seen["history"] = history
            recorder = seen["agent"]["thread_recorder"]
            recorder.start(prompt=user_message, message={"role": "user", "content": user_message},
                           model=None, provider=None)
            if consume:
                recorder.tool_result({"role": "tool", "tool_call_id": "c", "name": "sealed_financial_facts",
                                      "content": "{}"}, status="ok")
            return {"status": "success", "content": "texto"}

    result = {**_result("intraday"), "input_manifest_hash": "b" * 64}
    monkeypatch.setattr(sealed_report, "load_report", lambda *a: result)
    monkeypatch.setattr("src.tools.build_registry", build_registry)
    monkeypatch.setattr("src.agent.runtime.AgentRuntime", Agent)
    monkeypatch.setattr("src.session.model_selection.chat_llm_for_session",
                        lambda *a, **k: SimpleNamespace(aclose=AsyncMock()))
    monkeypatch.setattr("src.config.loader.load_runtime_agent_config", lambda overrides=None: AgentConfig())
    monkeypatch.setattr("src.session.service.get_shared_index", lambda: SimpleNamespace(
        index_session=lambda *a: None, index_message=lambda *a: None))
    service = SessionService(policy=ToolPolicy.from_config(get_env_config()),
                             store=SessionStore(tmp_path / "sessions"), event_bus=EventBus(),
                             runs_dir=tmp_path / "runs")
    session = service.create_session(
        title="informe", owner=Principal(subject="holder", auth_method=AuthMethod.SHARED_KEY),
        config={"asistente_casa_result_id": ID, "asistente_casa_content_hash": HASH})
    attempt = Attempt(session_id=session.session_id, prompt="informe")
    service.store.create_attempt(attempt)
    asyncio.run(service._run_attempt(session, attempt, include_shell_tools=True))

    assert seen["build"]["agent_config"] is None and seen["build"]["host_tools"] is None
    assert seen["build"]["include_shell_tools"] is False
    assert seen["agent"]["persistent_memory"] is None and seen["history"] is None
    assert "trading_account" not in seen["agent"]["registry"]
    reply = [m for m in service.get_messages(session.session_id) if m.role == "assistant"][-1]
    assert reply.metadata.get("sealed_financial_report") == (
        {"result_id": ID, "content_hash": HASH, "input_manifest_hash": "b" * 64} if consume else None)
