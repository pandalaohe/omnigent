import { useContext, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import {
  ArrowDownIcon,
  CheckIcon,
  ClockIcon,
  EyeIcon,
  GitMergeIcon,
  ListChecksIcon,
  PauseIcon,
  PencilIcon,
  PinIcon,
  PlayIcon,
  PlusIcon,
  RotateCcwIcon,
  SendIcon,
  StarIcon,
  Trash2Icon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { attentionHubAvailable, taskBoardNativeAttentionAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { ApiError } from "@/lib/sessionsApi";
import {
  addChecklistLine,
  ageChipState,
  checklistSummary,
  closeNativeTask,
  createReminder,
  deleteReminder,
  formatActorName,
  formatAttentionError,
  mergeScheduleItems,
  patchAttentionItem,
  patchNativeTask,
  patchReminder,
  removeChecklistLine,
  reopenNativeTask,
  sendTaskFeedback,
  suggestScheduleMerges,
  taskRef,
  taskStartMs,
  tickChecklistLine,
  useAttentionItem,
  useAttentionSettings,
  useInvalidateAttention,
  useUnifiedSchedule,
  type MergeSuggestionEntry,
  type ReminderRecord,
  type ReminderWhen,
} from "./taskAttentionApi";
import { TaskAgeChip } from "./TaskAttentionGlyphs";
import { TaskBoardFold } from "./TaskBoardFold";
import { cardChecklistSuggestions, type ChecklistSuggestion } from "./taskBoardCardData";
import { isOpenTask, type BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import { formatDate, t } from "./taskBoardText";
import "./taskAttention.css";

type WhenKind = "at" | "every" | "rrule" | "condition" | "condition_every";
type FeedbackKind = "change" | "question" | "approve";
type CloseDisposition = "done" | "cancelled" | "duplicate";

const KNOWN_EVENT_KINDS = new Set([
  "star",
  "watch",
  "expect",
  "snooze",
  "pin",
  "check_add",
  "check_tick",
  "check_untick",
  "check_remove",
  "close_reason",
]);

function inferWhenDraft(rem: ReminderRecord): {
  kind: WhenKind;
  at: string;
  every: string;
  rrule: string;
  condKind: "item_closed" | "checklist_complete";
} {
  const when = rem.when ?? {};
  if ("at" in when && when.at) {
    const parsed = typeof when.at === "number" ? when.at : Date.parse(String(when.at)) / 1000;
    return {
      kind: "at",
      at: toLocalDateTimeInput(Number.isFinite(parsed) ? parsed : null),
      every: "60",
      rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
      condKind: "item_closed",
    };
  }
  if ("rrule" in when && when.rrule) {
    return {
      kind: "rrule",
      at: "",
      every: "60",
      rrule: String(when.rrule),
      condKind: "item_closed",
    };
  }
  if ("condition" in when && when.condition) {
    const condKind =
      when.condition.kind === "checklist_complete" ? "checklist_complete" : "item_closed";
    if ("every_minutes" in when && when.every_minutes) {
      return {
        kind: "condition_every",
        at: "",
        every: String(when.every_minutes),
        rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        condKind,
      };
    }
    return {
      kind: "condition",
      at: "",
      every: "60",
      rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
      condKind,
    };
  }
  return {
    kind: "every",
    at: "",
    every: String("every_minutes" in when && when.every_minutes ? when.every_minutes : 60),
    rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    condKind: "item_closed",
  };
}

function toLocalDateTimeInput(epochSec: number | null): string {
  if (epochSec == null || !Number.isFinite(epochSec)) return "";
  const date = new Date(epochSec * 1000);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function TaskAttentionBlocks({
  task,
  sessions,
  silent = false,
}: {
  task: BoardTask;
  sessions: BoardSession[];
  silent?: boolean;
}) {
  const info = useServerInfo();
  const queryClient = useContext(QueryClientContext);
  const nativeEnabled = taskBoardNativeAttentionAvailable(info);
  const hubEnabled = attentionHubAvailable(info);
  if (!nativeEnabled || !queryClient) return null;
  return (
    <TaskAttentionBlocksBody
      task={task}
      sessions={sessions}
      silent={silent}
      hubEnabled={hubEnabled}
    />
  );
}

function TaskAttentionBlocksBody({
  task,
  sessions,
  silent = false,
  hubEnabled,
}: {
  task: BoardTask;
  sessions: BoardSession[];
  silent?: boolean;
  hubEnabled: boolean;
}) {
  const ref = taskRef(task);
  const isNative = task["omnigent.ai:source"] === "native";
  const open = isOpenTask(task);
  const projectId = task["omnigent.ai:group"]?.id;

  const itemQuery = useAttentionItem(ref, true);
  const settingsQuery = useAttentionSettings(projectId, true);
  const scheduleQuery = useUnifiedSchedule(undefined, hubEnabled, false, true);
  const invalidate = useInvalidateAttention();

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  // Pinned note inline edit
  const [editingNote, setEditingNote] = useState(false);
  const [noteDraft, setNoteDraft] = useState("");

  // Expected-by inline edit
  const [editingExpected, setEditingExpected] = useState(false);
  const [expectedDraft, setExpectedDraft] = useState("");

  // Checklist add & optional evidence
  const [newCheckText, setNewCheckText] = useState("");
  const [evidenceFor, setEvidenceFor] = useState<string | null>(null);
  const [evidenceText, setEvidenceText] = useState("");

  // Close gate dialog (inline)
  const [closeOpen, setCloseOpen] = useState(false);
  const [closeDisposition, setCloseDisposition] = useState<CloseDisposition>("done");
  const [closeReason, setCloseReason] = useState("");

  // Reminder add form
  const [remKind, setRemKind] = useState<WhenKind>("at");
  const [remAt, setRemAt] = useState("");
  const [remEvery, setRemEvery] = useState("60");
  const [remRrule, setRemRrule] = useState("FREQ=DAILY;BYHOUR=9;BYMINUTE=0");
  const [remCondKind, setRemCondKind] = useState<"item_closed" | "checklist_complete">(
    "item_closed",
  );
  const [remText, setRemText] = useState("");
  const [mergeSuggestions, setMergeSuggestions] = useState<MergeSuggestionEntry[]>([]);

  // Reminder inline edit state
  const [editingRemId, setEditingRemId] = useState<string | null>(null);
  const [editingRemOriginal, setEditingRemOriginal] = useState<ReminderRecord | null>(null);
  const [editRemWhenDirty, setEditRemWhenDirty] = useState(false);
  const [editRemText, setEditRemText] = useState("");
  const [editRemTarget, setEditRemTarget] = useState("user");
  const [editRemKind, setEditRemKind] = useState<WhenKind>("every");
  const [editRemAt, setEditRemAt] = useState("");
  const [editRemEvery, setEditRemEvery] = useState("60");
  const [editRemRrule, setEditRemRrule] = useState("FREQ=DAILY;BYHOUR=9;BYMINUTE=0");
  const [editRemCondKind, setEditRemCondKind] = useState<"item_closed" | "checklist_complete">(
    "item_closed",
  );
  const [editRemActive, setEditRemActive] = useState(true);

  // Feedback box
  const [fbKind, setFbKind] = useState<FeedbackKind>("change");
  const [fbText, setFbText] = useState("");

  const data = itemQuery.data;
  const star = data?.star ?? 0;
  const watched = data?.watch ?? false;
  const effectiveExpected = data?.effective_expected_by ?? data?.expected_by ?? null;
  const age = open ? ageChipState(taskStartMs(task), effectiveExpected, Date.now(), silent) : null;
  const checklist = data?.checklist ?? [];
  const ckSummary = checklistSummary(checklist);
  const checklistSuggestions = open ? cardChecklistSuggestions(task, checklist) : [];
  const unmountedSuggestions = checklistSuggestions.filter((item) => !item.mounted);
  const closeGate = settingsQuery.data?.project.close_gate ?? "remind";
  const liveSessions = sessions.filter((s) => !s.archived);

  // Resolve target owner session: honor explicit "user" owner (never fall back to former worker).
  const rawOwner = (task as BoardTask & { "omnigent.ai:owner"?: string })["omnigent.ai:owner"];
  const explicitlyUserOwned = rawOwner === "user";
  const ownerSessionId = explicitlyUserOwned
    ? undefined
    : rawOwner && rawOwner.startsWith("session:")
      ? rawOwner.slice("session:".length)
      : [...(task["omnigent.ai:workedBy"] ?? [])]
          .reverse()
          .find((span) => liveSessions.some((s) => s.id === span.session))?.session;
  const ownerSession = ownerSessionId
    ? liveSessions.find((s) => s.id === ownerSessionId)
    : undefined;

  const taskReminders = (scheduleQuery.data?.reminders ?? []).filter((rem) => rem.ref === ref);

  const runAction = async (fn: () => Promise<void>, okMessage?: string) => {
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      await fn();
      invalidate(ref);
      if (okMessage) setStatus(okMessage);
    } catch (err) {
      if (
        err instanceof ApiError &&
        (err.status === 409 || err.code === "conflict" || err.code === "sequence_conflict")
      ) {
        invalidate(ref);
      }
      setError(formatAttentionError(err));
    } finally {
      setBusy(false);
    }
  };

  const handleToggleStar = (targetStar: 1 | -1) =>
    void runAction(async () => {
      const next: -1 | 0 | 1 = star === targetStar ? 0 : targetStar;
      await patchAttentionItem(ref, { star: next });
    });

  const handleToggleWatch = () =>
    void runAction(async () => {
      await patchAttentionItem(ref, { watch: !watched, watch_reason: "manual" });
    });

  const handleSaveNote = () =>
    void runAction(async () => {
      const trimmed = noteDraft.trim();
      await patchAttentionItem(ref, { pinned_note: trimmed || null });
      setEditingNote(false);
    }, t("attn.saved"));

  const handleSaveExpected = (epochSec: number | null) =>
    void runAction(async () => {
      await patchAttentionItem(ref, { expected_by: epochSec });
      setEditingExpected(false);
    }, t("attn.saved"));

  const handleSnooze = (hours: number | null) =>
    void runAction(async () => {
      await patchAttentionItem(ref, {
        snooze_until: hours == null ? null : Math.floor(Date.now() / 1000) + hours * 3600,
        snooze_on_activity: hours != null,
      });
    }, t("attn.saved"));

  const handleAddChecklist = () => {
    const trimmed = newCheckText.trim();
    if (!trimmed) return;
    void runAction(async () => {
      await addChecklistLine(ref, trimmed);
      setNewCheckText("");
    });
  };

  const handleMountSuggestion = (item: ChecklistSuggestion) => {
    void runAction(async () => {
      const updated = await addChecklistLine(ref, item.text);
      if (item.state === "done") {
        const added = [...updated.checklist].reverse().find((line) => line.text === item.text);
        if (added) {
          await tickChecklistLine(ref, added.id, true);
        }
      }
    });
  };

  const handleMountAllSuggestions = async () => {
    const remainingSlots = Math.max(0, 50 - checklist.length);
    const pending = unmountedSuggestions.slice(0, remainingSlots);
    if (!pending.length) {
      setError(t("attn.error.checklistLimit"));
      return;
    }
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      for (const item of pending) {
        // eslint-disable-next-line no-await-in-loop
        const updated = await addChecklistLine(ref, item.text);
        if (item.state === "done") {
          const added = [...updated.checklist].reverse().find((line) => line.text === item.text);
          if (added) {
            // eslint-disable-next-line no-await-in-loop
            await tickChecklistLine(ref, added.id, true);
          }
        }
      }
    } catch (err) {
      setError(formatAttentionError(err));
    } finally {
      invalidate(ref);
      setBusy(false);
    }
  };

  const handleCloseNative = () => {
    if (closeGate === "block" && ckSummary.unticked > 0) {
      setError(t("attn.close.blocked", { count: ckSummary.unticked }));
      return;
    }
    if (closeGate === "remind" && ckSummary.unticked > 0 && !closeReason.trim()) {
      setError(t("attn.close.reasonRequired", { count: ckSummary.unticked }));
      return;
    }
    void runAction(async () => {
      await closeNativeTask(task.uid, closeDisposition, closeReason.trim() || undefined);
      setCloseOpen(false);
      setCloseReason("");
    }, t("attn.close.done"));
  };

  const buildWhen = (
    kind: WhenKind,
    atVal: string,
    everyVal: string,
    rruleVal: string,
    condVal: "item_closed" | "checklist_complete",
  ): ReminderWhen | null => {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
    if (kind === "at") {
      if (!atVal || !Number.isFinite(Date.parse(atVal))) {
        setError(t("attn.reminders.pickTime"));
        return null;
      }
      return { at: new Date(atVal).toISOString() };
    }
    if (kind === "every") {
      return { every_minutes: Math.max(30, Number(everyVal) || 60) };
    }
    if (kind === "rrule") {
      return { rrule: rruleVal.trim() || "FREQ=DAILY;BYHOUR=9;BYMINUTE=0", timezone: tz };
    }
    if (kind === "condition") {
      return { condition: { kind: condVal, ref } };
    }
    return {
      condition: { kind: condVal, ref },
      every_minutes: Math.max(30, Number(everyVal) || 60),
    };
  };

  const handleAddReminder = () => {
    const trimmed = remText.trim();
    if (!trimmed) return;
    const when = buildWhen(remKind, remAt, remEvery, remRrule, remCondKind);
    if (!when) return;
    const target = ownerSession ? `session:${ownerSession.id}` : "user";
    void runAction(async () => {
      const result = await createReminder({ target, text: trimmed, when, ref });
      setRemText("");
      setMergeSuggestions(result.merge_suggestions ?? []);
    }, t("attn.reminders.added"));
  };

  const startEditReminder = (rem: ReminderRecord) => {
    const draft = inferWhenDraft(rem);
    setEditingRemId(rem.id);
    setEditingRemOriginal(rem);
    setEditRemWhenDirty(false);
    setEditRemText(rem.text);
    setEditRemTarget(rem.target);
    setEditRemKind(draft.kind);
    setEditRemAt(draft.at);
    setEditRemEvery(draft.every);
    setEditRemRrule(draft.rrule);
    setEditRemCondKind(draft.condKind);
    setEditRemActive(rem.active);
    setError(null);
  };

  const closeEditReminder = () => {
    setEditingRemId(null);
    setEditingRemOriginal(null);
    setEditRemWhenDirty(false);
  };

  const handleSaveEditReminder = () => {
    if (!editingRemId) return;
    const trimmed = editRemText.trim();
    if (!trimmed) return;
    const patch: Parameters<typeof patchReminder>[1] = {};
    if (!editingRemOriginal || trimmed !== editingRemOriginal.text) patch.text = trimmed;
    if (!editingRemOriginal || editRemTarget !== editingRemOriginal.target) {
      patch.target = editRemTarget;
    }
    if (!editingRemOriginal || editRemActive !== editingRemOriginal.active) {
      patch.active = editRemActive;
    }
    if (editRemWhenDirty) {
      const when = buildWhen(editRemKind, editRemAt, editRemEvery, editRemRrule, editRemCondKind);
      if (!when) return;
      patch.when = when;
    }
    if (Object.keys(patch).length === 0) {
      closeEditReminder();
      return;
    }
    const id = editingRemId;
    void runAction(async () => {
      await patchReminder(id, patch);
      closeEditReminder();
    }, t("attn.reminders.updated"));
  };

  const handleMergeSuggested = async () => {
    const ids = mergeSuggestions
      .filter((item) => item.can_merge)
      .map((item) => item.id)
      .slice(0, 50);
    if (!ids.length) {
      setMergeSuggestions([]);
      return;
    }
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const result = await mergeScheduleItems(ids);
      const mergedCount = result.merged?.length ?? 0;
      const skippedCount = result.skipped?.length ?? 0;
      invalidate(ref);
      try {
        const refreshed = await suggestScheduleMerges(
          ownerSession ? `session:${ownerSession.id}` : undefined,
        );
        const nextList =
          (refreshed.merge_suggestions?.length ?? 0) > 0
            ? refreshed.merge_suggestions
            : (refreshed.other_mergeable ?? []);
        setMergeSuggestions(nextList);
      } catch {
        const handledIds = new Set([
          ...(result.merged ?? []).map((m) => m.scheduled_task_id),
          ...(result.skipped ?? []).map((s) => s.id),
        ]);
        setMergeSuggestions((prev) => prev.filter((item) => !handledIds.has(item.id)));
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

  const handleSendFeedback = () => {
    const trimmed = fbText.trim();
    if (!ownerSession || !trimmed) return;
    void runAction(
      async () => {
        await sendTaskFeedback(ownerSession.id, fbKind, trimmed, task.title || task.uid, ref);
        setFbText("");
      },
      t("attn.feedback.sent", { session: ownerSession.title || ownerSession.id }),
    );
  };

  return (
    <div className="tb-attn-panel">
      {/* Top action icons: star +1 / -1, watch, close/reopen */}
      <div className="tb-attn-toolbar">
        <button
          type="button"
          className="tb-attn-icon-btn star-up"
          disabled={busy}
          aria-pressed={star === 1}
          aria-label={t("attn.star.up")}
          title={t("attn.star.up")}
          onClick={() => handleToggleStar(1)}
        >
          <StarIcon size={14} fill={star === 1 ? "currentColor" : "none"} aria-hidden="true" />
        </button>
        <button
          type="button"
          className="tb-attn-icon-btn"
          disabled={busy}
          aria-pressed={star === -1}
          aria-label={t("attn.star.down")}
          title={t("attn.star.down")}
          onClick={() => handleToggleStar(-1)}
        >
          <ArrowDownIcon size={14} aria-hidden="true" />
        </button>
        <button
          type="button"
          className="tb-attn-icon-btn"
          disabled={busy}
          aria-pressed={watched}
          aria-label={t(watched ? "attn.watch.on" : "attn.watch.off")}
          title={t(watched ? "attn.watch.on" : "attn.watch.off")}
          onClick={handleToggleWatch}
        >
          <EyeIcon size={14} aria-hidden="true" />
        </button>
        <button
          type="button"
          className="tb-attn-icon-btn"
          disabled={busy}
          aria-label={t("attn.note.edit")}
          title={t("attn.note.edit")}
          onClick={() => {
            setNoteDraft(data?.pinned_note ?? "");
            setEditingNote(!editingNote);
          }}
        >
          <PinIcon size={14} aria-hidden="true" />
        </button>
        {isNative && open && (
          <button
            type="button"
            className="tb-attn-icon-btn"
            disabled={busy}
            aria-expanded={closeOpen}
            aria-label={t("attn.close.action")}
            title={t("attn.close.action")}
            onClick={() => setCloseOpen(!closeOpen)}
          >
            <CheckIcon size={14} aria-hidden="true" />
            {t("attn.close.action")}
          </button>
        )}
        {isNative && !open && (
          <button
            type="button"
            className="tb-attn-icon-btn"
            disabled={busy}
            aria-label={t("attn.reopen.action")}
            title={t("attn.reopen.action")}
            onClick={() =>
              void runAction(() => reopenNativeTask(task.uid).then(() => {}), t("attn.reopen.done"))
            }
          >
            <RotateCcwIcon size={14} aria-hidden="true" />
            {t("attn.reopen.action")}
          </button>
        )}
        {age && <TaskAgeChip info={age} expectedBySec={effectiveExpected} />}
      </div>

      {error && (
        <div className="tb-attn-sec">
          <p role="alert" className="tb-attn-error">
            {error}
          </p>
        </div>
      )}
      {status && (
        <div className="tb-attn-sec">
          <p role="status" className="tb-attn-ok">
            {status}
          </p>
        </div>
      )}

      {/* Close gate inline box for native tasks */}
      {isNative && open && closeOpen && (
        <div className="tb-attn-sec">
          <div className="tb-attn-close-box">
            <div className="tb-attn-meta-row">
              <strong>{t("attn.close.heading")}</strong>
              <select
                aria-label={t("attn.close.disposition")}
                value={closeDisposition}
                onChange={(event) => setCloseDisposition(event.target.value as CloseDisposition)}
              >
                <option value="done">{t("attn.close.disposition.done")}</option>
                <option value="cancelled">{t("attn.close.disposition.cancelled")}</option>
                <option value="duplicate">{t("attn.close.disposition.duplicate")}</option>
              </select>
            </div>
            {ckSummary.unticked > 0 && closeGate !== "off" && (
              <p className="tb-attn-error">
                {t(closeGate === "block" ? "attn.close.blocked" : "attn.close.untickedWarn", {
                  count: ckSummary.unticked,
                })}
              </p>
            )}
            <textarea
              className="tb-attn-textarea"
              aria-label={t("attn.close.reasonLabel")}
              placeholder={t("attn.close.reasonPlaceholder")}
              value={closeReason}
              onChange={(event) => setCloseReason(event.target.value)}
            />
            <div className="tb-qadd-actions">
              <Button size="sm" variant="ghost" type="button" onClick={() => setCloseOpen(false)}>
                {t("attn.cancel")}
              </Button>
              <Button
                size="sm"
                type="button"
                disabled={busy || (closeGate === "block" && ckSummary.unticked > 0)}
                onClick={handleCloseNative}
              >
                {t("attn.close.confirm")}
              </Button>
            </div>
          </div>
        </div>
      )}

      {/* Owner, Expected-by, Snooze */}
      <div className="tb-attn-sec">
        <div className="tb-attn-meta-row">
          <span>{t("attn.owner.label")}</span>
          {isNative ? (
            <select
              aria-label={t("attn.owner.label")}
              disabled={busy}
              value={rawOwner ?? "user"}
              onChange={(event) =>
                void runAction(
                  () => patchNativeTask(task.uid, { owner: event.target.value }).then(() => {}),
                  t("attn.saved"),
                )
              }
            >
              <option value="user">{t("attn.owner.me")}</option>
              {liveSessions.map((session) => (
                <option key={session.id} value={`session:${session.id}`}>
                  {session.title || session.id}
                </option>
              ))}
            </select>
          ) : (
            <strong>{ownerSession?.title || t("attn.owner.unassigned")}</strong>
          )}
          <span>{t("attn.expected.label")}</span>
          <button
            type="button"
            className="tb-attn-icon-btn"
            onClick={() => {
              setExpectedDraft(toLocalDateTimeInput(effectiveExpected));
              setEditingExpected(!editingExpected);
            }}
          >
            {effectiveExpected
              ? formatDate(effectiveExpected * 1000, {
                  month: "short",
                  day: "numeric",
                  hour: "2-digit",
                  minute: "2-digit",
                  hourCycle: "h23",
                })
              : t("attn.expected.none")}
          </button>
          <select
            aria-label={t("attn.snooze.label")}
            disabled={busy}
            value=""
            onChange={(event) => {
              const val = event.target.value;
              if (val === "clear") handleSnooze(null);
              else if (val) handleSnooze(Number(val));
            }}
          >
            <option value="">
              {data?.snooze_until && data.snooze_until * 1000 > Date.now()
                ? t("attn.snooze.until", {
                    time: formatDate(data.snooze_until * 1000, {
                      hour: "2-digit",
                      minute: "2-digit",
                      hourCycle: "h23",
                    }),
                  })
                : t("attn.snooze.label")}
            </option>
            <option value="1">{t("attn.snooze.1h")}</option>
            <option value="4">{t("attn.snooze.4h")}</option>
            <option value="24">{t("attn.snooze.24h")}</option>
            {data?.snooze_until && <option value="clear">{t("attn.snooze.clear")}</option>}
          </select>
        </div>
        {editingExpected && (
          <div className="tb-attn-inline-form">
            <input
              type="datetime-local"
              aria-label={t("attn.expected.label")}
              value={expectedDraft}
              onChange={(event) => setExpectedDraft(event.target.value)}
            />
            <Button
              size="sm"
              type="button"
              disabled={busy || !expectedDraft}
              onClick={() =>
                handleSaveExpected(Math.floor(new Date(expectedDraft).getTime() / 1000))
              }
            >
              {t("attn.save")}
            </Button>
            {data?.expected_by != null && (
              <Button
                size="sm"
                variant="ghost"
                type="button"
                disabled={busy}
                onClick={() => handleSaveExpected(null)}
              >
                {t("attn.clear")}
              </Button>
            )}
          </div>
        )}
      </div>

      {/* Pinned note */}
      {(data?.pinned_note || editingNote) && (
        <div className="tb-attn-sec">
          <h5>
            <PinIcon size={13} aria-hidden="true" />
            {t("attn.note.title")}
          </h5>
          {editingNote ? (
            <>
              <textarea
                className="tb-attn-textarea"
                aria-label={t("attn.note.title")}
                placeholder={t("attn.note.placeholder")}
                value={noteDraft}
                onChange={(event) => setNoteDraft(event.target.value)}
              />
              <div className="tb-qadd-actions">
                <Button
                  size="sm"
                  variant="ghost"
                  type="button"
                  onClick={() => setEditingNote(false)}
                >
                  {t("attn.cancel")}
                </Button>
                <Button size="sm" type="button" disabled={busy} onClick={handleSaveNote}>
                  {t("attn.save")}
                </Button>
              </div>
            </>
          ) : (
            <div className="tb-attn-note">
              {data?.pinned_note}
              {data?.pinned_actor && (
                <small>{formatActorName(data.pinned_actor, t("attn.actor.you"))}</small>
              )}
            </div>
          )}
        </div>
      )}

      {/* Checklist */}
      <div className="tb-attn-sec">
        <h5>
          <ListChecksIcon size={13} aria-hidden="true" />
          {t("attn.checklist.title", { done: ckSummary.done, total: ckSummary.total })}
        </h5>
        {checklist.length > 0 && (
          <ul className="tb-attn-checklist">
            {checklist.map((line) => (
              <li key={line.id} className={`tb-attn-ck${line.done ? " done" : ""}`}>
                <input
                  type="checkbox"
                  checked={line.done}
                  disabled={busy}
                  aria-label={line.text}
                  onChange={(event) => {
                    const nextDone = event.target.checked;
                    setEvidenceFor(null);
                    setEvidenceText("");
                    void runAction(() => tickChecklistLine(ref, line.id, nextDone).then(() => {}));
                  }}
                />
                <span>
                  <span className="tb-attn-ck-text">{line.text}</span>
                  <span className="tb-attn-ck-meta">
                    {formatActorName(line.actor, t("attn.actor.you"))}
                    {line.at
                      ? ` · ${formatDate(line.at * 1000, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23" })}`
                      : ""}
                  </span>
                  {line.evidence && <span className="tb-attn-ev">{line.evidence}</span>}
                  {!line.done && evidenceFor !== line.id && (
                    <button
                      type="button"
                      className="tb-attn-link-btn"
                      disabled={busy}
                      onClick={() => {
                        setEvidenceFor(line.id);
                        setEvidenceText("");
                      }}
                    >
                      {t("attn.checklist.completeWithEvidence")}
                    </button>
                  )}
                  {!line.done && evidenceFor === line.id && (
                    <div className="tb-attn-inline-form">
                      <input
                        type="text"
                        aria-label={t("attn.checklist.evidence")}
                        placeholder={t("attn.checklist.evidencePlaceholder")}
                        value={evidenceText}
                        onChange={(event) => setEvidenceText(event.target.value)}
                      />
                      <Button
                        size="sm"
                        type="button"
                        disabled={busy || !evidenceText.trim()}
                        onClick={() =>
                          void runAction(async () => {
                            await tickChecklistLine(ref, line.id, true, evidenceText.trim());
                            setEvidenceFor(null);
                            setEvidenceText("");
                          })
                        }
                      >
                        {t("attn.save")}
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        type="button"
                        onClick={() => {
                          setEvidenceFor(null);
                          setEvidenceText("");
                        }}
                      >
                        {t("attn.cancel")}
                      </Button>
                    </div>
                  )}
                </span>
                <button
                  type="button"
                  className="tb-attn-icon-btn"
                  disabled={busy}
                  aria-label={t("attn.checklist.remove", { text: line.text })}
                  title={t("attn.checklist.remove", { text: line.text })}
                  onClick={() =>
                    void runAction(() => removeChecklistLine(ref, line.id).then(() => {}))
                  }
                >
                  <Trash2Icon size={12} aria-hidden="true" />
                </button>
              </li>
            ))}
          </ul>
        )}
        {checklistSuggestions.length > 0 && (
          <TaskBoardFold
            id={`checklist-suggestions:${ref}`}
            className="tb-attn-ck-sugg"
            summary={
              unmountedSuggestions.length > 0
                ? t("attn.checklist.suggestionsSummary", { count: unmountedSuggestions.length })
                : t("attn.checklist.suggestionsAllAdded", { count: checklistSuggestions.length })
            }
          >
            {unmountedSuggestions.length > 1 && (
              <div className="tb-attn-ck-sugg-bar">
                <Button
                  size="sm"
                  variant="outline"
                  type="button"
                  disabled={busy || checklist.length >= 50}
                  onClick={() => void handleMountAllSuggestions()}
                >
                  {t("attn.checklist.mountAll", { count: unmountedSuggestions.length })}
                </Button>
              </div>
            )}
            <ul className="tb-attn-ck-sugg-list">
              {checklistSuggestions.map((item) => (
                <li key={`${item.origin}:${item.text}`} className={item.mounted ? "mounted" : ""}>
                  <button
                    type="button"
                    className="tb-attn-icon-btn"
                    disabled={busy || item.mounted || checklist.length >= 50}
                    aria-label={
                      item.mounted
                        ? t("attn.checklist.mountedItem", { text: item.text })
                        : t("attn.checklist.mountItem", { text: item.text })
                    }
                    title={
                      item.mounted
                        ? t("attn.checklist.mounted")
                        : t("attn.checklist.mountItem", { text: item.text })
                    }
                    onClick={() => handleMountSuggestion(item)}
                  >
                    {item.mounted ? (
                      <CheckIcon size={12} aria-hidden="true" />
                    ) : (
                      <PlusIcon size={12} aria-hidden="true" />
                    )}
                  </button>
                  <span className="tb-attn-ck-sugg-text">{item.text}</span>
                  <span className="tb-attn-ck-sugg-origin">
                    {t(`attn.checklist.origin.${item.origin}`)}
                  </span>
                </li>
              ))}
            </ul>
          </TaskBoardFold>
        )}
        <form
          className="tb-attn-inline-form"
          onSubmit={(event) => {
            event.preventDefault();
            handleAddChecklist();
          }}
        >
          <input
            type="text"
            aria-label={t("attn.checklist.add")}
            placeholder={t("attn.checklist.addPlaceholder")}
            value={newCheckText}
            onChange={(event) => setNewCheckText(event.target.value)}
          />
          <button
            type="submit"
            className="tb-attn-icon-btn"
            disabled={busy || !newCheckText.trim()}
            aria-label={t("attn.checklist.add")}
            title={t("attn.checklist.add")}
          >
            <PlusIcon size={14} aria-hidden="true" />
          </button>
        </form>
      </div>

      {/* Reminders (when attention hub enabled) */}
      {hubEnabled && (
        <div className="tb-attn-sec">
          <h5>
            <ClockIcon size={13} aria-hidden="true" />
            {t("attn.reminders.title")}
          </h5>
          {taskReminders.map((rem) =>
            editingRemId === rem.id ? (
              <div key={rem.id} className="tb-qadd-form">
                <div className="tb-attn-inline-form">
                  <select
                    aria-label={t("attn.reminders.target")}
                    value={editRemTarget}
                    onChange={(event) => setEditRemTarget(event.target.value)}
                  >
                    <option value="user">{t("attn.owner.me")}</option>
                    {liveSessions.map((session) => (
                      <option key={session.id} value={`session:${session.id}`}>
                        {session.title || session.id}
                      </option>
                    ))}
                  </select>
                  <select
                    aria-label={t("attn.reminders.whenKind")}
                    value={editRemKind}
                    onChange={(event) => {
                      setEditRemKind(event.target.value as WhenKind);
                      setEditRemWhenDirty(true);
                    }}
                  >
                    <option value="at">{t("attn.reminders.kind.at")}</option>
                    <option value="every">{t("attn.reminders.kind.every")}</option>
                    <option value="rrule">{t("attn.reminders.kind.rrule")}</option>
                    <option value="condition">{t("attn.reminders.kind.condition")}</option>
                    <option value="condition_every">
                      {t("attn.reminders.kind.conditionEvery")}
                    </option>
                  </select>
                  {editRemKind === "at" && (
                    <input
                      type="datetime-local"
                      aria-label={t("attn.reminders.atTime")}
                      value={editRemAt}
                      onChange={(event) => {
                        setEditRemAt(event.target.value);
                        setEditRemWhenDirty(true);
                      }}
                    />
                  )}
                  {(editRemKind === "every" || editRemKind === "condition_every") && (
                    <input
                      type="number"
                      min={30}
                      max={10080}
                      aria-label={t("attn.reminders.everyMinutes")}
                      value={editRemEvery}
                      onChange={(event) => {
                        setEditRemEvery(event.target.value);
                        setEditRemWhenDirty(true);
                      }}
                    />
                  )}
                  {editRemKind === "rrule" && (
                    <input
                      type="text"
                      aria-label={t("attn.reminders.rrule")}
                      value={editRemRrule}
                      onChange={(event) => {
                        setEditRemRrule(event.target.value);
                        setEditRemWhenDirty(true);
                      }}
                    />
                  )}
                  {(editRemKind === "condition" || editRemKind === "condition_every") && (
                    <select
                      aria-label={t("attn.reminders.condition")}
                      value={editRemCondKind}
                      onChange={(event) => {
                        setEditRemCondKind(
                          event.target.value as "item_closed" | "checklist_complete",
                        );
                        setEditRemWhenDirty(true);
                      }}
                    >
                      <option value="item_closed">{t("attn.reminders.cond.itemClosed")}</option>
                      <option value="checklist_complete">
                        {t("attn.reminders.cond.checklistComplete")}
                      </option>
                    </select>
                  )}
                </div>
                <input
                  type="text"
                  aria-label={t("attn.reminders.text")}
                  value={editRemText}
                  onChange={(event) => setEditRemText(event.target.value)}
                />
                <div className="tb-qadd-actions">
                  <Button size="sm" variant="ghost" type="button" onClick={closeEditReminder}>
                    {t("attn.cancel")}
                  </Button>
                  <Button
                    size="sm"
                    type="button"
                    disabled={busy || !editRemText.trim()}
                    onClick={handleSaveEditReminder}
                  >
                    {t("attn.save")}
                  </Button>
                </div>
              </div>
            ) : (
              <div key={rem.id} className="tb-attn-rem-item">
                <span>
                  {!rem.active && (
                    <>
                      <span className="tb-attn-ev">{t("attn.reminders.paused")}</span>{" "}
                    </>
                  )}
                  {rem.next_due_at
                    ? `${formatDate(rem.next_due_at * 1000, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23" })} · `
                    : ""}
                  {rem.text}
                </span>
                <div className="tb-attn-rem-actions">
                  <button
                    type="button"
                    className="tb-attn-icon-btn"
                    disabled={busy}
                    aria-label={t(rem.active ? "attn.reminders.pause" : "attn.reminders.resume")}
                    title={t(rem.active ? "attn.reminders.pause" : "attn.reminders.resume")}
                    onClick={() =>
                      void runAction(
                        () => patchReminder(rem.id, { active: !rem.active }).then(() => {}),
                        t("attn.reminders.updated"),
                      )
                    }
                  >
                    {rem.active ? (
                      <PauseIcon size={12} aria-hidden="true" />
                    ) : (
                      <PlayIcon size={12} aria-hidden="true" />
                    )}
                  </button>
                  <button
                    type="button"
                    className="tb-attn-icon-btn"
                    disabled={busy}
                    aria-label={t("attn.reminders.edit")}
                    title={t("attn.reminders.edit")}
                    onClick={() => startEditReminder(rem)}
                  >
                    <PencilIcon size={12} aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    className="tb-attn-icon-btn"
                    disabled={busy}
                    aria-label={t("attn.reminders.delete")}
                    title={t("attn.reminders.delete")}
                    onClick={() => void runAction(() => deleteReminder(rem.id).then(() => {}))}
                  >
                    <Trash2Icon size={12} aria-hidden="true" />
                  </button>
                </div>
              </div>
            ),
          )}
          <form
            className="tb-attn-inline-form"
            onSubmit={(event) => {
              event.preventDefault();
              handleAddReminder();
            }}
          >
            <select
              aria-label={t("attn.reminders.whenKind")}
              value={remKind}
              onChange={(event) => setRemKind(event.target.value as WhenKind)}
            >
              <option value="at">{t("attn.reminders.kind.at")}</option>
              <option value="every">{t("attn.reminders.kind.every")}</option>
              <option value="rrule">{t("attn.reminders.kind.rrule")}</option>
              <option value="condition">{t("attn.reminders.kind.condition")}</option>
              <option value="condition_every">{t("attn.reminders.kind.conditionEvery")}</option>
            </select>
            {remKind === "at" && (
              <input
                type="datetime-local"
                aria-label={t("attn.reminders.atTime")}
                value={remAt}
                onChange={(event) => setRemAt(event.target.value)}
              />
            )}
            {(remKind === "every" || remKind === "condition_every") && (
              <input
                type="number"
                min={30}
                max={10080}
                aria-label={t("attn.reminders.everyMinutes")}
                value={remEvery}
                onChange={(event) => setRemEvery(event.target.value)}
              />
            )}
            {remKind === "rrule" && (
              <input
                type="text"
                aria-label={t("attn.reminders.rrule")}
                value={remRrule}
                onChange={(event) => setRemRrule(event.target.value)}
              />
            )}
            {(remKind === "condition" || remKind === "condition_every") && (
              <select
                aria-label={t("attn.reminders.condition")}
                value={remCondKind}
                onChange={(event) =>
                  setRemCondKind(event.target.value as "item_closed" | "checklist_complete")
                }
              >
                <option value="item_closed">{t("attn.reminders.cond.itemClosed")}</option>
                <option value="checklist_complete">
                  {t("attn.reminders.cond.checklistComplete")}
                </option>
              </select>
            )}
            <input
              type="text"
              aria-label={t("attn.reminders.text")}
              placeholder={t("attn.reminders.textPlaceholder")}
              value={remText}
              onChange={(event) => setRemText(event.target.value)}
            />
            <Button size="sm" type="submit" disabled={busy || !remText.trim()}>
              {t("attn.reminders.add")}
            </Button>
          </form>
          {mergeSuggestions.length > 0 && (
            <div className="tb-attn-sugg">
              <strong>
                <GitMergeIcon size={13} aria-hidden="true" /> {t("attn.reminders.mergeTitle")}
              </strong>
              <p>{t("attn.reminders.mergeHint", { count: mergeSuggestions.length })}</p>
              <div className="tb-attn-sugg-actions">
                <Button
                  size="sm"
                  type="button"
                  disabled={busy}
                  onClick={() => void handleMergeSuggested()}
                >
                  {t("attn.reminders.mergeConfirm")}
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  type="button"
                  onClick={() => setMergeSuggestions([])}
                >
                  {t("attn.reminders.keepSeparate")}
                </Button>
              </div>
            </div>
          )}
        </div>
      )}

      {/* Attention activity */}
      {(data?.events?.length ?? 0) > 0 && (
        <div className="tb-attn-sec">
          <h5>{t("attn.activity.title")}</h5>
          <ul className="tb-attn-events">
            {[...(data?.events ?? [])]
              .reverse()
              .slice(0, 8)
              .map((ev) => (
                <li key={ev.id}>
                  <span>
                    {formatActorName(ev.actor, t("attn.actor.you"))}
                    {" · "}
                    {t(
                      KNOWN_EVENT_KINDS.has(ev.kind)
                        ? `attn.event.${ev.kind}`
                        : "attn.event.generic",
                    )}
                  </span>
                  <time dateTime={new Date(ev.time * 1000).toISOString()}>
                    {formatDate(ev.time * 1000, {
                      month: "short",
                      day: "numeric",
                      hour: "2-digit",
                      minute: "2-digit",
                      hourCycle: "h23",
                    })}
                  </time>
                </li>
              ))}
          </ul>
        </div>
      )}

      {/* Feedback box (queue-mode message to owner session) */}
      {explicitlyUserOwned ? (
        <div className="tb-attn-sec">
          <h5>{t("attn.feedback.title")}</h5>
          <p className="tb-attn-ck-meta">{t("attn.feedback.userOwned")}</p>
        </div>
      ) : ownerSession ? (
        <div className="tb-attn-sec">
          <h5>{t("attn.feedback.title")}</h5>
          <div className="tb-attn-fb-kinds" role="group" aria-label={t("attn.feedback.kind")}>
            {(["change", "question", "approve"] as const).map((kind) => (
              <button
                key={kind}
                type="button"
                aria-pressed={fbKind === kind}
                onClick={() => setFbKind(kind)}
              >
                {t(`attn.feedback.${kind}`)}
              </button>
            ))}
          </div>
          <textarea
            className="tb-attn-textarea"
            aria-label={t("attn.feedback.text")}
            placeholder={t("attn.feedback.placeholder", {
              session: ownerSession.title || ownerSession.id,
            })}
            value={fbText}
            onChange={(event) => setFbText(event.target.value)}
          />
          <div className="tb-qadd-actions">
            <Button
              size="sm"
              type="button"
              disabled={busy || !fbText.trim()}
              onClick={handleSendFeedback}
            >
              <SendIcon size={13} aria-hidden="true" />
              {t("attn.feedback.send")}
            </Button>
          </div>
        </div>
      ) : null}
    </div>
  );
}
