// Usage board reads: one owner-scoped overview, polled while the page is
// visible. The wire shape is the server's own view contract
// (``omnigent/usage/contract.py``), read as-is so a field the server adds
// arrives without a mapping to keep in step.

import { keepPreviousData, useQuery } from "@tanstack/react-query";

import { authenticatedFetch } from "@/lib/identity";

export interface UsageWindowView {
  id: string;
  kind: string;
  label: string | null;
  group: string | null;
  percent_used: number | null;
  remaining_pct: number | null;
  window_minutes: number | null;
  resets_at: number | null;
  time_left_s: number | null;
  elapsed_pct?: number | null;
  pace_pct: number | null;
  state: string;
  ahead_pts: number | null;
  used_value: number | null;
  limit_value: number | null;
  unit: string | null;
  past_reset: boolean;
}

export interface UsageHostView {
  host_id: string;
  name: string;
  read_at: number | null;
  observed_at?: number | null;
  freshness?: "fresh" | "old" | "none" | null;
  windows: UsageWindowView[];
}

export interface UsageAccountMark {
  provider_refusal?: {
    source: string;
    observed_at: number;
    resets_at: number | null;
  };
  level?: string;
  requests?: number;
  failed?: number;
  rate?: number;
}

export interface UsageAccountPeriod {
  start: number;
  days: number;
  moved_from: number | null;
}

export interface UsageGroupMemberView {
  id: string;
  kind: "account" | "inline";
  label: string;
  status: "available" | "exhausted" | "held" | "unread" | "disabled";
  is_pick?: boolean;
  pick_disagrees?: boolean;
  available_at?: number | null;
  state?: string | null;
  pace_pct?: number | null;
  deciding_window?: string | null;
  resets_at?: number | null;
  remaining_pct?: number | null;
  advisory?: string | null;
  windows: UsageWindowView[];
}

export interface UsageAccountGroupView {
  bucket?: string | null;
  total: number;
  usable: number;
  pick: string | null;
  pick_source?: "router" | "soonest_reset" | null;
  pick_disagrees?: boolean;
  next_available_at?: number | null;
  declared_by?: "router" | "user" | "import";
  source?: string | null;
  members: UsageGroupMemberView[];
}

export interface UsageAccountView {
  id: string;
  kind: "native" | "account";
  display_name: string;
  plan: string | null;
  band: string | null;
  product: string | null;
  details_url: string | null;
  renews_at: number | null;
  state: string;
  reason: string | null;
  quota_source_rejection?: { last_valid_at: number | null; reason: string | null } | null;
  deciding_window: string | null;
  pace_pct: number | null;
  read_at: number | null;
  age_s: number | null;
  freshness: "fresh" | "old" | "none";
  mark: UsageAccountMark | null;
  period: UsageAccountPeriod | null;
  windows: UsageWindowView[];
  hosts: UsageHostView[];
  models?: { id: string }[];
  balances?: UsageBalance[];
  balance_read_at?: number | null;
  balance_freshness?: "fresh" | "old" | "none";
  last_activity_at?: number | null;
  source_type?: string | null;
  source?: string | null;
  source_at?: number | null;
  group?: UsageAccountGroupView | null;
  member_of?: string[];
}

export interface UsageBalance {
  id: string;
  label?: string | null;
  group?: string | null;
  remaining: number;
  unit: string;
  usd_per_unit?: number | null;
  note?: string | null;
  expires_at?: number | null;
}

export interface UsageAttention {
  account_id: string;
  severity: "critical" | "warning";
  reasons: ("over_90" | "over_70" | "fast_pace" | "stale_report" | "rejected")[];
  window_id: string | null;
  used_pct: number | null;
  reset_at: number | null;
}

export interface UsageOverview {
  schema_version: number;
  generated_at: number;
  tiers: { tight_below_pct?: number; low_below_pct?: number; floor_pct?: number | null };
  accounts: UsageAccountView[];
  agents: Record<string, Record<string, unknown>>;
  attention?: UsageAttention[];
}

/** One in-flight poll interval; the page refetches only while visible. */
export const USAGE_BOARD_POLL_MS = 60_000;

export class UsageBoardUnavailableError extends Error {
  constructor() {
    super("The usage module is off on this server.");
    this.name = "UsageBoardUnavailableError";
  }
}

async function readOverview(signal: AbortSignal): Promise<UsageOverview> {
  const response = await authenticatedFetch("/v1/me/usage", { signal });
  if (response.status === 404) throw new UsageBoardUnavailableError();
  if (!response.ok) {
    throw new Error(`Usage read failed (${response.status})`);
  }
  return (await response.json()) as UsageOverview;
}

export function useUsageOverview(enabled: boolean, live = true) {
  return useQuery({
    queryKey: ["usageBoard", "overview"],
    queryFn: ({ signal }) => readOverview(signal),
    enabled,
    // Poll while the tab is visible; a hidden tab keeps the last reading and
    // refetches once when it comes back.
    refetchInterval: live
      ? () => (document.visibilityState === "visible" ? USAGE_BOARD_POLL_MS : false)
      : false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: live,
    placeholderData: keepPreviousData,
    staleTime: live ? 15_000 : 300_000,
    retry: false,
  });
}

/** Archive one reported account without deleting stored history. */
export async function archiveUsageAccount(accountId: string, reason?: string): Promise<void> {
  const query = reason ? `?reason=${encodeURIComponent(reason)}` : "";
  const response = await authenticatedFetch(
    `/v1/me/usage/accounts/${encodeURIComponent(accountId)}/archive${query}`,
    { method: "POST" },
  );
  if (!response.ok && response.status !== 404) {
    throw new Error(`Could not archive the account (${response.status})`);
  }
}

/** Remove one reported account, with its reading. Native tiles have none. */
export async function deleteUsageAccount(accountId: string): Promise<void> {
  const response = await authenticatedFetch(
    `/v1/me/usage/accounts/${encodeURIComponent(accountId)}`,
    { method: "DELETE" },
  );
  if (!response.ok && response.status !== 404) {
    throw new Error(`Could not remove the account (${response.status})`);
  }
}
