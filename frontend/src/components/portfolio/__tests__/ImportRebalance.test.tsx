import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { ExtraEtfImport } from "../ExtraEtfImport";
import { RebalanceProposal } from "../RebalanceProposal";
import { api, type PortfolioSnapshot } from "@/lib/api";
import i18n from "@/i18n";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, api: { ...actual.api, importExtraEtf: vi.fn(), proposePortfolioRebalance: vi.fn(), getPortfolioNativeAllocation: vi.fn(), getRebalanceTargets: vi.fn(), saveRebalanceTargets: vi.fn(), clearRebalanceTargets: vi.fn() } };
});
const unsaved = { revision: 0, updated_at: null, target_weights: {}, symbols: {} };
beforeEach(async () => {
  vi.clearAllMocks(); await i18n.changeLanguage("en");
  vi.mocked(api.getRebalanceTargets).mockResolvedValue({ status: "ok", targets: unsaved });
});

it("imports with the file's mtime and user-confirmed count and freshness", async () => {
  vi.mocked(api.importExtraEtf).mockResolvedValue({ status: "ok", import: { id: "extraetf-a" } });
  const reload = vi.fn().mockResolvedValue(undefined);
  render(<ExtraEtfImport onImported={reload} />);
  const file = new File(["original CSV"], "holdings.csv", { type: "text/csv", lastModified: 1791800000000 });
  Object.defineProperty(file, "text", { value: async () => "original CSV" });
  fireEvent.change(screen.getByLabelText("Investments CSV"), { target: { files: [file] } });
  fireEvent.change(screen.getByLabelText("Account label"), { target: { value: "My export" } });
  fireEvent.change(screen.getByLabelText(/Expected holdings count/), { target: { value: "27" } });
  fireEvent.change(screen.getByLabelText(/Maximum file age/), { target: { value: "3" } });
  fireEvent.submit(screen.getByRole("button", { name: "Import file" }).closest("form")!);
  await waitFor(() => expect(reload).toHaveBeenCalledOnce());
  expect(api.importExtraEtf).toHaveBeenCalledWith({ csv_text: "original CSV", label: "My export", source_mtime: new Date(file.lastModified).toISOString(), expected_positions: 27, max_age_days: 3 });
  expect(screen.getByRole("status")).toHaveTextContent("then save and refresh");
});

it("pins a proposal to the shown snapshot and invalidates it when targets change", async () => {
  const snapshot = { snapshot_id: "shown", display_currency: "EUR", complete: true, combined_holdings: [{ canonical_id: "ISIN:IE00B4L5Y983", symbol: "IE00B4L5Y983", market_value_usd: 100 }] } as PortfolioSnapshot;
  vi.mocked(api.proposePortfolioRebalance).mockResolvedValue({ status: "ok", proposal: { mode: "proposal_only", snapshot_id: "shown", currency: "EUR", rows: [{ canonical_id: "ISIN:IE00B4L5Y983", current_value: 100, target_value: 60, change_value: -40 }] } });
  render(<RebalanceProposal snapshot={snapshot} />);
  fireEvent.click(screen.getByText("Allocation proposal"));
  fireEvent.change(screen.getByLabelText("ISIN:IE00B4L5Y983 target (%)"), { target: { value: "60" } });
  fireEvent.change(screen.getByLabelText("CASH target (%)"), { target: { value: "40" } });
  fireEvent.click(screen.getByRole("button", { name: "Calculate proposal" }));
  await screen.findByText("-€40.00");
  expect(api.proposePortfolioRebalance).toHaveBeenCalledWith("shown", { "ISIN:IE00B4L5Y983": 0.6, CASH: 0.4 });
  fireEvent.change(screen.getByLabelText("CASH target (%)"), { target: { value: "20" } });
  expect(screen.queryByText("-€40.00")).not.toBeInTheDocument();
});

it("offers native holdings by identity and shows weights in their own currency", async () => {
  const snapshot = { snapshot_id: "native", display_currency: "CLP", complete: true, combined_holdings: [],
    totals: { usd: 0, cny: 0, native_by_currency: { CLP: 1000 } } } as unknown as PortfolioSnapshot;
  vi.mocked(api.getPortfolioNativeAllocation).mockResolvedValue({ status: "ok", snapshot_id: "native", currency: "CLP",
    total: 1000, cash: 250, cash_weight: 0.25, accounts: [],
    holdings: [{ canonical_id: "ISIN:XX0000000001", symbol: "AAA", asset_class: "EQUITY", value: 750, weight: 0.75 }],
    asset_classes: [{ asset_class: "EQUITY", value: 750, weight: 0.75 }, { asset_class: "cash", value: 250, weight: 0.25 }] });
  vi.mocked(api.proposePortfolioRebalance).mockResolvedValue({ status: "ok", proposal: { mode: "proposal_only", snapshot_id: "native",
    currency: "CLP", valuation_basis: "native", limitations: ["No orders are generated."],
    rows: [{ canonical_id: "ISIN:XX0000000001", symbol: "AAA", current_value: 750, target_value: 500, change_value: -250, current_weight: 0.75, target_weight: 0.5 },
           { canonical_id: "CASH", symbol: "CASH", current_value: 250, target_value: 500, change_value: 250, current_weight: 0.25, target_weight: 0.5 }] } });
  render(<RebalanceProposal snapshot={snapshot} />);
  fireEvent.click(screen.getByText("Allocation proposal"));
  fireEvent.change(await screen.findByLabelText("AAA target (%)"), { target: { value: "50" } });
  fireEvent.change(screen.getByLabelText("Cash target (%)"), { target: { value: "50" } });
  fireEvent.click(screen.getByRole("button", { name: "Calculate proposal" }));
  await screen.findByText("No orders are generated.");
  expect(screen.getByRole("cell", { name: "Cash" })).toBeVisible();
  expect(screen.queryByText("CASH")).toBeNull();
  expect(api.getPortfolioNativeAllocation).toHaveBeenCalledWith("native");
  expect(api.proposePortfolioRebalance).toHaveBeenCalledWith("native", { "ISIN:XX0000000001": 0.5, CASH: 0.5 });
  expect(screen.getByText("Current weight")).toBeVisible();
  expect(screen.getAllByText("50%")).toHaveLength(2);
});

it("explains a native snapshot that cannot be analyzed and disables the proposal", async () => {
  const snapshot = { snapshot_id: "native", complete: true, combined_holdings: [], totals: { usd: 0, cny: 0, native_by_currency: { ARS: 1 } } } as unknown as PortfolioSnapshot;
  vi.mocked(api.getPortfolioNativeAllocation).mockResolvedValue({ status: "unavailable", reason: "Every holding must be identified and priced." });
  render(<RebalanceProposal snapshot={snapshot} />);
  fireEvent.click(screen.getByText("Allocation proposal"));
  expect(await screen.findByRole("alert")).toHaveTextContent("identified and priced");
  await waitFor(() => expect(screen.getByRole("button", { name: "Calculate proposal" })).toBeDisabled());
});

it("restores saved targets, names those no longer held, and saves with the revision it read", async () => {
  const snapshot = { snapshot_id: "native", display_currency: "CLP", complete: true, combined_holdings: [],
    totals: { usd: 0, cny: 0, native_by_currency: { CLP: 1000 } } } as unknown as PortfolioSnapshot;
  vi.mocked(api.getPortfolioNativeAllocation).mockResolvedValue({ status: "ok", snapshot_id: "native", currency: "CLP",
    total: 1000, cash: 250, cash_weight: 0.25, accounts: [], asset_classes: [],
    holdings: [{ canonical_id: "ISIN:XX0000000001", symbol: "AAA", asset_class: "EQUITY", value: 750, weight: 0.75 }] });
  vi.mocked(api.getRebalanceTargets).mockResolvedValue({ status: "ok", targets: { revision: 3, updated_at: "2026-12-01T12:00:00Z",
    target_weights: { "ISIN:XX0000000001": 0.07, "ISIN:SOLD": 0.93 }, symbols: { "ISIN:XX0000000001": "AAA", "ISIN:SOLD": "OLD" } } });
  vi.mocked(api.saveRebalanceTargets).mockResolvedValue({ status: "ok", targets: { revision: 4, updated_at: "2026-12-02T12:00:00Z",
    target_weights: { "ISIN:XX0000000001": 0.07, CASH: 0.93 }, symbols: {} } });
  vi.mocked(api.clearRebalanceTargets).mockResolvedValue({ status: "ok", targets: { ...unsaved, revision: 5 } });
  render(<RebalanceProposal snapshot={snapshot} />);
  fireEvent.click(screen.getByText("Allocation proposal"));
  expect(await screen.findByLabelText("AAA target (%)")).toHaveValue(7);
  expect(screen.getByRole("note")).toHaveTextContent("OLD");
  fireEvent.change(screen.getByLabelText("Cash target (%)"), { target: { value: "93" } });
  fireEvent.click(screen.getByRole("button", { name: "Save targets" }));
  await waitFor(() => expect(screen.queryByRole("note")).toBeNull());
  const [id, weights, revision] = vi.mocked(api.saveRebalanceTargets).mock.calls[0];
  expect([id, revision, Object.keys(weights)]).toEqual(["native", 3, ["ISIN:XX0000000001", "CASH"]]);
  expect(weights.CASH).toBeCloseTo(0.93);
  expect(api.proposePortfolioRebalance).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Clear saved targets" }));
  await waitFor(() => expect(screen.getByLabelText("AAA target (%)")).toHaveValue(null));
  expect(api.clearRebalanceTargets).toHaveBeenCalledWith(4);
});
