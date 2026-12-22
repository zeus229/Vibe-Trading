"""Read-only, sanitized portfolio context for model-assisted analysis."""

from __future__ import annotations

from hashlib import sha256
import json
import re
from typing import Any

from src.agent.tools import BaseTool
from src.config.limits import TOOL_RESULT_LIMIT
from src.portfolio.config import InvalidPortfolioScope
from src.portfolio.native_changes import is_change_currency
from src.portfolio.service import PortfolioService
from src.trading.connections import DuplicateConnectionId


def _portfolio_page(result, cursor, inputs):
    """Keep totals global and page aligned rows without splitting a record."""
    report = result.get("attribution", result)
    sections = ("translation", "statement", "daily_detail", "context", "changes", "proposal", "broker_risk")
    groups = [report, *(report[key] for key in sections if key in report)]
    fields = ("accounts", "positions", "differences", "holdings", "contract_positions", "contract_changes", "account_allocation", "rows", "history", "curve")
    rows = [(group, key, group[key]) for group in groups for key in fields if key in group]
    periods = [(group, group["return_periods"]) for group in groups if "return_periods" in group]
    template = result.get("status") == "rates_required"
    if template:
        header, *dates = result["template"].splitlines()
        # Every dated CSV row has the same width, including its newline.
        page_size = max(1, (6000 - len(header)) // (len(dates[0]) + 1))
        count = len(dates)
    else:
        page_size = 20
        count = max((len(items) for _, _, items in rows), default=0)
    length = max((len(items) for _, items in periods), default=0)
    # Include supplied rates even when they cancel in the rounded aggregates.
    scope = {k: v for k, v in inputs.items() if k in PortfolioSummaryTool.parameters["properties"]
             and k != "page_cursor" and v is not None}
    fingerprint = sha256(json.dumps([scope, result], sort_keys=True).encode()).hexdigest()[:24]
    offset = recent = 0
    if cursor is not None:
        match = re.fullmatch(r"([a-f0-9]{24}):([0-9]{1,9}):([0-9]{1,9})", cursor) if isinstance(cursor, str) else None
        if not match or match[1] != fingerprint or int(match[2]) > count or int(match[3]) > length:
            return json.dumps({"status": "error", "message": "Remove page_cursor and restart with the same inputs."})
        offset, recent = int(match[2]), int(match[3])

    for size in range(page_size, 0, -1):
        stop = min(offset + size, count)
        if template:
            result["template"] = "\n".join([header, *dates[offset:stop]])
        earlier = min(recent + min(size, 10), length)
        for group, key, items in rows:
            group[key] = items[offset:stop]
            remaining = max(0, len(items) - stop)
            if group is result.get("changes") and key == "positions":
                group["omitted_count"] = remaining
            elif key == "differences" or (group is report and key == "positions") or offset or remaining:
                group["omitted_" + key] = remaining
        for group, items in periods:
            first = max(0, len(items) - earlier)
            group["return_periods"] = items[first:max(0, len(items) - recent)]
            if first:
                group["omitted_earlier_periods"] = first
        if offset or recent or stop < count or earlier < length:
            result["page"] = dict(row_offset=offset, newer_periods=recent, totals_scope="all_pages")
        if stop < count or earlier < length:
            result["next_page_cursor"] = f"{fingerprint}:{stop}:{earlier}"
        # Match the default separators used when the runtime redacts and re-encodes JSON.
        encoded = json.dumps(result)
        if len(encoded) <= TOOL_RESULT_LIMIT:
            return encoded
    return json.dumps({"status": "error", "message": "Use Portfolio or the local CLI. A single record exceeds the Agent limit."})


#: Small, portfolio-level fields, emitted first. ``daily_change`` is the
#: aggregate daily price move (pct/coverage_pct/source/method) computed by
#: Asistente Casa and forwarded verbatim through the connector; it must never
#: be recomputed here by summing per-position figures. ``daily_contributors``
#: is precomputed here (see ``_build_daily_contributors``) from the same
#: fields, over every position, before any truncation narrows the view.
_SUMMARY_FIELDS_FIRST: tuple[str, ...] = (
    "snapshot_id",
    "as_of",
    "read_identity",
    "complete",
    "totals",
    "daily_change",
    "daily_contributors",
    "risk_xray_args",
    "warnings",
    "privacy",
    "snapshot_id",
    "valuation_version",
)

_TOP_CONTRIBUTOR_COUNT = 8
_TOP_MOVER_COUNT = 5


def _build_daily_contributors(context: dict[str, Any]) -> dict[str, Any] | None:
    """Precompute which positions explain today's portfolio move.

    Uses exactly the same per-position ``market_value_native`` and
    ``daily_change_pct`` that already feed the top-level ``daily_change``
    aggregate (see ``vibe_portfolio.py`` on the Asistente Casa side) — no
    price or daily-change recomputation, no extra PPI/Yahoo call. Computed
    over every position in ``holdings_native`` (all currencies, all 40+
    holdings) before the result is truncated for delivery, so the ranking is
    never biased toward whichever positions happen to survive the cut.

    ``contribution_pp`` renormalizes the weight over only the positions with
    ``daily_change_status == "ready"`` (not the whole portfolio), so
    ``sum(contribution_pp)`` reproduces ``daily_change.pct`` even when
    coverage is below 100% — not only when every position happens to have a
    valid figure.

    Returns ``None`` when there is nothing to rank (no covered positions).
    """
    holdings_native = context.get("holdings_native")
    if not isinstance(holdings_native, dict):
        return None

    covered: list[dict[str, Any]] = []
    for rows in holdings_native.values():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("daily_change_status") != "ready":
                continue
            pct = row.get("daily_change_pct")
            value = row.get("market_value_native")
            if not isinstance(pct, (int, float)) or not isinstance(value, (int, float)):
                continue
            covered.append({"symbol": row.get("symbol"), "pct": float(pct), "value": float(value),
                            "as_of": row.get("daily_change_as_of")})

    total_covered_value = sum(row["value"] for row in covered)
    if total_covered_value <= 0:
        return None

    contributors = [
        {
            "symbol": row["symbol"],
            "daily_change_pct": row["pct"],
            "as_of": row["as_of"],
            "weight_pct": round(row["value"] / total_covered_value * 100.0, 2),
            "contribution_pp": round(row["value"] / total_covered_value * row["pct"], 2),
        }
        for row in covered
    ]

    by_contribution = sorted(contributors, key=lambda c: c["contribution_pp"], reverse=True)
    by_change = sorted(contributors, key=lambda c: c["daily_change_pct"], reverse=True)

    return {
        "as_of": (context.get("daily_change") or {}).get("as_of"),
        "method": "weight_fraction_times_daily_change_pct",
        "covered_position_count": len(contributors),
        "top_positive_contributors": by_contribution[:_TOP_CONTRIBUTOR_COUNT],
        "top_negative_contributors": list(reversed(by_contribution[-_TOP_CONTRIBUTOR_COUNT:])),
        "top_movers_up": by_change[:_TOP_MOVER_COUNT],
        "top_movers_down": list(reversed(by_change[-_TOP_MOVER_COUNT:])),
    }


def _reorder_for_truncation_safety(context: dict[str, Any]) -> dict[str, Any]:
    """Put small aggregate fields before the large per-position payloads.

    ``truncate_tool_result`` (``src/config/limits.py``) cuts any oversized
    tool result at a flat character offset with no knowledge of JSON
    structure. A 40-position portfolio's ``holdings``/``holdings_native``
    alone routinely exceed that limit on their own, so whatever key ordering
    this dict uses decides what a truncated caller actually receives. Moving
    ``account_allocation``/``holdings``/``holdings_native`` (large, one entry
    per position) to the end means a truncation drops positions first and
    never the portfolio-level aggregates. This only reorders keys — every
    field ``PortfolioService.analysis_context()`` returns is still present
    and unchanged when the result is not truncated.
    """
    ordered: dict[str, Any] = {}
    for key in _SUMMARY_FIELDS_FIRST:
        if key in context:
            ordered[key] = context[key]
    for key, value in context.items():
        if key not in ordered:
            ordered[key] = value
    return ordered


def _missing_snapshot(snapshot_id: str | None) -> str:
    """Envelope for a missing pinned snapshot (error) or an empty store."""
    if snapshot_id is not None:
        return json.dumps(
            {
                "status": "error",
                "error_code": "snapshot_not_found",
                "snapshot_id": snapshot_id,
                "message": (
                    "The requested immutable portfolio snapshot is unavailable "
                    "or incompatible with the current portfolio contract."
                ),
            },
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "status": "empty",
            "message": "No portfolio snapshot exists. Refresh the Portfolio page first.",
        },
        ensure_ascii=False,
    )


class PortfolioSummaryTool(BaseTool):
    """Expose the latest local portfolio snapshot as sanitized analysis context."""

    name = "portfolio_summary"
    description = (
        "Read anonymous broker and imported holdings, allocation, unrealized P/L, warnings and risk_xray_args. "
        "Failed sources are excluded (complete=false). Pin snapshot_id for consistent follow-ups. "
        "contract_positions gives signed USD exposure. Exclude from equity. Null means unknown. "
        "holdings.spot_times dates spot and FX rates independently of snapshot as_of. "
        "Refresh via Web Portfolio. No credentials, names, account or order numbers or paths. "
        "view=compact returns every ARS holding, country/type aggregates and cash from one snapshot. "
        "Quote daily_change verbatim. Its as_of dates the move, not the sync: call it today's only on that date; "
        "null means mixed sessions, see as_of_dates. session_started=false means no trading yet, not 0%. "
        "daily_contributors ranks top contributors and movers "
        "over all positions: never recompute either. "
        "Native accounts: when cash_semantics is present report settled_cash_ars, unsettled_signed_ars "
        "(negative = purchases awaiting debit) and economic_cash_ars instead of cash_native, which may include "
        "pending flows. unsettled_cash_native is pending settlement, neither a loss nor withdrawable. "
        "Unrealized ARS P/L is per position in holdings_native[].unrealized_pnl_native. "
        "Do not sum partial P/L as a canonical portfolio total."
    )
    catalog_summary = "Compare broker, Paper and Shadow accounts, explain holdings changes or attribute returns from an imported journal."
    parameters = {
        "type": "object",
        "properties": {
            "view": {
                "type": "string",
                "enum": ["extended", "compact"],
                "default": "extended",
                "description": "compact returns every holding, totals, cash and composition from one identified ARS-native snapshot; extended preserves the legacy analysis context.",
            },
            "history_limit": {
                "type": "integer", "minimum": 1, "maximum": 2000,
                "description": "Request the latest 1–2000 complete portfolio snapshots separately, oldest first. Null totals are FX gaps, or native_totals holds the unconverted value by currency. Value changes include flows and are not investment returns.",
            },
            "snapshot_id": {
                "type": "string",
                "description": "Exact immutable snapshot ID. Defaults to latest.",
            },
            "fx_csv": {
                "type": "string",
                "description": "User FX only. Native,target then prior close (or opening) and each session,rate in target per native. Multiple journals: join template pages with one header. Never infer.",
            },
            "statement_csv": {
                "type": "string",
                "description": "Optional user-supplied key,value rows for journal_version. Require start,end,currency,opening,cash_flow,asset_flow,dividends,fees,closing,closing_cash,positions (count), qty.SYMBOL per closing symbol. Optional daily,YYYY-MM-DD,closing,closing_cash[,cash_flow,asset_flow,dividends,fees] for every session with the same columns. Optional holdings,YYYY-MM-DD,count[,SYMBOL,qty] for every session. Alternatively valued,YYYY-MM-DD,count[,SYMBOL,qty,closing_market_value] for every session. Optional trades,YYYY-MM-DD,count[,SYMBOL,buy|sell,qty,gross,fees] per session, grouped per symbol and side before fees. Optional fills,YYYY-MM-DD,count[,SYMBOL,buy|sell,qty,unit_price,fee] per session, up to 8 decimals. Optional credits,YYYY-MM-DD,count[,SYMBOL,gross_dividend,fee] per session, up to 8 decimals. Keep identical fills and credits. Use 0 only for known empty days. Never mix holdings and valued or infer values.",
            },
            "page_cursor": {
                "type": "string",
                "description": "Repeat inputs with next_page_cursor until absent. Totals and risk_xray_args are global.",
            },
            "include_curve": {
                "type": "boolean",
                "description": "Page account_overview history (90 per account) or daily journal attribution. Opening + cash_flow + asset_flow + net (including FX) = nav. Combined starts at anchor close.",
            },
            "journal_versions": {
                "type": "array", "items": {"type": "string"},
                "description": "2–20 independent versions. Requires reporting_currency.",
            },
            "reporting_currency": {"type": "string", "description": "Combined journal currency, e.g. USD."},
            "detail_date": {"type": "string", "description": "Combined journal session YYYY-MM-DD after anchor for account and instrument attribution. Sum positions.net and cash_fx across all pages, counting cash_fx once."},
            "anchor": {"type": "string", "description": "Combined opening close, excluded from returns."},
            "journal_version": {
                "type": "string",
                "description": "Exact version from paper_account strategies. Reconcile imported journal P/L, dividends, fees, flows and time-weighted return.",
            },
            "start": {"type": "string", "description": "First journal session included (YYYY-MM-DD)."},
            "end": {"type": "string", "description": "Last journal session included (YYYY-MM-DD)."},
            "account_overview": {
                "type": "boolean",
                "description": "Compare anonymous accounts and same-environment broker exposure. Last five balances include flows, not returns. Currency weights exclude contracts. Cash by currency. Unpaid dividends are separate from cash. Shadow execution_coverage ratios use each book’s own gross turnover before fees.",
            },
            "change_currency": {
                "type": "string",
                "description": "Display currency for compare_from only. Defaults to USD. Other units use unsuffixed amounts. A native-currency portfolio compares only in its own currency.",
            },
            "compare_from": {
                "type": "string",
                "description": "Earlier snapshot ID or 'previous' for a value comparison. By alias. cash_effects splits FX and balances. margin_equity includes flows. Exclude contract_changes from totals. Never infer returns, trades or deposits from snapshots.",
            },
            "no_cache": {
                "type": "boolean",
                "description": (
                    "Force a fresh evaluation of the requested read instead of "
                    "using a run-scoped replay after context compaction. For "
                    "latest reads, use this when the portfolio may have been "
                    "refreshed and the task genuinely requires the newest snapshot."
                ),
                "default": False,
            },
            "target_weights": {
                "type": "object", "additionalProperties": {"type": "number"},
                "description": "Optional user-defined allocation fractions summing to 1, keyed by holdings canonical_id or CASH. Requires snapshot_id. Returns value-only proposals; never sends orders. Do not invent user targets.",
            },
        },
        "required": [],
    }
    repeatable = True
    is_readonly = True
    replay_after_compaction = True
    preserve_during_microcompact = True

    def execute(self, **kwargs: Any) -> str:
        """Return the sanitized portfolio context as a JSON envelope.

        Returns:
            A JSON string with ``status`` ``ok`` and the context, or ``empty``
            with a hint when no usable snapshot exists. The context's fields
            are reordered (never dropped or changed) so that a truncated
            result still carries the portfolio-level aggregates.
        """
        try:
            return self._summary(kwargs)
        except InvalidPortfolioScope as exc:
            return json.dumps({"status": "error", "error_code": "invalid_portfolio_scope", "message": str(exc)})
        except DuplicateConnectionId:
            return json.dumps({
                "status": "error", "error_code": "duplicate_connection_id",
                "message": "Ask the user to resolve duplicate IDs in the local connection center before retrying.",
            })

    def _summary(self, kwargs: dict[str, Any]) -> str:
        view = str(kwargs.pop("view", None) or "extended").strip().lower()
        if view not in {"extended", "compact"}:
            return json.dumps({"status": "error", "message": "Unsupported portfolio view"})
        if view == "compact":
            return self._compact(kwargs)
        currency = kwargs.get("change_currency", "USD")
        if "change_currency" in kwargs and (kwargs.get("compare_from") is None or not is_change_currency(currency)):
            return json.dumps({"status": "error", "message": "Use a supported change_currency with compare_from."})
        cursor = kwargs.get("page_cursor")
        curve = kwargs.get("include_curve", False)
        if not isinstance(curve, bool) or (curve and not (
            kwargs.get("journal_version") or kwargs.get("journal_versions") or kwargs.get("account_overview") is True
        )):
            return json.dumps({"status": "error", "message": "Use include_curve=true with a journal or account_overview=true."})
        if kwargs.get("history_limit") is not None:
            limit = kwargs["history_limit"]
            if type(limit) is not int or not 1 <= limit <= 2000:
                return json.dumps({"status": "error", "message": "Use an integer history_limit from 1 to 2000."})
            if any(kwargs.get(key) is not None for key in self.parameters["properties"]
                   if key not in {"history_limit", "page_cursor"}):
                return json.dumps({"status": "error", "message": "Request portfolio history separately."})
            history = PortfolioService().history(limit)
            return _portfolio_page({"status": "ok", "history": history, "observations": len(history),
                                    "includes_cash_flows": True}, cursor, kwargs)
        if any(kwargs.get(key) is not None for key in ("journal_versions", "reporting_currency", "anchor", "detail_date")):
            from src.portfolio.combined import combined_attribution

            if any(kwargs.get(k) is not None for k in (
                "journal_version", "snapshot_id", "compare_from", "target_weights", "statement_csv", "start",
            )) or kwargs.get("account_overview"):
                return json.dumps({"status": "error", "message": "Request combined journals separately."})
            try:
                result = combined_attribution(kwargs.get("journal_versions"), kwargs.get("reporting_currency"),
                                              detail_date=kwargs.get("detail_date"),
                                              anchor=kwargs.get("anchor"), through=kwargs.get("end"),
                                              fx_csv=kwargs.get("fx_csv"))
            except ValueError as exc:
                return json.dumps({"status": "error", "message": str(exc)})
            if result["status"] == "ok":
                rates = result.pop("rates")
                result["non_common_sessions"] = sum(bool(r["closed"]) for r in result["curve"])
                if not curve:
                    result.pop("curve")
                elif rates:
                    for point in result["curve"]:
                        point["rates"] = rates[point["date"]]
            return _portfolio_page(result, cursor, kwargs)
        if any(kwargs.get(key) is not None for key in ("journal_version", "start", "end", "statement_csv", "fx_csv")):
            from src.portfolio.attribution import journal_attribution

            if kwargs.get("account_overview") or any(
                kwargs.get(key) is not None for key in ("snapshot_id", "compare_from", "target_weights")
            ):
                return json.dumps({"status": "error", "message": "Request journal attribution separately."})
            try:
                report = journal_attribution(kwargs.get("journal_version"), kwargs.get("start"), kwargs.get("end"),
                                             statement_csv=kwargs.get("statement_csv"), fx_csv=kwargs.get("fx_csv"))
            except ValueError as exc:
                return json.dumps({"status": "error", "message": str(exc)})
            report["sessions"] = len(report["curve"])
            if not curve:
                report.pop("curve")
                if "translation" in report:
                    report["translation"].pop("curve")
            return _portfolio_page({"status": "ok", "attribution": report}, cursor, kwargs)
        raw_id = kwargs.get("snapshot_id")
        snapshot_id = None if raw_id is None else str(raw_id).strip()
        if kwargs.get("account_overview") is True:
            if kwargs.get("compare_from") is not None or kwargs.get("target_weights") is not None:
                return json.dumps({"status": "error", "message": "Request account_overview separately."})
            try:
                data = PortfolioService().accounts(snapshot_id, anonymize=True, paged_history=curve)
            except (DuplicateConnectionId, InvalidPortfolioScope):
                raise
            except ValueError:
                return json.dumps({"status": "error", "error_code": "snapshot_not_found"})
            return _portfolio_page({"status": "ok", **data}, cursor, kwargs)
        context = PortfolioService().analysis_context(snapshot_id=snapshot_id)
        if context is None:
            if cursor is not None:
                return json.dumps({"status": "error", "message": "Snapshot unavailable. Restart without page_cursor."})
            return _missing_snapshot(snapshot_id)
        result = {"status": "ok", "context": context}
        if kwargs.get("compare_from") is not None:
            baseline = str(kwargs["compare_from"]).strip()
            changes = PortfolioService().changes(context["snapshot_id"], None if baseline == "previous" else baseline, currency=currency)
            if changes.get("status") == "ok":
                for account in changes.get("accounts", []):
                    account.pop("opening", None)
                    account.pop("closing", None)
                    account.pop("opening_usd", None)
                    account.pop("closing_usd", None)
                rows = changes["positions"]
                for row in rows:
                    row.pop("opening_quantity", None)
                    row.pop("closing_quantity", None)
                    delta = row.pop("quantity_change")
                    row["quantity_direction"] = "increase" if delta > 0 else "decrease" if delta < 0 else "unchanged"
            result["changes"] = changes
        if kwargs.get("target_weights") is not None:
            if not snapshot_id:
                return json.dumps({"status": "error", "message": "target_weights requires snapshot_id"})
            try:
                proposal = PortfolioService().rebalance(snapshot_id, kwargs["target_weights"])
                result["proposal"] = proposal
                if context["display_currency"] != proposal["currency"]:
                    context["captured_currency"] = context["display_currency"]
                    context["display_currency"] = proposal["currency"]
                    context["totals"] = {**context["totals"], "display": proposal["display_total"]}
            except ValueError as exc:
                return json.dumps({"status": "error", "message": str(exc)})
        if context.get("holdings_native"):
            # Native rows feed identity checks and risk routing, so they are
            # delivered whole, aggregates first, instead of in USD row pages.
            if (contributors := _build_daily_contributors(context)) is not None:
                context = {**context, "daily_contributors": contributors}
            return json.dumps({**result, "context": _reorder_for_truncation_safety(context)}, ensure_ascii=False)
        return _portfolio_page(result, cursor, kwargs)

    @staticmethod
    def _compact(kwargs: dict[str, Any]) -> str:
        """Project one ARS-native snapshot into the result budget."""
        from src.portfolio.compact import CompactPortfolioError

        raw_id = kwargs.get("snapshot_id")
        snapshot_id = None if raw_id is None else str(raw_id).strip()
        pin = {} if snapshot_id is None else {"snapshot_id": snapshot_id}
        try:
            context = PortfolioService().compact_analysis_context(**pin)
        except CompactPortfolioError as exc:
            return json.dumps({"status": "error", "message": str(exc)})
        if context is None:
            return _missing_snapshot(snapshot_id)
        result = json.dumps({"status": "ok", "context": context}, ensure_ascii=False, separators=(",", ":"))
        if len(result) >= TOOL_RESULT_LIMIT:
            return json.dumps(
                {
                    "status": "error",
                    "message": "Compact portfolio exceeds the tool result budget; no holdings were omitted.",
                }
            )
        return result
