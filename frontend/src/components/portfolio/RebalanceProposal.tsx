import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { api, ApiError, type NativeAllocation, type PortfolioSnapshot, type RebalanceProposal as Proposal, type SavedTargets } from "@/lib/api";

/** A snapshot whose sources report only their own currency has no USD holdings to combine. */
function isNative(snapshot: PortfolioSnapshot) {
  return !snapshot.combined_holdings?.length && Object.keys(snapshot.totals?.native_by_currency ?? {}).length > 0;
}

const reasons = ["snapshot", "currency", "reconcile", "unpriced", "negative", "classification", "sum", "changed", "unreadable", "identity"] as const;
const limits = ["no_orders", "native_units", "pending_cash"] as const;

/** Saved fractions as editable percentages, without binary noise such as 7.000000000000001. */
function percentages(saved: SavedTargets) {
  return Object.fromEntries(Object.entries(saved.target_weights).map(([id, weight]) => [id, String(Number((weight * 100).toFixed(8)))]));
}

/** Value-only drift analysis against the exact snapshot shown to the user. */
export function RebalanceProposal({ snapshot }: { snapshot: PortfolioSnapshot }) {
  const { t, i18n } = useTranslation();
  const [targets, setTargets] = useState<Record<string, string>>({});
  const [proposal, setProposal] = useState<Proposal | null>(null);
  const [allocation, setAllocation] = useState<NativeAllocation | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState<SavedTargets | null>(null);
  const native = isNative(snapshot);
  // The server names each known cause; anything else keeps its original text.
  const explain = (code: string | null | undefined, message: string) => {
    const known = reasons.find((key) => key === code);
    return known ? t(`portfolio.rebalance.errors.${known}`) : message;
  };
  const failure = (cause: unknown) => explain(cause instanceof ApiError ? cause.code?.replace(/^allocation_/, "") : null,
    cause instanceof Error ? cause.message : String(cause));
  useEffect(() => {
    setTargets({}); setProposal(null); setError(""); setAllocation(null); setSaved(null);
    let live = true;
    api.getRebalanceTargets(snapshot.snapshot_id).then(
      ({ targets: stored }) => {
        if (!live) return;
        setSaved(stored);
        // Never replace what the user already typed while this was loading.
        setTargets((typed) => Object.keys(typed).length ? typed : percentages(stored));
      },
      (cause) => { if (live) setError(failure(cause)); },
    );
    return () => { live = false; };
  }, [snapshot.snapshot_id]);
  useEffect(() => {
    if (!native) return;
    let live = true;
    api.getPortfolioNativeAllocation(snapshot.snapshot_id).then(
      (result) => { if (live) setAllocation(result); },
      (cause) => { if (live) setAllocation({ status: "unavailable", reason: failure(cause) }); },
    );
    return () => { live = false; };
  }, [native, snapshot.snapshot_id]);
  const held = native
    ? allocation?.status === "ok" ? allocation.holdings : []
    : (snapshot.combined_holdings ?? []).flatMap((row) => row.canonical_id ? [{ canonical_id: row.canonical_id, symbol: row.symbol ?? row.canonical_id, asset_class: null as string | null | undefined, weight: undefined as number | undefined }] : []);
  const ids = [...held.map((row) => row.canonical_id), "CASH"];
  const labels = Object.fromEntries(held.map((row) => [row.canonical_id, row]));
  const cashName = t("portfolio.rebalance.cash");
  const nativeName = (id: string, symbol?: string | null) => id === "CASH" ? cashName : symbol ?? labels[id]?.symbol ?? id;
  const currency = proposal?.currency ?? (native && allocation?.status === "ok" ? allocation.currency : snapshot.display_currency ?? "USD");
  const money = (value: number) => new Intl.NumberFormat(i18n.language, { style: "currency", currency, maximumFractionDigits: 2 }).format(value);
  const percent = (value: number | undefined) => value == null ? "—" : new Intl.NumberFormat(i18n.language, { style: "percent", maximumFractionDigits: 2 }).format(value);
  const ready = !native || allocation?.status === "ok";
  const weights = () => Object.fromEntries(ids.map((id) => [id, Number(targets[id] || 0) / 100]));
  // Saved percentages are never redistributed: name what changed and let the owner decide.
  const kept = Object.keys(saved?.target_weights ?? {});
  const sold = ready ? kept.filter((id) => !ids.includes(id) && saved!.target_weights[id] > 0) : [];
  const added = ready && kept.length ? ids.filter((id) => !kept.includes(id) && !targets[id]) : [];
  const store = async (write: () => Promise<{ targets: SavedTargets }>) => {
    setBusy(true); setError("");
    try {
      const { targets: stored } = await write();
      setSaved(stored); setTargets(percentages(stored)); setProposal(null);
    } catch (cause) { setError(failure(cause)); }
    finally { setBusy(false); }
  };
  return <details className="rounded-xl border bg-card p-5">
    <summary className="cursor-pointer font-semibold">{t("portfolio.rebalance.title")}</summary>
    <p className="my-3 text-sm text-muted-foreground">{t("portfolio.rebalance.hint")}</p>
    {native && allocation?.status === "ok" && <p className="mb-3 text-xs text-muted-foreground">
      {t("portfolio.rebalance.native", { currency: allocation.currency })}{" "}
      {allocation.asset_classes.map((row) => `${row.asset_class === "cash" ? t("portfolio.rebalance.cash") : row.asset_class} ${percent(row.weight)}`).join(" · ")}
    </p>}
    {native && allocation?.status === "unavailable" && <p role="alert" className="mb-3 text-sm text-danger">{explain(allocation.reason_code, allocation.reason)}</p>}
    <form onSubmit={async (event) => {
      event.preventDefault(); setBusy(true); setError(""); setProposal(null);
      try {
        const response = await api.proposePortfolioRebalance(snapshot.snapshot_id, weights());
        setProposal(response.proposal);
      } catch (cause) { setError(failure(cause)); }
      finally { setBusy(false); }
    }}>
      <div className="grid max-h-80 gap-2 overflow-y-auto sm:grid-cols-2 lg:grid-cols-3">{ids.map((id) => <label key={id} className="flex items-center justify-between gap-2 rounded-md border p-2 text-sm">
        <span className="break-all" dir="ltr">{native && labels[id] ? <>{labels[id].symbol} <span className="text-xs text-muted-foreground">{labels[id].asset_class} · {percent(labels[id].weight)}</span></>
          : native && id === "CASH" ? <>{cashName}{allocation?.status === "ok" && <span className="text-xs text-muted-foreground"> · {percent(allocation.cash_weight)}</span>}</> : id}</span>
        <input aria-label={t("portfolio.rebalance.target", { id: native ? nativeName(id) : id })} type="number" min="0" max="100" step="any" value={targets[id] ?? ""} disabled={busy || !ready} onChange={(event) => { setTargets({ ...targets, [id]: event.target.value }); setProposal(null); }} className="w-24 rounded border bg-background p-2" placeholder="0 %" /></label>)}</div>
      <button disabled={busy || !snapshot.complete || !ready || (!native && !snapshot.combined_holdings)} className="my-3 rounded-md border px-4 py-2 text-sm disabled:opacity-50">{t("portfolio.rebalance.generate")}</button>
      {saved && <>
        <button type="button" disabled={busy || !snapshot.complete || !ready} onClick={() => store(() => api.saveRebalanceTargets(snapshot.snapshot_id, weights(), saved.revision))} className="mx-2 my-3 rounded-md border px-4 py-2 text-sm disabled:opacity-50">{t("portfolio.rebalance.save")}</button>
        {Object.keys(saved.target_weights).length > 0 && <button type="button" disabled={busy} onClick={() => store(() => api.clearRebalanceTargets(snapshot.snapshot_id, saved.revision))} className="my-3 rounded-md px-4 py-2 text-sm text-muted-foreground underline disabled:opacity-50">{t("portfolio.rebalance.clear")}</button>}
      </>}
    </form>
    {saved?.updated_at && Object.keys(saved.target_weights).length > 0 && <p className="text-xs text-muted-foreground">{t("portfolio.rebalance.saved", { time: new Date(saved.updated_at).toLocaleString(i18n.language) })}</p>}
    {sold.length > 0 && <p role="note" className="text-sm">{t("portfolio.rebalance.sold", { symbols: sold.map((id) => saved?.symbols[id] ?? id).join(", ") })}</p>}
    {added.length > 0 && <p role="note" className="text-sm">{t("portfolio.rebalance.added", { symbols: added.map((id) => nativeName(id)).join(", ") })}</p>}
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {proposal && <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr><th className="text-start">{t("portfolio.holdings.colSymbol")}</th>{proposal.valuation_basis === "native" && <><th>{t("portfolio.rebalance.currentWeight")}</th><th>{t("portfolio.rebalance.targetWeight")}</th></>}<th>{t("portfolio.rebalance.current")}</th><th>{t("portfolio.rebalance.targetValue")}</th><th>{t("portfolio.rebalance.change")}</th></tr></thead><tbody>{proposal.rows.map((row) => <tr key={row.canonical_id}><td className="py-2" dir="ltr">{proposal.valuation_basis === "native" ? nativeName(row.canonical_id, row.symbol) : row.canonical_id}</td>{proposal.valuation_basis === "native" && <><td className="text-center">{percent(row.current_weight)}</td><td className="text-center">{percent(row.target_weight)}</td></>}<td className="text-center">{money(row.current_value)}</td><td className="text-center">{money(row.target_value)}</td><td className="text-center">{money(row.change_value)}</td></tr>)}</tbody></table>
      {proposal.valuation_basis === "native" ? <ul className="mt-2 list-disc ps-5 text-xs text-muted-foreground">{proposal.limitations?.map((text, index) => {
        const known = limits.find((key) => key === proposal.limitation_codes?.[index]);
        return <li key={text}>{known ? t(`portfolio.rebalance.limits.${known}`, { currency }) : text}</li>;
      })}</ul>
        : <p className="mt-2 text-xs text-muted-foreground">{t("portfolio.rebalance.hint")}</p>}</div>}
  </details>;
}
