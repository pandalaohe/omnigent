import { useQuery } from "@tanstack/react-query";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { usageJson } from "./usagePriceSourceData";
import { usageRangeQuery } from "./UsageRangeControl";
import { USAGE_BOARD_POLL_MS } from "./usageBoardData";

export interface UsageTotals {
  last_at?: number | null;
  partial_rows?: number;
  cost_usd: number | null;
  counted_cost_usd: number;
  tokens: number | null;
  unpriced: number;
  per_million: number | null;
  covered_cost_usd: number;
  covered_tokens: number;
  cost_coverage_pct: number | null;
  tokens_complete: boolean;
  requests: number | null;
  failed: number | null;
  failure_pct: number | null;
  reasons: Record<string, number>;
  /** Same figures restricted to billable rows, for the board total. */
  metered?: UsageTotals;
}
export interface UsageSpan {
  requested_from: number;
  counted_from: number;
  until: number;
  approx: boolean;
}
export interface UsageAmount {
  span: UsageSpan;
  mark: "~" | "≥" | "≈" | null;
  totals: UsageTotals;
  series: ({ at: number } & UsageTotals)[];
  fee_per_million?: number | null;
}
export interface ProjectedUsageChart {
  bucket_unit: "hour" | "day";
  tz: string;
  mark: UsageAmount["mark"];
  previous_mark: UsageAmount["mark"];
  money: ProjectedUsagePoint[];
  tokens: ProjectedUsagePoint[];
}
export interface ProjectedUsagePoint {
  at: number;
  now: number | null;
  previous: number | null;
  bucket: number | null;
  now_incomplete?: boolean;
  previous_incomplete?: boolean;
  bucket_incomplete?: boolean;
}
export interface UsageAccountActivity extends UsageAmount {
  account: string;
  previous: UsageAmount | null;
  chart?: ProjectedUsageChart | null;
  models?: UsageModelActivity[];
  hosts?: UsageHostActivity[];
  chart_fee?: number | null;
}
export interface UsageModelActivity extends UsageTotals {
  model: string;
  cost_share_pct?: number | null;
}
export interface UsageHostActivity extends UsageTotals {
  host_id: string;
  share_pct?: number | null;
}
export interface UsageBoardActivity extends Pick<UsageAmount, "span" | "mark" | "totals"> {
  chart?: ProjectedUsageChart | null;
  models: UsageModelActivity[];
  hosts: UsageHostActivity[];
}
export interface UsageActivity {
  generated_at: number;
  range: string;
  tz: string;
  accounts: UsageAccountActivity[];
  board?: UsageBoardActivity | null;
}
export interface UsageIssues {
  failures: ({ account: string } & UsageTotals)[];
  unpriced_models: ({ account: string; model: string } & UsageTotals)[];
  source_reports: { account: string; kind: string; at: number }[];
  price_source?: { at: number; error: string }[];
}

export function useUsageActivity(
  account?: string,
  enabled = true,
  range?: Parameters<typeof usageRangeQuery>[0],
  chart = false,
  boardAccounts?: readonly string[],
) {
  return useUsageRead<UsageActivity>("activity", account, enabled, range, chart, boardAccounts);
}

/** Every detail consumer uses the same proven pool cohort, including its prior. */
export function useUsageAccountActivity(
  account: string,
  focus: string | null,
  enabled = true,
  range?: Parameters<typeof usageRangeQuery>[0],
  chart = false,
) {
  const board = useUsageContextPreferences().board;
  const parent = useUsageActivity(account, enabled && !focus, range, chart);
  const params = usageRangeQuery(range ?? board.range ?? { key: "d7" });
  params.set("account", account);
  params.set("include_previous", "true");
  if (focus) params.set("detail_pool", focus);
  if (chart && focus) params.set("chart_pool", focus);
  const pool = useQuery({
    queryKey: ["usageBoard", "accountPoolActivity", params.toString(), focus],
    enabled: enabled && !!focus,
    queryFn: async (): Promise<UsageActivity> => {
      const data = await usageJson<DetailAnalysis>(`analysis?${params}`);
      const amount = data.pool_activity;
      return {
        generated_at: data.generated_at,
        range: params.get("range")!,
        tz: params.get("tz")!,
        accounts: amount
          ? [{ ...amount, previous: data.previous?.pool_activity ?? null, chart: data.pool_chart }]
          : [],
      };
    },
    retry: false,
    refetchInterval: () => (document.visibilityState === "visible" ? USAGE_BOARD_POLL_MS : false),
    refetchOnWindowFocus: true,
  });
  return focus ? pool : parent;
}
export function useUsageIssues(account?: string, enabled = true) {
  return useUsageRead<UsageIssues>("issues", account, enabled);
}
function useUsageRead<T>(
  path: string,
  account: string | undefined,
  enabled: boolean,
  range?: Parameters<typeof usageRangeQuery>[0],
  chart = false,
  boardAccounts?: readonly string[],
) {
  const board = useUsageContextPreferences().board;
  const params = usageRangeQuery(range ?? board.range ?? { key: "d7" });
  if (account) params.set("account", account);
  for (const id of [...new Set(boardAccounts)].sort()) params.append("board_account", id);
  params.set("include", "models");
  if (chart) params.set("chart", "true");
  return useQuery({
    queryKey: ["usageBoard", path, params.toString()],
    queryFn: () => usageJson<T>(`${path}?${params}`),
    enabled: enabled && (boardAccounts === undefined || boardAccounts.length > 0),
    refetchInterval: () => (document.visibilityState === "visible" ? USAGE_BOARD_POLL_MS : false),
    refetchOnWindowFocus: true,
    retry: false,
  });
}

interface DetailAnalysis {
  pool_chart?: ProjectedUsageChart | null;
  pool_activity?: UsageAccountActivity | null;
  previous?: Pick<DetailAnalysis, "pool_activity"> | null;
  generated_at: number;
}
