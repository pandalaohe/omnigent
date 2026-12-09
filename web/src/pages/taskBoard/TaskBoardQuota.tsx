import { ArrowDownIcon, ArrowUpIcon } from "lucide-react";
import type { UsageAccountView, UsageWindowView } from "@/pages/usageBoard/usageBoardData";
import { quotaSourceRejectionLabel } from "@/pages/usageBoard/usageBoardFormat";
import { QUOTA_ORDER_LIMIT } from "./taskBoardPreferences";
import { formatDate, formatNumber, t } from "./taskBoardText";

export const quotaWindows = (account: UsageAccountView) =>
  account.windows.filter(
    (window) =>
      !window.past_reset &&
      !["paused", "stale"].includes(window.state) &&
      window.percent_used != null,
  );
export const quotaReading = (account: UsageAccountView) =>
  [...quotaWindows(account)].sort((a, b) => b.percent_used! - a.percent_used!)[0];
/** Readable accounts: the user's order first, then the rest by their fullest window. */
export function quotaAccounts(accounts: UsageAccountView[], order: string[]) {
  const live = accounts
    .filter(
      (account) =>
        account.freshness === "fresh" && account.state !== "paused" && quotaReading(account),
    )
    .sort((a, b) => quotaReading(b)!.percent_used! - quotaReading(a)!.percent_used!);
  return [
    ...order.flatMap((id) => live.filter((account) => account.id === id)),
    ...live.filter((account) => !order.includes(account.id)),
  ];
}
export const windowLabel = (window: UsageWindowView) =>
  window.window_minutes != null
    ? window.window_minutes >= 1440
      ? `${formatNumber(window.window_minutes / 1440)}d`
      : `${formatNumber(window.window_minutes / 60)}h`
    : window.label || window.id;
export const resetLabel = (window: UsageWindowView) =>
  window.resets_at == null
    ? undefined
    : formatDate(window.resets_at * 1000, {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
export const quotaPercent = (window: UsageWindowView) =>
  `${formatNumber(window.percent_used!, { maximumFractionDigits: 2 })}%`;
export function BoardMeter({ value, warm, hot }: { value: number; warm?: boolean; hot?: boolean }) {
  return (
    <i className={`tb-meter ${hot ? "hot" : warm ? "warm" : ""}`}>
      <u style={{ width: `${Math.max(0, Math.min(100, value))}%` }} />
    </i>
  );
}
/** Accounts without a usable reading, each with the reason shown on the board. */
export function quotaUnreadable(accounts: UsageAccountView[]) {
  const readable = new Set(quotaAccounts(accounts, []).map((account) => account.id));
  return accounts
    .filter((account) => !readable.has(account.id))
    .map((account) => ({
      account,
      reason:
        quotaSourceRejectionLabel(account) ??
        t(account.state === "paused" ? "quota.paused" : "quota.stale"),
    }));
}
/** Swap one shown account with its neighbour; ids not shown now keep their place after the shown ones. */
export function moveQuotaOrder(order: string[], shown: string[], id: string, step: -1 | 1) {
  const next = [...shown];
  const from = next.indexOf(id),
    to = from + step;
  if (from >= 0 && to >= 0 && to < next.length) [next[from], next[to]] = [next[to], next[from]];
  return [...next, ...order.filter((item) => !shown.includes(item))].slice(0, QUOTA_ORDER_LIMIT);
}
/** The moved row re-renders in a new place; keep focus on the arrow that moved it. */
function keepFocus(button: HTMLButtonElement) {
  requestAnimationFrame(() => {
    if (button.isConnected && !button.disabled) button.focus();
  });
}
export function QuotaMoveButtons({
  name,
  first,
  last,
  onMove,
}: {
  name: string;
  first: boolean;
  last: boolean;
  onMove: (step: -1 | 1) => void;
}) {
  return (
    <span className="tb-quota-move">
      <button
        type="button"
        aria-label={t("quota.moveUp", { name })}
        disabled={first}
        onClick={(event) => {
          keepFocus(event.currentTarget);
          onMove(-1);
        }}
      >
        <ArrowUpIcon className="size-3.5" aria-hidden="true" />
      </button>
      <button
        type="button"
        aria-label={t("quota.moveDown", { name })}
        disabled={last}
        onClick={(event) => {
          keepFocus(event.currentTarget);
          onMove(1);
        }}
      >
        <ArrowDownIcon className="size-3.5" aria-hidden="true" />
      </button>
    </span>
  );
}
