import { Segmented } from "@/components/ui/segmented";
import { usageAccountSubpagePath, useBoardPath } from "@/lib/boardFrame";
import { Link } from "@/lib/routing";
import {
  ArrowDownRightIcon,
  ArrowUpRightIcon,
  CircleHelpIcon,
  HistoryIcon,
  TriangleAlertIcon,
} from "lucide-react";
import { patchUsageBoardPreferences } from "@/lib/usageContextPreferences";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { cn } from "@/lib/utils";
import { useUsageActivity } from "./usageActivityData";
import { t } from "./usageText";
import type { UsageAccountActivity, UsageAmount } from "./usageActivityData";
import type { UsageAccountView } from "./usageBoardData";
import { formatCount, formatFullDate, formatMoney } from "./usageBoardFormat";
import { amountTip, boardAmount, sumUsage, usageFigure } from "./usageAmountData";
import { UsageTip, UsageTipButton } from "./UsageTip";
import { UsageRangeControl } from "./UsageRangeControl";
import { UsageCostChart } from "./UsageCostChart";
import { UsageName } from "./UsageName";
import { FigureText } from "./UsageFigure";

export function UsageUnitControl() {
  const tokens = useUsageContextPreferences().board.unit === "tokens";
  return (
    <Segmented
      label={t("usageMeasure")}
      value={tokens ? "tokens" : "money"}
      options={[
        { value: "money", label: t("moneyLabel") },
        { value: "tokens", label: t("tokensLabel") },
      ]}
      onChange={(unit) => patchUsageBoardPreferences({ unit })}
    />
  );
}

export function UsageDates({
  amount,
  account,
}: {
  amount: UsageAmount | null;
  account?: UsageAccountView;
}) {
  const range = useUsageContextPreferences().board.range?.key ?? "d7";
  return (
    <span className="inline-flex min-w-0 flex-wrap items-center gap-1 text-xs text-muted-foreground">
      {range === "period" && !account
        ? t("eachAccountsOwn")
        : amount
          ? `${formatFullDate(amount.span.requested_from)} – ${formatFullDate(amount.span.until)}`
          : t("noUsageReadingDate")}
      {range === "period" && account?.period?.moved_from != null ? (
        <UsageTipButton
          label={t("resetPeriodMoved")}
          model={{
            title: t("resetPeriodMoved"),
            rows: [
              { label: t("previousStart"), value: formatFullDate(account.period.moved_from) },
              { label: t("newStart"), value: formatFullDate(account.period.start) },
            ],
          }}
        >
          <HistoryIcon className="size-3.5" aria-hidden="true" />
        </UsageTipButton>
      ) : null}
    </span>
  );
}

export function UsageAmountFigure({
  amount,
  tokens,
  total = false,
  tapOpens = false,
}: {
  amount: UsageAmount;
  tokens: boolean;
  total?: boolean;
  tapOpens?: boolean;
}) {
  const figure = (
    <>
      {!tokens && amount.mark ? <span className="usage-approx">{amount.mark}</span> : null}
      <FigureText text={usageFigure(amount.totals, tokens, true)} />
    </>
  );
  return (
    <UsageTip model={amountTip(amount, total)} tapOpens={tapOpens}>
      {tapOpens ? (
        <button
          type="button"
          className="min-h-11 rounded whitespace-nowrap tabular-nums focus-visible:outline-2 focus-visible:outline-ring"
        >
          {figure}
        </button>
      ) : (
        <span className="whitespace-nowrap tabular-nums">{figure}</span>
      )}
    </UsageTip>
  );
}

export function UsageSummary({ accountIds }: { accountIds: string[] }) {
  const boardPath = useBoardPath();

  const d30 = useUsageActivity(undefined, true, { key: "d30" });
  const today = useUsageActivity(undefined, true, { key: "today" });
  const h24 = useUsageActivity(undefined, true, { key: "h24" });
  const d7 = useUsageActivity(undefined, true, { key: "d7" });
  const visible = new Set(accountIds);
  return (
    <>
      <section className="usage-summary" aria-label={t("usageSummary")}>
        {[
          ["d30", t("reported30"), d30],
          ["today", t("today"), today],
          ["h24", t("hours24"), h24],
          ["d7", t("days7"), d7],
        ].map(([key, label, query]) => {
          const reading = query as typeof d30;
          const amount = reading.data
            ? boardAmount(
                reading.data.accounts.filter((account) => visible.has(account.account)),
                false,
                false,
              )
            : null;
          return (
            <div key={String(key)} data-range={String(key)}>
              <div className="usage-summary-label">
                {key === "d30" ? (
                  <Link
                    to={boardPath("/usage/board/cost")}
                    className="usage-summary-link"
                    aria-label={t("openUsageAnalysis")}
                  >
                    {String(label)}
                  </Link>
                ) : (
                  String(label)
                )}
                {amount ? (
                  <UsageTipButton
                    label={t("detailsSuffix", { label: String(label) })}
                    model={amountTip(amount, true)}
                    className="usage-summary-tip"
                  >
                    <CircleHelpIcon className="size-3.5" aria-hidden="true" />
                  </UsageTipButton>
                ) : null}
              </div>
              <div className={key === "d30" ? "usage-summary-big" : "usage-summary-value"}>
                {reading.error ? (
                  t("unavailableLabel")
                ) : amount && amount.totals.cost_usd !== null ? (
                  <span className="tabular-nums">
                    {amount.mark ? <span className="usage-approx">{amount.mark}</span> : null}
                    <FigureText text={usageFigure(amount.totals, false, true)} />
                  </span>
                ) : (
                  "—"
                )}
              </div>
            </div>
          );
        })}
      </section>
      <p className="usage-valuation-pending" role="status">
        {t("apiPending")}
      </p>
    </>
  );
}

export function UsageCostCard({
  accounts,
  account,
  now,
  fee,
  focus,
}: {
  accounts: UsageAccountActivity[];
  account?: UsageAccountView;
  now: number;
  fee?: number;
  focus?: string | null;
}) {
  const boardPath = useBoardPath();
  const board = useUsageContextPreferences().board;
  const tokens = board.unit === "tokens";
  const amount = account ? (accounts[0] ?? null) : boardAmount(accounts, false, tokens);
  const previous = account ? accounts[0]?.previous : boardAmount(accounts, true, tokens);
  const failures = sumUsage(accounts.map((item) => item.totals));
  const issuesPath = account
    ? usageAccountSubpagePath(account.id, "issues", focus)
    : "/usage/board/issues";
  const efficiency = sumUsage(accounts.map((item) => item.totals.metered ?? item.totals));
  const previousEfficiency = sumUsage(
    accounts.flatMap((item) =>
      item.previous ? [item.previous.totals.metered ?? item.previous.totals] : [],
    ),
  );
  const perMillion = efficiency.per_million;
  const oldPerMillion = previousEfficiency.per_million;
  return (
    <section
      aria-label={t("overviewCost")}
      className="min-w-0 rounded-[11px] border border-border bg-card px-3.5 py-3"
    >
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-sm font-semibold">{tokens ? t("tokensLabel") : t("overviewCost")}</h2>
        <UsageRangeControl />
        <UsageUnitControl />
      </div>
      <UsageDates amount={amount} account={account} />
      <div className="my-2 flex flex-wrap items-baseline gap-x-4 gap-y-1">
        <span className="text-3xl font-semibold tracking-tight">
          {amount ? (
            <UsageAmountFigure amount={amount} tokens={tokens} total={!account} tapOpens />
          ) : (
            "—"
          )}
        </span>
        {previous &&
        (tokens ? previous.totals.tokens !== null : previous.totals.cost_usd !== null) ? (
          <span className="text-xs text-muted-foreground">
            {t("previousValue", { value: usageFigure(previous.totals, tokens) })}
          </span>
        ) : null}
      </div>
      {perMillion != null && amount ? (
        <UsageTip
          model={{
            title: t("perMillionTokens"),
            rows: [
              { label: t("nowLabel"), value: formatMoney(perMillion) },
              ...(oldPerMillion == null
                ? []
                : [{ label: t("chartPrevious"), value: formatMoney(oldPerMillion) }]),
              ...(efficiency.cost_coverage_pct !== null && efficiency.cost_coverage_pct < 100
                ? [
                    {
                      label: t("coversLabel"),
                      value: t("percentOfCost", { pct: Math.round(efficiency.cost_coverage_pct) }),
                    },
                  ]
                : []),
            ],
          }}
          tapOpens
        >
          <button
            type="button"
            className="mb-2 inline-flex min-h-11 items-center gap-1 text-xs text-muted-foreground md:min-h-6"
          >
            {t("perMillionTokens")}{" "}
            <b className="font-medium text-foreground">{formatMoney(perMillion)}</b>
            {oldPerMillion != null && perMillion !== oldPerMillion ? (
              perMillion > oldPerMillion ? (
                <ArrowUpRightIcon
                  className="size-3.5 text-warning"
                  aria-label={t("higherThanPrevious")}
                />
              ) : (
                <ArrowDownRightIcon
                  className="size-3.5 text-success"
                  aria-label={t("lowerThanPrevious")}
                />
              )
            ) : null}
          </button>
        </UsageTip>
      ) : null}
      {!tokens &&
      fee !== undefined &&
      amount?.totals.tokens_complete &&
      amount.totals.tokens &&
      board.range?.key === "d30" ? (
        <p className="mb-2 text-xs text-muted-foreground">
          {t("feePerMillionNote", { amount: formatMoney((fee / amount.totals.tokens) * 1e6) })}
        </p>
      ) : null}
      <UsageCostChart
        accounts={accounts}
        tokens={tokens}
        total={!account}
        period={board.range?.key === "period"}
        now={now}
        fee={fee}
      />
      {failures.requests !== null || failures.unpriced > 0 ? (
        <Link
          to={boardPath(issuesPath)}
          className="mt-2 flex min-h-11 flex-wrap items-center gap-x-3 gap-y-1 border-t border-border pt-2 text-xs text-muted-foreground"
        >
          <TriangleAlertIcon className="size-3.5" aria-hidden="true" />
          {failures.requests !== null ? (
            <>
              <span>{t("requestsCountLabel", { count: formatCount(failures.requests) })}</span>
              <span>
                {t("failedPctLabel", {
                  failed: failures.failed ?? 0,
                  pct: (failures.failure_pct ?? 0).toFixed(1),
                })}
              </span>
            </>
          ) : null}
          {failures.unpriced > 0 ? (
            <span>{t("unpricedCountLabel", { count: failures.unpriced })}</span>
          ) : null}
          <span className="ml-auto">{t("issuesNavLabel")}</span>
        </Link>
      ) : null}
    </section>
  );
}

export function UsageByModel({
  accounts,
  total = false,
}: {
  accounts: UsageAccountActivity[];
  total?: boolean;
}) {
  const tokens = useUsageContextPreferences().board.unit === "tokens";
  const models = new Map<string, NonNullable<UsageAccountActivity["models"]>>();
  for (const account of accounts)
    for (const model of account.models ?? []) {
      const group = models.get(model.model) ?? [];
      group.push(model);
      models.set(model.model, group);
    }
  return (
    <details className="mt-3 rounded-[11px] border border-border bg-card px-3.5 text-sm">
      <summary className="cursor-pointer py-3 font-semibold">{t("byModelLabel")}</summary>
      {!models.size ? (
        <p className="pb-3 text-xs text-muted-foreground">{t("noModelUsageInRange")}</p>
      ) : (
        [...models].map(([model, values]) => {
          const totals = sumUsage(
            values.map((value) => (total && !tokens ? (value.metered ?? value) : value)),
          );
          return (
            <div
              key={model}
              className="flex min-w-0 items-center gap-3 border-t border-border py-2 text-xs"
            >
              <UsageName className="flex-1">{model}</UsageName>
              <span className="shrink-0 tabular-nums">{usageFigure(totals, tokens)}</span>
            </div>
          );
        })
      )}
    </details>
  );
}

export function UsageErrorMark({ account }: { account: UsageAccountView }) {
  const refusal = account.mark?.provider_refusal;
  if (refusal && account.state === "stopped") {
    return (
      <UsageTipButton
        label={t("providerStoppedTooltip", { name: account.display_name })}
        model={{
          title: t("providerRefusedRequests"),
          chip: { label: t("stoppedLabel"), tone: "crit" },
          rows: [
            {
              label: t("reasonLabel"),
              value:
                account.reason === "billing_disabled" ? t("billingDisabled") : t("planExhausted"),
            },
            { label: t("sourceLabel"), value: refusal.source },
            {
              label: t("observedLabel"),
              value: formatFullDate(refusal.observed_at),
            },
            {
              label: t("resetLabel"),
              value:
                refusal.resets_at == null ? t("notProvided") : formatFullDate(refusal.resets_at),
            },
          ],
        }}
        className="shrink-0 text-destructive"
      >
        <TriangleAlertIcon className="size-4" aria-hidden="true" />
        <span>{t("stoppedLabel")}</span>
      </UsageTipButton>
    );
  }
  const mark = account.mark;
  if (!mark || account.freshness !== "fresh") return null;
  return (
    <UsageTipButton
      label={t("errorsLast24hTooltip", { name: account.display_name })}
      model={{
        title: t("errorsLast24h"),
        chip: {
          label: mark.level ?? t("noticeChip"),
          tone: mark.level === "notice" ? "warn" : "crit",
        },
        rows: [
          { label: t("requestsLabel"), value: String(mark.requests ?? "—") },
          { label: t("failedLabel"), value: String(mark.failed ?? "—") },
          {
            label: t("failureRate"),
            value: mark.rate === undefined ? "—" : `${mark.rate.toFixed(1)}%`,
          },
        ],
      }}
      className={cn("shrink-0", mark.level === "notice" ? "text-warning" : "text-destructive")}
    >
      <TriangleAlertIcon
        className={cn("size-4", mark.level === "down" && "fill-destructive stroke-background")}
        aria-hidden="true"
      />
    </UsageTipButton>
  );
}
