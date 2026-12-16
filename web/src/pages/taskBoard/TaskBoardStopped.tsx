import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { PlayIcon, SquareIcon } from "lucide-react";
import { toast } from "sonner";
import { Link } from "@/lib/routing";
import { boardExitProps } from "@/lib/boardFrame";
import { sendUserMessage } from "@/lib/sessionsApi";
import { isEditorLevel, isOwnerLevel } from "@/lib/permissionsApi";
import { useArchiveConversation } from "@/hooks/useConversations";
import { isConversationUnread, useReadStateSnapshot } from "@/hooks/useUnseenConversations";
import type { BoardSession } from "./taskBoardNative";
import {
  DigestApiError,
  handOverStoppedSession,
  type OverviewRecoveryRowDto,
} from "./taskBoardDigestApi";
import { isStoppedState, sessionActivityState } from "./taskBoardLiveness";
import { boardSessionLink } from "./TaskBoardActions";
import { activityAgentName, boardDuration } from "./taskBoardPresentation";
import { formatNumber, t } from "./taskBoardText";
import type { TimelineTarget } from "./TaskBoardTimeline";

const CONTINUE_DELAY = 4_000;

export function useBoardSessionActions(sessions: ReadonlyMap<string, BoardSession>) {
  const client = useQueryClient();
  const archive = useArchiveConversation();
  const archiving = useRef(new Set<string>());
  const [pending, setPending] = useState<ReadonlySet<string>>(() => new Set());
  const timers = useRef(
    new Map<string, { timer: ReturnType<typeof setTimeout>; toastId: string | number }>(),
  );
  const continuing = useRef(new Set<string>());
  const sessionsRef = useRef(sessions);
  sessionsRef.current = sessions;
  useEffect(() => {
    const scheduled = timers.current;
    return () => {
      for (const { timer, toastId } of scheduled.values()) {
        clearTimeout(timer);
        toast.dismiss(toastId);
      }
      scheduled.clear();
    };
  }, []);

  function markPending(id: string, value: boolean) {
    setPending((previous) => {
      const next = new Set(previous);
      if (value) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  function cancelContinue(id: string) {
    const scheduled = timers.current.get(id);
    if (!scheduled) return;
    clearTimeout(scheduled.timer);
    toast.dismiss(scheduled.toastId);
    timers.current.delete(id);
    continuing.current.delete(id);
    markPending(id, false);
  }

  async function invalidateSessions() {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["taskBoard", "archivedSessions"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "stoppedSessions"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "progress"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "overview"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "sessions"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "session"] }),
    ]);
  }

  function continueSession(id: string, snapshot?: BoardSession) {
    if (continuing.current.has(id) || archiving.current.has(id)) return;
    continuing.current.add(id);
    markPending(id, true);
    const toastId = toast(t("stopped.continuePending"), {
      duration: CONTINUE_DELAY,
      action: { label: t("stopped.undo"), onClick: () => cancelContinue(id) },
    });
    const timer = setTimeout(() => {
      timers.current.delete(id);
      toast.dismiss(toastId);
      void (async () => {
        const latest = sessionsRef.current.get(id) ?? snapshot;
        if (
          !isStoppedState(sessionActivityState(latest)) ||
          latest?.parent_session_id ||
          !isEditorLevel(latest?.permission_level ?? null)
        ) {
          toast.info(t("stopped.continueSkipped"));
          return;
        }
        const result = await sendUserMessage(id, t("stopped.continuePrompt"), undefined, {
          onlyIfStopped: true,
        });
        if (result.denied || !result.queued) throw new Error("Continue was not accepted");
        toast.success(
          t(result.forwarded === false ? "stopped.continueQueued" : "stopped.continueSent"),
        );
        await invalidateSessions();
      })()
        .catch(() => toast.error(t("stopped.continueFailed")))
        .finally(() => {
          continuing.current.delete(id);
          markPending(id, false);
        });
    }, CONTINUE_DELAY);
    timers.current.set(id, { timer, toastId });
  }

  async function handOver(snapshot: BoardSession) {
    const id = snapshot.id;
    const latest = sessionsRef.current.get(id) ?? snapshot;
    if (continuing.current.has(id) || archiving.current.has(id)) return;
    if (
      !isStoppedState(sessionActivityState(latest)) ||
      latest.parent_session_id ||
      !isOwnerLevel(latest.permission_level ?? null)
    ) {
      toast.info(t("stopped.continueSkipped"));
      return;
    }
    continuing.current.add(id);
    markPending(id, true);
    try {
      const next = await handOverStoppedSession(id);
      toast.success(t(next.pending ? "stopped.handoverPending" : "stopped.handoverDone"), {
        description: (
          <Link {...boardExitProps()} to={boardSessionLink(next.id)}>
            {t("stopped.open")}
          </Link>
        ),
      });
    } catch (error) {
      toast.error(t("stopped.handoverFailed"), {
        description: error instanceof DigestApiError ? error.message : undefined,
      });
    } finally {
      continuing.current.delete(id);
      markPending(id, false);
      await invalidateSessions();
    }
  }

  async function setArchived(id: string, archived: boolean) {
    if (archiving.current.has(id) || (continuing.current.has(id) && !timers.current.has(id)))
      return;
    cancelContinue(id);
    archiving.current.add(id);
    try {
      await archive.mutateAsync({ id, archived, keepWorktree: true });
    } catch {
      return;
    } finally {
      archiving.current.delete(id);
    }
    if (archived) {
      toast.success(t("stopped.archived"), {
        action: { label: t("stopped.undo"), onClick: () => void setArchived(id, false) },
      });
    } else {
      toast.success(t("stopped.restored"));
    }
    await invalidateSessions();
  }

  return {
    pending,
    continueSession,
    handOver,
    setArchived,
    archivePendingId: archive.isPending ? archive.variables.id : undefined,
  };
}

type SessionActions = ReturnType<typeof useBoardSessionActions>;

function StoppedRow({
  row,
  actions,
  now,
  host,
  askPrefixes,
  onSelectSession,
  onSelectTask,
}: {
  row: BoardSession;
  actions: SessionActions;
  now: number;
  host?: string;
  askPrefixes: string[];
  onSelectSession: (id: string) => void;
  onSelectTask: (target: TimelineTarget) => void;
}) {
  const unseen = useReadStateSnapshot(() =>
    isConversationUnread(row.id, row.updated_at ?? 0, row.status, {
      lastSeen: row.viewer_last_seen ?? null,
      unread: row.viewer_unread ?? null,
    }),
  );
  const failed = row.liveness === "failed" || row.status === "failed";
  const title = row.linked_task?.title || row.title || row.id;
  const stoppedAt = row.idle_since ?? row.ended_at ?? row.updated_at;
  const duration = stoppedAt == null ? null : boardDuration(Math.max(0, now / 1000 - stoppedAt));
  const text = row.last_message_preview?.trim();
  const preview = failed ? text : stoppedPreview(text, askPrefixes);
  const meta = [
    row.agent_name || (row.agent_id && activityAgentName(row.agent_id)),
    host,
    duration && t(failed ? "stopped.failedFor" : "stopped.stoppedFor", { duration }),
  ]
    .filter(Boolean)
    .join(" · ");
  return (
    <li className="tb-stopped-row">
      <SquareIcon
        size={14}
        fill="currentColor"
        className="tb-stopped-icon"
        data-failed={failed}
        aria-hidden
      />
      <div className="tb-stopped-copy">
        <div className="tb-stopped-title">
          {unseen && <i className="tb-stopped-unread" aria-label={t("stopped.unread")} />}
          {row.linked_task?.key && (
            <button
              className="tb-ov-key"
              type="button"
              onClick={() => onSelectTask(row.linked_task!)}
            >
              {row.linked_task.key}
            </button>
          )}
          <button
            type="button"
            className="tb-stopped-target"
            onClick={() => onSelectSession(row.id)}
          >
            {title}
          </button>
        </div>
        <StoppedSessionTags row={row} />
        {preview && <p className="tb-stopped-preview">{preview}</p>}
        {meta && <p className="tb-stopped-meta">{meta}</p>}
      </div>
      <div className="tb-stopped-actions">
        <Link {...boardExitProps()} className="tb-ov-btn" to={boardSessionLink(row.id)}>
          {t("stopped.open")}
        </Link>
        <StoppedSessionActions row={row} actions={actions} primary />
      </div>
    </li>
  );
}

export function recoveryReason(row: OverviewRecoveryRowDto) {
  if (row.category === "leftover_resources") {
    return [
      row.has_dirty_worktree && t("stopped.dirty"),
      row.held_terminal_count ? t("stopped.terminals", { count: row.held_terminal_count }) : null,
    ]
      .filter(Boolean)
      .join(" · ");
  }
  return row.category ? t(`stopped.${row.category}`) : row.reason_text;
}

function compactTokens(value: number) {
  return formatNumber(value, { notation: "compact", maximumFractionDigits: 1 }).replace("K", "k");
}

export function RecoveryContext({ row }: { row: BoardSession }) {
  const tokens =
    row.recovery?.context_tokens ?? Number(row.labels?.["omnigent.last_context_tokens"]);
  const windowSize =
    row.recovery?.context_window ?? Number(row.labels?.["omnigent.last_context_window"]);
  return (
    <>
      {row.warm_state === "cold" && <span className="tb-recovery-cold">{t("stopped.cold")}</span>}
      {tokens >= 0 && windowSize > 0 && (
        <span className="tb-recovery-size">
          {compactTokens(tokens)} / {compactTokens(windowSize)}
        </span>
      )}
    </>
  );
}

export function StoppedSessionTags({ row }: { row: BoardSession }) {
  const tokens = Number(row.labels?.["omnigent.last_context_tokens"]);
  const contextWindow = Number(row.labels?.["omnigent.last_context_window"]);
  const context = contextWindow > 0 ? (100 * tokens) / contextWindow : 0;
  const failed = row.liveness === "failed" || row.status === "failed";
  return (
    <span className="tb-stopped-tags">
      {row.recovery && <span>{recoveryReason(row.recovery)}</span>}
      {row.recovery && <RecoveryContext row={row} />}
      {row.reply_state === "needs_reply" && (
        <span data-tone="warning">{t("sessions.badge.reply")}</span>
      )}
      {!row.recovery && failed && <span data-tone="failed">{t("stopped.failed")}</span>}
      {!row.recovery && context >= 90 && (
        <span data-tone="warning">{t("stopped.context", { percent: formatNumber(context) })}</span>
      )}
      {row.linked_task?.waitingNote && (
        <span data-tone="warning" title={row.linked_task.waitingNote}>
          {t("stopped.recordedNote")}
        </span>
      )}
      {row.parent_session_id && <span>{t("stopped.child")}</span>}
      {row.possibly_stuck && <span data-tone="warning">{t("stopped.possiblyStuck")}</span>}
    </span>
  );
}

export interface StoppedListProps {
  rows: BoardSession[];
  count: number;
  loading: boolean;
  failed: boolean;
  retry: () => void;
  history: BoardSession[];
  now: number;
  actions: SessionActions;
  projectNames: ReadonlyMap<string, string>;
  hostNames: ReadonlyMap<string, string>;
  askPrefixes: string[];
  onSelectSession: (id: string) => void;
  onSelectTask: (target: TimelineTarget) => void;
  onOpenSessions: () => void;
}

export function TaskBoardStoppedList({
  rows,
  count,
  loading,
  failed,
  retry,
  history,
  now,
  actions,
  projectNames,
  hostNames,
  askPrefixes,
  onSelectSession,
  onSelectTask,
  onOpenSessions,
}: StoppedListProps) {
  const [showHistory, setShowHistory] = useState(false);
  const [limit, setLimit] = useState(50);
  const groups = new Map<string, BoardSession[]>();
  for (const row of rows) {
    if (actions.pending.has(row.id)) continue;
    const project = row.project_id ?? "";
    const group = groups.get(project);
    if (group) group.push(row);
    else groups.set(project, [row]);
  }
  return (
    <section className="tb-ov-sect tb-stopped-list" aria-label={t("stopped.title")}>
      <header className="tb-ov-sect-head">
        <h2>
          <SquareIcon size={14} fill="currentColor" aria-hidden />
          {t("stopped.title")} {count}
        </h2>
        <button type="button" className="tb-ov-link tb-ov-head-end" onClick={onOpenSessions}>
          {t("stopped.openSessions")}
        </button>
      </header>
      {failed ? (
        <div className="tb-ov-sect-body" role="alert">
          {t("stopped.loadFailed")}{" "}
          <button type="button" className="tb-ov-link" onClick={retry}>
            {t("board.retry")}
          </button>
        </div>
      ) : loading ? (
        <p className="tb-ov-sect-body" role="status">
          {t("board.loading")}
        </p>
      ) : groups.size === 0 ? (
        <p className="tb-ov-sect-body tb-ov-empty">{t("stopped.empty")}</p>
      ) : (
        [...groups].map(([project, items]) => (
          <div className="tb-stopped-group" key={project}>
            <h3>
              {(project && projectNames.get(project)) ||
                t(project ? "stopped.project" : "tag.noProject")}{" "}
              <span>{items.length}</span>
            </h3>
            <ul>
              {items.map((row) => {
                const host = row.effective_host_id ?? row.host_id;
                return (
                  <StoppedRow
                    key={row.id}
                    row={row}
                    now={now}
                    actions={actions}
                    host={host ? (hostNames.get(host) ?? host) : undefined}
                    askPrefixes={askPrefixes}
                    onSelectSession={onSelectSession}
                    onSelectTask={onSelectTask}
                  />
                );
              })}
            </ul>
          </div>
        ))
      )}
      {history.length > 0 && (
        <details
          className="tb-stopped-history"
          open={showHistory}
          onToggle={(e) => setShowHistory(e.currentTarget.open)}
        >
          <summary>
            {t("stopped.history")}
            {" · "}
            {history.length}
          </summary>
          {showHistory && (
            <>
              <ul>
                {history.slice(0, limit).map((row) => (
                  <StoppedRow
                    key={row.id}
                    row={row}
                    actions={actions}
                    now={now}
                    host={hostNames.get(row.effective_host_id ?? row.host_id ?? "")}
                    askPrefixes={askPrefixes}
                    onSelectSession={onSelectSession}
                    onSelectTask={onSelectTask}
                  />
                ))}
              </ul>
              {limit < history.length && (
                <button
                  type="button"
                  className="tb-ov-btn"
                  onClick={() => setLimit((value) => value + 50)}
                >
                  {t("stopped.loadMore")}
                </button>
              )}
            </>
          )}
        </details>
      )}
    </section>
  );
}

function stoppedPreview(text: string | undefined, askPrefixes: string[]) {
  if (!text) return;
  const lines = text.split("\n").map((line) => line.trim());
  const preferred = lines
    .reverse()
    .find((line) => askPrefixes.some((prefix) => line.startsWith(prefix)));
  return preferred ?? text.split(/\n\s*\n/).at(-1);
}

export function StoppedSessionActions({
  row,
  actions,
  primary = false,
}: {
  row: BoardSession;
  actions: SessionActions;
  primary?: boolean;
}) {
  const id = row.id;
  const level = row.permission_level ?? null;
  return (
    <>
      {isOwnerLevel(level) && (
        <button
          type="button"
          className="tb-ov-btn"
          disabled={actions.archivePendingId === id}
          onClick={() => void actions.setArchived(id, true)}
        >
          {t("stopped.archive")}
        </button>
      )}
      {!row.parent_session_id &&
        isEditorLevel(level) &&
        isStoppedState(sessionActivityState(row)) && (
          <button
            type="button"
            className={primary ? "tb-ov-btn tb-stopped-primary" : "tb-ov-btn"}
            disabled={actions.pending.has(id) || actions.archivePendingId === id}
            onClick={() => actions.continueSession(id, row)}
          >
            {!primary && <PlayIcon size={14} aria-hidden />}
            {t("stopped.continue")}
          </button>
        )}
      {!row.parent_session_id &&
        isOwnerLevel(level) &&
        row.recovery?.actions.includes("handover") &&
        isStoppedState(sessionActivityState(row)) && (
          <button
            type="button"
            className="tb-ov-btn"
            disabled={actions.pending.has(id) || actions.archivePendingId === id}
            onClick={() => void actions.handOver(row)}
          >
            {t("stopped.handover")}
          </button>
        )}
    </>
  );
}
