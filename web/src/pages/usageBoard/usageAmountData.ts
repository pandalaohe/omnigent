import type { UsageAmount, UsageTotals } from "./usageActivityData";
import { formatCount, formatMoney, formatTileAmount } from "./usageBoardFormat";
import type { UsageTipModel } from "./UsageTip";

/**
 * Money (two decimals) or tokens (three significant digits). `compact` is for
 * constrained cells: money from six integer digits becomes `$123.45K`.
 */
export function usageFigure(totals: UsageTotals, tokens: boolean, compact = false): string {
  if (!tokens) {
    const cost = totals.cost_usd ?? (totals.unpriced > 0 ? 0 : null);
    return compact && cost !== null ? formatTileAmount(cost, "USD") : formatMoney(cost);
  }
  if (totals.tokens === null) return "—";
  return formatCount(totals.tokens);
}
export function amountTip(
  amount: Pick<UsageAmount, "span" | "mark" | "totals">,
  total = false,
): UsageTipModel {
  const rows: UsageTipModel["rows"] = [];
  if (amount.mark === "~")
    rows.push({ label: "Estimates", value: total ? "Left out of total" : "List-price estimate" });
  if (amount.totals.unpriced)
    rows.push({ label: "Unpriced rows", value: String(amount.totals.unpriced) });
  if (amount.span.approx)
    rows.push({
      label: "Counted from",
      value: new Date(amount.span.counted_from * 1000).toLocaleString("en-US", {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      }),
    });
  if (amount.totals.cost_coverage_pct !== null && amount.totals.cost_coverage_pct < 100)
    rows.push({
      label: "Covers",
      value: `${Math.round(amount.totals.cost_coverage_pct)}% of cost`,
    });
  if (amount.totals.cost_usd !== null && Math.abs(amount.totals.cost_usd) >= 1e5)
    rows.push({ label: "Exact", value: formatMoney(amount.totals.cost_usd) });
  if (!rows.length) rows.push({ label: "Basis", value: "Metered usage" });
  return { title: "Usage amount", rows };
}
