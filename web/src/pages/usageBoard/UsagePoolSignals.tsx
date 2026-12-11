import type { ReactNode } from "react";
import type { UsageAccountView, UsageAttention, UsageHostView } from "./usageBoardData";
import { formatFullDate, formatRingPercent, windowName } from "./usageBoardFormat";
import { t, type UsageLocaleKey } from "./usageText";

const reasonLabels: Record<UsageAttention["reasons"][number], UsageLocaleKey> = {
  over_90: "attentionOver90",
  over_70: "attentionOver70",
  fast_pace: "paceFasterThanTime",
  stale_report: "attentionStale",
  rejected: "attentionRejected",
};

export function attentionLabel(reason: UsageAttention["reasons"][number]) {
  return t(reasonLabels[reason]);
}

export function hostReportFreshness(host: UsageHostView) {
  if (host.freshness === "fresh") return t("hostReportFresh");
  if (host.freshness === "old") return t("hostReportOld");
  return t("hostReportUnknown");
}

export function UsagePoolSignals({
  accounts,
  spend,
  attention,
  onAttention,
  onHost,
}: {
  accounts: UsageAccountView[];
  spend: ReactNode;
  attention: Map<string, UsageAttention>;
  onAttention: (item: UsageAttention) => void;
  onHost: (accountId: string, hostId: string) => void;
}) {
  const accountsById = new Map(accounts.map((account) => [account.id, account]));
  const reports = accounts
    .filter((account) => account.state !== "disabled")
    .flatMap((account) =>
      account.hosts.flatMap((host) => {
        const observedAt = host.observed_at ?? host.read_at;
        return host.host_id && observedAt != null ? [{ account, host, observedAt }] : [];
      }),
    );
  return (
    <>
      <div className="usage-pool-signals">
        {spend}
        {attention.size > 0 ? (
          <details className="usage-card usage-fold">
            <summary>{t("attentionCount", { count: attention.size })}</summary>
            <ul className="flex min-w-0 flex-col gap-1">
              {[...attention.values()].map((item) => {
                const account = accountsById.get(item.account_id);
                if (!account) return null;
                const window = account.windows.find(({ id }) => id === item.window_id);
                return (
                  <li key={item.account_id}>
                    <button
                      type="button"
                      className="usage-pool-signal"
                      onClick={() => onAttention(item)}
                    >
                      <strong>{account.display_name}</strong>
                      {item.reasons.map((reason) => (
                        <span
                          key={reason}
                          className="usage-attention-label"
                          data-severity={item.severity}
                        >
                          {attentionLabel(reason)}
                        </span>
                      ))}
                      <span className="usage-caption">
                        {[
                          window && windowName(window),
                          item.used_pct != null && `${formatRingPercent(item.used_pct)}%`,
                          item.reset_at != null
                            ? t("resetsAt", { date: formatFullDate(item.reset_at) })
                            : t("attentionResetUnknown"),
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </details>
        ) : (
          <div className="usage-card flex flex-col justify-center gap-1">
            <p className="text-sm font-semibold">{t("attentionCount", { count: 0 })}</p>
          </div>
        )}
      </div>
      {reports.length ? (
        <details className="usage-card usage-fold" open>
          <summary>{t("currentHostAccounts")}</summary>
          <ul className="flex flex-wrap gap-2">
            {reports.map(({ account, host, observedAt }) => (
              <li key={`${account.id}:${host.host_id}`} className="min-w-0 max-w-full">
                <button
                  type="button"
                  className="usage-pool-signal"
                  onClick={() => onHost(account.id, host.host_id)}
                >
                  <strong>{host.name}</strong>
                  <span>{account.display_name}</span>
                  <span className="usage-caption">
                    <time dateTime={new Date(observedAt * 1000).toISOString()}>
                      {formatFullDate(observedAt)}
                    </time>
                    {" · "}
                    {hostReportFreshness(host)}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </>
  );
}
