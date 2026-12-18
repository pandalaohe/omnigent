import { useEffect, useRef, useState, type ReactNode } from "react";
import type { UsageAccountView, UsageAttention, UsageHostView } from "./usageBoardData";
import { formatFullDate, formatRingIntegerPercent, windowName } from "./usageBoardFormat";
import { isStoppedOrArchived } from "./usageBoardLayout";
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
  const [attentionOpen, setAttentionOpen] = useState(false);
  const attentionWrapRef = useRef<HTMLDivElement>(null);
  const accountsById = new Map(accounts.map((account) => [account.id, account]));
  const reports = accounts
    .filter((account) => !isStoppedOrArchived(account))
    .flatMap((account) =>
      account.hosts.flatMap((host) => {
        const observedAt = host.observed_at ?? host.read_at;
        return host.host_id && observedAt != null ? [{ account, host, observedAt }] : [];
      }),
    );

  useEffect(() => {
    if (!attentionOpen) return;
    const onPointerDown = (event: MouseEvent) => {
      if (!attentionWrapRef.current?.contains(event.target as Node)) {
        setAttentionOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setAttentionOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [attentionOpen]);

  const attentionList = [...attention.values()];
  const highestSeverity = attentionList.some((item) => item.severity === "critical")
    ? "critical"
    : attention.size > 0
      ? "warning"
      : undefined;

  const kpiBody = (
    <>
      <span className="usage-attention-kpi-title">
        {t("attentionCount", { count: attention.size })}
      </span>
      <span className="usage-attention-kpi-sub">
        {attention.size > 0 ? t("attentionDialogTitle") : t("attentionAllClear")}
      </span>
    </>
  );

  return (
    <>
      <div className="usage-pool-signals">
        {spend}
        <div className="usage-attention-wrap" ref={attentionWrapRef}>
          {attention.size > 0 ? (
            <button
              type="button"
              className="usage-card usage-attention-kpi"
              data-testid="usage-attention-trigger"
              data-has-attention="true"
              data-severity={highestSeverity}
              aria-expanded={attentionOpen}
              aria-haspopup="dialog"
              onClick={() => setAttentionOpen((value) => !value)}
            >
              {kpiBody}
            </button>
          ) : (
            <div
              className="usage-card usage-attention-kpi"
              data-testid="usage-attention-trigger"
              data-has-attention="false"
            >
              {kpiBody}
            </div>
          )}
          {attention.size > 0 && attentionOpen ? (
            <div
              role="dialog"
              aria-label={t("attentionDialogTitle")}
              data-testid="usage-attention-panel"
              className="usage-attention-popover"
            >
              <ul className="flex min-w-0 flex-col gap-1">
                {attentionList.map((item) => {
                  const account = accountsById.get(item.account_id);
                  if (!account) return null;
                  const window = account.windows.find(({ id }) => id === item.window_id);
                  return (
                    <li key={item.account_id}>
                      <button
                        type="button"
                        className="usage-pool-signal w-full"
                        onClick={() => {
                          setAttentionOpen(false);
                          onAttention(item);
                        }}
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
                            item.used_pct != null && `${formatRingIntegerPercent(item.used_pct)}%`,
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
            </div>
          ) : null}
        </div>
      </div>
      {reports.length ? (
        <details className="usage-card usage-fold usage-host-map" open>
          <summary>{t("currentHostAccounts")}</summary>
          <ul className="usage-host-pills">
            {reports.map(({ account, host, observedAt }) => (
              <li key={`${account.id}:${host.host_id}`} className="min-w-0 max-w-full">
                <button
                  type="button"
                  className="usage-pool-signal usage-host-pill"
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
