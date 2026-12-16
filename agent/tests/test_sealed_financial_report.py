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
        "input_manifest_hash": "b" * 64,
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
    monkeypatch.setattr(sealed_report, "_read_sealed", lambda *a: _result() | {"result_id": "other"})
    with pytest.raises(ValueError, match="does not match"):
        sealed_report.load_report(ID, HASH)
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
    attested = [{"tool": "sealed_financial_facts", "status": "ok",
                 "content": sealed_report.SealedFinancialFacts(result).execute()}]
    from functools import partial

    seal = partial(sealed_report.successful_report_seal, provider_pages={attested[0]["content"]})
    assert seal(result, "success", []) is None
    assert seal(result, "error", attested) is None
    assert seal(result, "success", [{"tool": "sealed_financial_facts", "status": "error"}]) is None
    assert seal(result, "success", attested) == {
        "result_id": ID,
        "content_hash": HASH,
        "input_manifest_hash": "b" * 64,
    }


@pytest.mark.parametrize("tool, arguments, multipart", [
    ("sealed_financial_facts", {}, False),
    ("sealed_financial_facts", {}, True),
    ("sealed_ppi_document", {"document_id": HASH}, False),
    ("sealed_weekly_risk", {}, False),
    (None, {}, False),
])
def test_sealed_tools_through_agent_loop(tmp_path, monkeypatch, tool, arguments, multipart):
    from src.agent.runtime import AgentRuntime
    from src.memory.persistent import PersistentMemory
    from src.kernel.contracts import LLMResponse, ToolCallRequest
    from src.session.runtime import SessionRuntime
    from src.session.thread import ThreadLog
    from src.tools import doc_reader_tool

    result = _result("weekly" if tool == "sealed_weekly_risk" else "intraday")
    result["input_manifest_hash"] = "b" * 64
    if multipart:
        result["payload"]["positions"] = [
            {"instrument_id": f"position-{i}", "ticker": f"T{i}", "weight_pct": i / 7}
            for i in range(220)
        ]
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
    provider_pages = set()
    pages = json.loads(registry.get("sealed_financial_facts").execute())["total_pages"] if multipart else 1
    if multipart:
        assert pages > 1

    class ScriptedProvider:
        def stream_chat(self, messages, tools=None, **kwargs):
            offered.append(tools)
            systems.append(messages[0]["content"])
            provider_pages.update(
                item["content"] for item in messages
                if item.get("role") == "tool" and isinstance(item.get("content"), str)
            )
            if tool is not None and len(offered) <= pages:
                args = {"page": len(offered)} if multipart else arguments
                return LLMResponse(content="", tool_calls=[
                    ToolCallRequest(id=f"fixture-call-{len(offered)}", name=tool, arguments=args),
                ])
            return LLMResponse(content="Observación de prueba sin montos ni órdenes.")

    runtime = SessionRuntime(ThreadLog(tmp_path / "session" / "thread.jsonl"), "session")
    recorder = runtime.begin_turn("turn-1")
    agent = AgentRuntime(registry=registry, llm=ScriptedProvider(), max_iterations=pages + 2,
                         thread_recorder=recorder, system_instructions=briefing,
                      persistent_memory=PersistentMemory(memory_dir=tmp_path / "memory"))
    (tmp_path / "run").mkdir()
    agent.memory.run_dir = str(tmp_path / "run")
    reply = agent.run("Describe la evidencia de la sesión sellada.")
    assert reply["status"] == "success"
    assert "trading_account" not in registry
    assert systems[0].endswith(briefing)
    trail = [{"tool": item.get("name"), "status": item.get("status"), "content": item.get("content")}
             for item in runtime.thread.turn_items("turn-1") if item.type == "tool_result"]
    if tool is not None:
        assert [(item["tool"], item["status"]) for item in trail] == [(tool, "ok")] * pages
        if multipart:
            assert [json.loads(item["content"])["page"] for item in trail] == list(range(1, pages + 1))
            assert {item["content"] for item in trail} <= provider_pages
        assert "run_dir" not in registry.get(tool).parameters["properties"]
    seal = sealed_report.successful_report_seal(result, reply["status"], trail, provider_pages=provider_pages)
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
                item = {"role": "tool", "tool_call_id": "c", "name": "sealed_financial_facts",
                        "content": seen["agent"]["registry"].get("sealed_financial_facts").execute()}
                recorder.tool_result(item, status="ok")
                seen["agent"]["llm"].stream_chat([item])
            return {"status": "success", "content": "texto"}

    result = {**_result("intraday"), "input_manifest_hash": "b" * 64}
    monkeypatch.setattr(sealed_report, "load_report", lambda *a: result)
    monkeypatch.setattr("src.tools.build_registry", build_registry)
    monkeypatch.setattr("src.agent.runtime.AgentRuntime", Agent)
    monkeypatch.setattr("src.session.model_selection.chat_llm_for_session",
                        lambda *a, **k: SimpleNamespace(aclose=AsyncMock(), stream_chat=lambda *_: None))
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


@pytest.mark.parametrize("kind", ["intraday", "eod", "weekly"])
def test_pages_reconstruct_all_permitted_facts_and_attest_only_exact_coverage(kind):
    result = _result(kind)
    facts = result["payload"]
    facts["positions"] = [
        {"instrument_id": f"instrument-{i}", "ticker": f"T{i}", "weight_pct": i / 7,
         "day": "2026-11-27", "contribution_pct": i / 9, "absolute_cost": "private-amount"}
        for i in range(145)
    ]
    facts["attribution"] = {"residual_pp": 0.02, "positions": [
        {"instrument_id": f"instrument-{i}", "contribution_pct": i / 8}
        for i in range(145)
    ]}
    facts["shared_context"] = {"events": [
        {"api_key": "tiny-secret", **{f"field_{i}": "evento económico " * 6 for i in range(110)}}
    ]}
    facts["documents"] = [{"document_id": "ppi-fixture", "title": "Boletín", "secret": "provider-secret"}]

    from src.config.limits import truncate_tool_result
    from src.tools.redaction import RESULT_SINK, redact_payload, redact_tool_result

    tool = sealed_report.SealedFinancialFacts(result)
    first = json.loads(tool.execute())
    assert first["page"] == 1 and first["total_pages"] > 1
    expected = redact_payload(sealed_report._analyst_evidence(result), sink=RESULT_SINK)
    paths = {}
    trail = []
    for page in range(1, first["total_pages"] + 1):
        content = tool.execute(page)
        assert len(content) <= 9000 and truncate_tool_result(redact_tool_result(content)) == content
        assert not any(secret in content for secret in ("private-amount", "provider-secret", "tiny-secret"))
        output = json.loads(content)
        assert output["status"] == "ok" and output["page"] == page
        assert output["total_pages"] == first["total_pages"]
        data = output["data"]
        assert all(data[key] == result[key] for key in sealed_report._SEAL_KEYS)
        for fragment in data["facts"]:
            path = tuple(fragment["path"])
            assert path not in paths
            paths[path] = fragment["value"]
        trail.append({"tool": tool.name, "status": "ok", "content": content})

    def reassemble(node, path):
        if path in paths:
            return paths.pop(path)
        if isinstance(node, list):
            return [reassemble(item, (*path, i)) for i, item in enumerate(node)]
        return {k: reassemble(v, (*path, k)) for k, v in node.items()}

    assert reassemble(expected["payload"], ()) == expected["payload"]
    assert not paths
    from functools import partial

    seal = partial(sealed_report.successful_report_seal, provider_pages={item["content"] for item in trail})
    assert seal(result, "success", trail[:-1] + trail[:1]) is None
    assert seal(result, "success", trail[:-1] + [trail[-1] | {"content": trail[-1]["content"][:-1]}]) is None
    other = _result(kind) | {"payload": facts, "content_hash": "c" * 64}
    other_tool = sealed_report.SealedFinancialFacts(other)
    assert seal(result, "success", trail[:-1] + [trail[-1] | {"content": other_tool.execute(first["total_pages"])}]) is None
    assert seal(result, "success", list(reversed(trail)) + trail[:1]) == {
        key: result[key] for key in sealed_report._SEAL_KEYS
    }
    for page in (0, True, "2", first["total_pages"] + 1):
        assert json.loads(tool.execute(page))["status"] == "error"


def test_oversized_indivisible_fact_fails_closed():
    result = _result()
    result["payload"]["shared_context"] = {"events": [{"text": "a" * 15_000}]}
    with pytest.raises(ValueError, match="sealed_fact_exceeds_page_budget"):
        sealed_report.SealedFinancialFacts(result).execute()
    assert sealed_report.successful_report_seal(result, "success", [
        {"tool": "sealed_financial_facts", "status": "ok", "content": "{}"}
    ], provider_pages={"{}"}) is None


def test_compaction_cannot_attest_a_page_elided_before_provider_request():
    from src.session.compaction_ops import _is_cleared, _microcompact

    result = _result()
    result["payload"]["shared_context"] = {"events": [
        {"description": "texto económico sin montos " * 180 + str(i)} for i in range(4)
    ]}
    tool = sealed_report.SealedFinancialFacts(result)
    total = json.loads(tool.execute(1))["total_pages"]
    assert total >= 4
    messages = [
        {"role": "tool", "name": tool.name, "tool_call_id": str(i), "content": tool.execute(i)}
        for i in range(1, total + 1)
    ]
    trail = [{"tool": tool.name, "status": "ok", "content": item["content"]} for item in messages]
    original = [dict(item) for item in messages]
    _microcompact(messages)
    assert _is_cleared(messages[0]["content"])
    fail = True

    def stream_chat(*args, **kwargs):
        if fail:
            raise RuntimeError("fixture request rejected")
        return "fixture-response"

    visibility = sealed_report.SealedPageVisibility(SimpleNamespace(stream_chat=stream_chat))

    def seal():
        return sealed_report.successful_report_seal(result, "success", trail, provider_pages=visibility.pages)

    with pytest.raises(RuntimeError):
        visibility.stream_chat(original)
    assert not visibility.pages
    fail = False
    visibility.stream_chat(messages)
    assert seal() is None
    from src.product.tool_replay import _replay_context_result

    restored = [
        item | {"content": _replay_context_result(item["content"])}
        for item in original[:total - 3]
    ]
    visibility.stream_chat(restored + messages[total - 3:])
    assert seal() == {key: result[key] for key in sealed_report._SEAL_KEYS}


def test_daily_risk_is_scoped_to_eod_and_requires_provider_visibility():
    result = _result("eod")
    scoped, instruction = sealed_report.prepare_registry(
        ToolRegistry(policy=ToolPolicy.from_config(get_env_config())), result
    )
    assert "sealed_daily_risk" in scoped
    assert "llama sealed_daily_risk" in instruction
    for kind in ("intraday", "weekly"):
        other, _ = sealed_report.prepare_registry(
            ToolRegistry(policy=ToolPolicy.from_config(get_env_config())), _result(kind)
        )
        assert "sealed_daily_risk" not in other
    seal = {key: result[key] for key in ("result_id", "content_hash", "input_manifest_hash")}
    data = {"seal": seal, "method": "vibe_risk_xray_ars_daily_v1", "groups": []}
    raw = json.dumps(data)
    trail = [{"tool": "sealed_daily_risk", "status": "ok", "content": raw}]
    assert sealed_report.successful_daily_risk(None, trail, provider_pages={raw}) is None
    assert sealed_report.successful_daily_risk(seal, trail, provider_pages=set()) is None
    assert sealed_report.successful_daily_risk(seal, trail, provider_pages={raw}) == data


def test_daily_risk_does_not_bridge_a_weekday_missing_for_every_symbol(monkeypatch):
    import pandas as pd
    from src.tools import portfolio_risk_tool

    result = _result("eod")
    result["payload"]["period"] = ["2026-11-27"]
    result["payload"]["positions"] = [
        {"ticker": t, "instrument_id": f"accion:{t}", "weight_pct": 20.0, "instrument_type": "ACCIONES"}
        for t in ("A", "B")
    ]
    dates = pd.bdate_range(end="2026-11-27", periods=254).delete(80)
    raw = {symbol: [{"date": day.strftime("%Y-%m-%d"), "close": 100 + idx * scale}
                    for idx, day in enumerate(dates)]
           for symbol, scale in (("A", 1), ("B", 2))}
    monkeypatch.setattr(portfolio_risk_tool, "_fetch_asistente_casa_history", lambda **kwargs: raw)
    report = json.loads(sealed_report.SealedDailyRisk(result).execute())
    assert report["status"] == "unavailable"
    assert report["unavailable_families"] == ["ACCIONES"]
    raw["_non_trading"] = [pd.bdate_range(end="2026-11-27", periods=254)[80].strftime("%Y-%m-%d")]
    report = json.loads(sealed_report.SealedDailyRisk(result).execute())
    assert report["status"] == "ok"
    assert report["groups"][0]["return_count"] == 252
