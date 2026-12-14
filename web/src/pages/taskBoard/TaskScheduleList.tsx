import { useContext, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { BellIcon, GitMergeIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { attentionHubAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  formatActorName,
  formatAttentionError,
  mergeScheduleItems,
  recordReminderReceipt,
  suggestScheduleMerges,
  useAttentionSettings,
  useInvalidateAttention,
  useUnifiedSchedule,
  type MergeSuggestionEntry,
  type ReminderReceiptStatus,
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

function itemStateKey(item: UnifiedScheduleItem, windowMinutes: number): string {
  const windowSec = Math.max(60, windowMinutes * 60);
  if (item.state === "expired") return "expired";
  if (item.state === "failed") return "failed";
  if (
    item.state === "pending" &&
    item.window_at != null &&
    item.due_at != null &&
    item.window_at - item.due_at > windowSec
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

  const [suggestions, setSuggestions] = useState<MergeSuggestionEntry[]>([]);
  const [checkedMerge, setCheckedMerge] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  const items = schedule.data?.items ?? [];
  const personal = settings.data?.personal;
  const windowMinutes = personal?.window_minutes ?? schedule.data?.window_minutes ?? 30;
  const mergeableExists = items.some((item) => item.can_merge);

  const refreshSuggestions = async () => {
    const result = await suggestScheduleMerges(target);
    const list =
      (result.merge_suggestions?.length ?? 0) > 0
        ? result.merge_suggestions
        : (result.other_mergeable ?? []);
    setSuggestions(list);
    setCheckedMerge(true);
  };

  const handleCheckMerge = async () => {
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      await refreshSuggestions();
    } catch (err) {
      setError(formatAttentionError(err));
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmMerge = async (ids: string[]) => {
    const cappedIds = ids.slice(0, 50);
    if (!cappedIds.length) return;
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const result = await mergeScheduleItems(cappedIds);
      const mergedCount = result.merged?.length ?? 0;
      const skippedCount = result.skipped?.length ?? 0;
      invalidate();
      try {
        await refreshSuggestions();
      } catch {
        setSuggestions((prev) => prev.filter((item) => !cappedIds.includes(item.id)));
      }
      if (mergedCount === 0 && skippedCount > 0) {
        setError(t("attn.reminders.mergeSkipped", { count: skippedCount }));
      } else if (mergedCount > 0 && skippedCount > 0) {
        setStatus(t("attn.reminders.mergePartial", { merged: mergedCount, skipped: skippedCount }));
      } else if (mergedCount > 0) {
        setStatus(t("attn.reminders.merged"));
      }
    } catch (err) {
      setError(formatAttentionError(err));
    } finally {
      setBusy(false);
    }
  };

  const handleReceipt = async (item: UnifiedScheduleItem, receiptStatus: ReminderReceiptStatus) => {
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const payload =
        item.origin === "attention_delivery"
          ? {
              delivery_id: item.id,
              ...(item.reminder_id ? { reminder_id: item.reminder_id } : {}),
              status: receiptStatus,
              ...(receiptStatus === "snoozed" ? { snooze_minutes: 60 } : {}),
            }
          : {
              reminder_id: item.id,
              ...(item.last_receipt?.delivery_id
                ? { delivery_id: item.last_receipt.delivery_id }
                : {}),
              status: receiptStatus,
              ...(receiptStatus === "snoozed" ? { snooze_minutes: 60 } : {}),
            };
      await recordReminderReceipt(payload);
      invalidate(item.ref ?? undefined);
      setStatus(t("attn.reminders.receipt.saved"));
    } catch (err) {
      setError(formatAttentionError(err));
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
              const stateKey = itemStateKey(item, windowMinutes);
              const receipt = item.receipt ?? item.last_receipt;
              const supportsReceipt =
                item.origin === "attention_reminder" ||
                (item.origin === "attention_delivery" &&
                  (item.kind === "reminder" || item.kind === "condition"));
              return (
                <tr key={`${item.origin}:${item.id}`}>
                  <td className="tb-sched-time">{formatFireTime(item.next_fire_at)}</td>
                  <td className="tb-sched-kind">{t(`attn.schedule.kind.${item.kind}`)}</td>
                  <td title={item.text}>
                    <div>{item.text}</div>
                    {(item.action && item.action !== "custom") || item.channel || receipt ? (
                      <div className="tb-sched-meta">
                        {item.action && item.action !== "custom" && (
                          <span className="tb-attn-rem-pill action">
                            {t(`attn.reminders.action.${item.action}`)}
                          </span>
                        )}
                        {item.channel && (
                          <span className="tb-attn-rem-pill">
                            {t(`attn.reminders.channel.${item.channel}`)}
                          </span>
                        )}
                        {receipt && (
                          <span
                            className={`tb-attn-rcpt ${receipt.status}`}
                            title={[
                              receipt.actor
                                ? formatActorName(receipt.actor, t("attn.actor.you"))
                                : "",
                              receipt.note ?? "",
                            ]
                              .filter(Boolean)
                              .join(" · ")}
                          >
                            {t(`attn.reminders.receipt.${receipt.status}`)}
                          </span>
                        )}
                      </div>
                    ) : null}
                    {supportsReceipt && (
                      <div className="tb-sched-rcpt-actions">
                        <button
                          type="button"
                          className="tb-sched-mini-btn"
                          disabled={busy}
                          aria-label={t("attn.reminders.receipt.markSeen")}
                          onClick={() => void handleReceipt(item, "seen")}
                        >
                          {t("attn.reminders.receipt.seen")}
                        </button>
                        <button
                          type="button"
                          className="tb-sched-mini-btn"
                          disabled={busy}
                          aria-label={t("attn.reminders.receipt.markDone")}
                          onClick={() => void handleReceipt(item, "done")}
                        >
                          {t("attn.reminders.receipt.done")}
                        </button>
                        <button
                          type="button"
                          className="tb-sched-mini-btn"
                          disabled={busy}
                          aria-label={t("attn.reminders.receipt.snooze1h")}
                          onClick={() => void handleReceipt(item, "snoozed")}
                        >
                          {t("attn.reminders.receipt.snoozeShort")}
                        </button>
                      </div>
                    )}
                  </td>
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

      {suggestions.length > 0 && (
        <div className="tb-attn-sugg">
          <strong>
            <GitMergeIcon size={13} aria-hidden="true" /> {t("attn.reminders.mergeTitle")}
          </strong>
          <p>{t("attn.reminders.mergeHint", { count: suggestions.length })}</p>
          <ul className="tb-attn-rem-list">
            {suggestions.map((entry) => (
              <li key={entry.id} className="tb-attn-rem">
                <div className="tb-attn-rem-body">
                  <span>{entry.text}</span>
                  <small>
                    {formatFireTime(entry.next_fire_at)}
                    {entry.proposed_window_at != null && (
                      <>
                        {" → "}
                        {t("attn.reminders.windowAt", {
                          time: formatFireTime(entry.proposed_window_at),
                        })}
                      </>
                    )}
                  </small>
                </div>
                <Button
                  size="sm"
                  variant="outline"
                  type="button"
                  disabled={busy}
                  onClick={() => void handleConfirmMerge([entry.id])}
                >
                  {t("attn.reminders.mergeConfirm")}
                </Button>
              </li>
            ))}
          </ul>
          <div className="tb-attn-sugg-actions">
            {suggestions.length > 1 && (
              <Button
                size="sm"
                type="button"
                disabled={busy}
                onClick={() =>
                  void handleConfirmMerge(suggestions.map((entry) => entry.id).slice(0, 50))
                }
              >
                {t("attn.reminders.mergeConfirm")}
              </Button>
            )}
            <Button size="sm" variant="ghost" type="button" onClick={() => setSuggestions([])}>
              {t("attn.reminders.keepSeparate")}
            </Button>
          </div>
        </div>
      )}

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
