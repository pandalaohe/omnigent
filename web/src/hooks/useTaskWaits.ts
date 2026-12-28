import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";
import { useEffect, useMemo, useSyncExternalStore } from "react";
import { create } from "zustand";
import { workflowQuestionStep } from "@/lib/blocks";
import { indexWaits } from "@/lib/taskWaitFacts";
import { authenticatedFetch, getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { journalMarkerId } from "@/lib/taskActivity";
import type { SessionTasksView } from "./useSessionTasks";
import { useConversationEntryValue } from "./useConversationEntryState";
import type { SendTaskReceipt } from "@/store/sessionTasksActions";

interface WaitRecord {
  anchor?: string;
  form?: boolean;
  receipt?: "sending" | "failed" | "accepted";
  missing?: boolean;
}
type WaitRecords = Record<string, WaitRecord>;
const useWaitRecords = create<Record<string, WaitRecords>>(() => ({}));

export function receiptId(session: string, entry: string): string {
  const bytes = new TextEncoder().encode(JSON.stringify([session, entry, "handled"]));
  return bytesToHex(sha256(bytes).slice(0, 16));
}

function restore(key: string, viewer: string | null): WaitRecords {
  try {
    const value: unknown = viewer && JSON.parse(localStorage.getItem(key) ?? "null");
    if (value && typeof value === "object" && !Array.isArray(value)) {
      return Object.fromEntries(
        Object.entries(value).filter(
          ([, record]) =>
            record &&
            typeof record === "object" &&
            (typeof record.anchor === "string" || record.receipt === "accepted"),
        ),
      );
    }
  } catch {
    // Blocked storage still permits in-memory navigation.
  }
  return {};
}

function save(key: string, viewer: string | null, records: WaitRecords) {
  useWaitRecords.setState({ [key]: records });
  if (!viewer) return;
  try {
    const persisted = Object.fromEntries(
      Object.entries(records).flatMap<[string, WaitRecord]>(([id, record]) => {
        if (record.receipt === "accepted") return [[id, { receipt: "accepted" }]];
        if (record.anchor) return [[id, { anchor: record.anchor, form: record.form }]];
        return [];
      }),
    );
    if (Object.keys(persisted).length) localStorage.setItem(key, JSON.stringify(persisted));
    else localStorage.removeItem(key);
  } catch {
    // Private browsing or storage quota.
  }
}

export interface TaskWait {
  original?: string;
  retryNotification?: boolean;
  entry: string;
  target: string;
  form: boolean;
  opened: boolean;
  missing: boolean;
  receipt?: WaitRecord["receipt"];
  report?: () => Promise<void>;
  open: () => void;
}

/** Match only the latest status of a step, never a similarly named task or an older question. */
export function useTaskWaits(
  session: string | null,
  tasks: SessionTasksView,
  send?: SendTaskReceipt,
) {
  const viewer = useSyncExternalStore(subscribeIdentity, getCurrentUserId);
  const key = "task-waits:" + JSON.stringify([viewer, session]);
  const restored = useMemo(() => restore(key, viewer), [key, viewer]);
  const records = useWaitRecords((state) => state[key]) ?? restored;
  const current = () => useWaitRecords.getState()[key] ?? restored;
  const update = (id: string, record: WaitRecord) =>
    save(key, viewer, { ...current(), [id]: record });
  const active = tasks.progress.filter((item) => item.status?.content.status === "needs_input");
  const facts = useConversationEntryValue(session, (state) =>
    active.length ? indexWaits(state.blocks) : null,
  );
  const pending = useConversationEntryValue(session, (state) => state.pendingUserMessages);
  const replayed = new Set(
    pending.filter((input) => input.received || input.replayed).map((input) => input.stableId),
  );
  const waits = new Map<string, TaskWait>();
  const live = new Set<string>();
  const accepted = new Set<string>();
  for (const { step, status } of active) {
    if (!session || !status) continue;
    const { id, content } = status;
    live.add(id);
    const record = records[id];
    const card = facts?.questions.get(id);
    const question = card && workflowQuestionStep(card, session) === step.id ? card : undefined;
    const answer = facts?.answers.get(id);
    const form = question !== undefined || record?.form === true || !!answer;
    const manual = !!tasks.plan && !form && content.user_action === "manual_receipt";
    const source = content.carried_from as Record<string, unknown> | undefined;
    const original =
      source?.successor === session &&
      source.step === step.id &&
      typeof source.session_id === "string" &&
      typeof source.message_id === "string"
        ? `/c/${encodeURIComponent(source.session_id)}?message=${encodeURIComponent(source.message_id)}`
        : undefined;
    const planId = tasks.plan?.id;
    const retryNotification =
      !!original && content.retry_notification === true && record?.receipt !== "accepted";
    const allowed = source
      ? original && (content.response_owner === "successor" || retryNotification)
      : !tasks.motherPlan;
    const stableId = manual ? receiptId(session, id) : "";
    const handled =
      (!!content.pending_receipt && !retryNotification) ||
      record?.receipt === "accepted" ||
      (question?.status === "responded" && question.response?.action === "accept") ||
      (!!answer &&
        (!question || answer === question.elicitationId) &&
        (!record?.anchor || answer === record.anchor)) ||
      (manual &&
        (replayed.has(stableId) ||
          facts?.confirmed.has(stableId) ||
          (record?.receipt !== "failed" && facts?.delivered.has(stableId))));
    if (handled) accepted.add(id);
    if (
      !handled &&
      !original &&
      (form
        ? question?.status !== "pending" && !record?.anchor
        : !manual && content.user_action !== "reply_only")
    )
      continue;
    const target =
      question?.elicitationId ??
      answer ??
      record?.anchor ??
      (typeof content.message_id === "string" ? content.message_id : journalMarkerId(id));
    waits.set(step.id, {
      original,
      retryNotification,
      entry: id,
      target,
      form,
      opened: !handled && record?.anchor === target,
      missing: !!record?.missing,
      receipt: handled ? "accepted" : record?.receipt,
      open: () => {
        if (!handled) update(id, { ...current()[id], anchor: target, form, missing: false });
      },
      report:
        manual && allowed && send && !handled && planId
          ? async () => {
              const before = current()[id];
              if (before?.receipt === "sending" || before?.receipt === "accepted") return;
              update(id, { ...before, receipt: "sending" });
              let ok = false;
              try {
                if (source) {
                  const params = new URLSearchParams({ step: step.id, plan_id: planId });
                  const response = await authenticatedFetch(
                    `/v1/sessions/${encodeURIComponent(session)}/journal/handled/${encodeURIComponent(id)}?${params}`,
                    { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" },
                  );
                  ok = response.status === 204;
                } else {
                  ok = await send(
                    `I have handled step ${JSON.stringify(step.id)}. Check evidence once for wait ${id} and record the result with recheck_of=${id}. This receipt grants no new authority.`,
                    stableId,
                  );
                }
              } catch {
                // A transport failure leaves this same receipt available for retry.
              }
              const last = current()[id];
              if (last?.receipt === "sending")
                update(id, ok ? { receipt: "accepted" } : { ...last, receipt: "failed" });
            }
          : undefined,
    });
  }

  // A cold/partial journal cannot disprove a saved anchor. A missing card isn't a resolution.
  const loading = useConversationEntryValue(session, (state) => state.loadingConversation);
  useEffect(() => {
    if (
      !session ||
      loading ||
      tasks.loading ||
      !tasks.journalSupported ||
      tasks.journal.error ||
      tasks.journal.hydrated === false
    )
      return;
    const previous = current();
    const entries = Object.entries(previous);
    const next = Object.fromEntries(entries.filter(([id]) => live.has(id)));
    let changed = entries.length !== Object.keys(next).length;
    for (const id of accepted) {
      if (previous[id]?.receipt !== "accepted") {
        next[id] = { receipt: "accepted" };
        changed = true;
      }
    }
    if (changed) save(key, viewer, next);
  });
  return {
    waits,
    unavailable: (target: string) => {
      for (const [id, value] of Object.entries(current())) {
        if (value.anchor === target && !value.missing) update(id, { ...value, missing: true });
      }
    },
  };
}
