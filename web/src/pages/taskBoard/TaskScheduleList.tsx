import { useContext, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { BellIcon, GitMergeIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { attentionHubAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  mergeScheduleItems,
  suggestScheduleMerges,
  useAttentionSettings,
  useInvalidateAttention,
  useUnifiedSchedule,
  type MergeSuggestionCluster,
  type UnifiedScheduleItem,
} from "./taskAttentionApi";
import { formatDate, t } from "./taskBoardText";
import "./taskAttention.css";

function formatFireTime(epochSec: number | null): string {
  if (epochSec == null || !Number.isFinite(epochSec)) return "—";
  const date = new Date(epochSec * 1000);
  const now = new Date();
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();
  return formatDate(
    epochSec * 1000,
    sameDay
      ? { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }
      : { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23" },
  );
}

function itemStateKey(item: UnifiedScheduleItem): string {
  if (item.state === "expired") return "expired";
  if (item.state === "failed") return "failed";
  if (
    item.state === "pending" &&
    item.window_at != null &&
    item.due_at != null &&
    item.window_at - item.due_at > 1800
  ) {
    return "deferred";
  }
  if (item.state === "pending" || item.state === "leased") return "pending";
  return "active";
}

export function TaskScheduleList({ sessionId }: { sessionId: string }) {
  const info = useServerInfo();
  const queryClient = useContext(QueryClientContext);
  if (!attentionHubAvailable(info) || !queryClient) return null;
  return <TaskScheduleListBody sessionId={sessionId} />;
}

function TaskScheduleListBody({ sessionId }: { sessionId: string }) {
  const target = `session:${sessionId}`;
  const schedule = useUnifiedSchedule(target, true);
  const settings = useAttentionSettings(undefined, true);
  const invalidate = useInvalidateAttention();

  const [suggestions, setSuggestions] = useState<MergeSuggestionCluster[]>([]);
  const [checkedMerge, setCheckedMerge] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  const items = schedule.data?.items ?? [];
  const personal = settings.data?.personal;
  const mergeableExists = items.some((item) => item.can_merge);

  const handleCheckMerge = async () => {
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const result = await suggestScheduleMerges(target);
      setSuggestions(result.suggestions ?? []);
      setCheckedMerge(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : t("attn.error.generic"));
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmMerge = async (ids: string[]) => {
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      await mergeScheduleItems(ids);
      setSuggestions((prev) => prev.filter((cluster) => cluster.ids !== ids));
      setStatus(t("attn.reminders.merged"));
      invalidate();
    } catch (err) {
      setError(err instanceof Error ? err.message : t("attn.error.generic"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="tb-sched-sec" aria-label={t("attn.schedule.nextUp")}>
      <div className="tb-sched-head">
        <BellIcon size={13} aria-hidden="true" />
        <span>{t("attn.schedule.nextUp")}</span>
        {personal && (
          <span className="tb-sched-caps">
            {t("attn.schedule.caps", {
              hour: personal.wake_cap_hour,
              day: personal.wake_cap_day,
            })}
          </span>
        )}
      </div>

      {schedule.isError && <p className="tb-attn-error">{t("attn.schedule.loadFailed")}</p>}
      {!schedule.isError && items.length === 0 && (
        <p className="tb-attn-ck-meta">{t("attn.schedule.empty")}</p>
      )}
      {items.length > 0 && (
        <table className="tb-sched-table">
          <tbody>
            {items.slice(0, 12).map((item) => {
              const stateKey = itemStateKey(item);
              return (
                <tr key={`${item.origin}:${item.id}`}>
                  <td className="tb-sched-time">{formatFireTime(item.next_fire_at)}</td>
                  <td className="tb-sched-kind">{t(`attn.schedule.kind.${item.kind}`)}</td>
                  <td title={item.text}>{item.text}</td>
                  <td className={`tb-sched-state ${stateKey}`}>
                    {t(`attn.schedule.state.${stateKey}`)}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}

      {mergeableExists && !checkedMerge && (
        <div className="tb-attn-sugg-actions">
          <Button
            size="sm"
            variant="ghost"
            type="button"
            disabled={busy}
            onClick={() => void handleCheckMerge()}
          >
            <GitMergeIcon size={13} aria-hidden="true" />
            {t("attn.schedule.checkMerge")}
          </Button>
        </div>
      )}

      {checkedMerge && suggestions.length === 0 && (
        <p className="tb-attn-ck-meta">{t("attn.schedule.noMerge")}</p>
      )}

      {suggestions.map((cluster, idx) => (
        <div key={cluster.anchor_id ?? String(idx)} className="tb-attn-sugg">
          <strong>
            <GitMergeIcon size={13} aria-hidden="true" /> {t("attn.reminders.mergeTitle")}
          </strong>
          <p>{t("attn.reminders.mergeHint", { count: cluster.ids.length })}</p>
          <div className="tb-attn-sugg-actions">
            <Button
              size="sm"
              type="button"
              disabled={busy}
              onClick={() => void handleConfirmMerge(cluster.ids)}
            >
              {t("attn.reminders.mergeConfirm")}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              type="button"
              onClick={() => setSuggestions((prev) => prev.filter((_, i) => i !== idx))}
            >
              {t("attn.reminders.keepSeparate")}
            </Button>
          </div>
        </div>
      ))}

      {error && (
        <p role="alert" className="tb-attn-error">
          {error}
        </p>
      )}
      {status && (
        <p role="status" className="tb-attn-ok">
          {status}
        </p>
      )}
    </section>
  );
}
