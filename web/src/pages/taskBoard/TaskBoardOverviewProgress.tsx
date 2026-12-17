import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { FolderTreeIcon } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { showToast } from "@/components/ui/toast";
import { Link } from "@/lib/routing";
import { boardExitProps } from "@/lib/boardFrame";
import { formatAgeChip, patchAttentionItem, patchNativeTask, taskRef } from "./taskAttentionApi";
import { boardSessionLink } from "./TaskBoardActions";
import type { BoardTask } from "./taskBoardData";
import { readBoardJson } from "./taskBoardRead";
import { RecoveryContext, recoveryReason, type StoppedListProps } from "./TaskBoardStopped";
import { recoverySession } from "./taskBoardLiveness";
import type { TimelineTarget } from "./TaskBoardTimeline";
import {
  DigestApiError,
  formatReasonLabel,
  formatRemainingAcceptance,
  formatStatusLabel,
  invalidateDigestQueries,
  isOfferUndoable,
  offerSourceId,
  offerUndoDurationMs,
  respondAcceptanceOffer,
  shelveAsk,
  undoAcceptanceOffer,
  useOverviewProgress,
  type DigestCounts,
  type OfferMutationDto,
  type OverviewActionRowDto,
  type OverviewFilterMode,
  type OverviewProgressResponse,
  type OverviewProjectCardDto,
  type OverviewRecoveryRowDto,
} from "./taskBoardDigestApi";
import type { MergedOverview, OverviewTaskItem } from "./taskBoardOverviewData";
import type { SessionScope } from "./taskBoardSessionData";
import { formatNumber, t } from "./taskBoardText";
import "./taskBoardDigest.css";

function useIsPhoneWidth(): boolean {
  const [phone, setPhone] = useState(() =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(max-width: 639px)").matches
      : false,
  );
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia("(max-width: 639px)");
    const onChange = () => setPhone(mq.matches);
    onChange();
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  return phone;
}

function buildFallbackOverviewProgress({
  merged,
  stopped,
  unattendedTasks,
  filter,
  pageSize,
  cursorIndex,
}: {
  merged: MergedOverview;
  stopped: StoppedListProps;
  unattendedTasks: OverviewTaskItem[];
  filter: OverviewFilterMode;
  pageSize: number;
  cursorIndex: number;
}): OverviewProgressResponse {
  const countsByProj = new Map<string, DigestCounts>();
  const ensureCounts = (pk: string): DigestCounts => {
    let entry = countsByProj.get(pk);
    if (!entry) {
      entry = {
        shelved: 0,
        done_48h: 0,
        awaiting_acceptance: 0,
        needs_you: 0,
        running: 0,
        not_moving: 0,
        possible_related: 0,
      };
      countsByProj.set(pk, entry);
    }
    return entry;
  };

  const projectsAll: OverviewProjectCardDto[] = merged.activeProjects.map((proj) => {
    const c = ensureCounts(proj.key);
    c.needs_you = proj.wait;
    c.running = proj.run;
    c.not_moving = Math.max(0, proj.rest + proj.stalled);
    c.done_48h = proj.done24;
    c.shelved = proj.shelved;
    return {
      project_key: proj.key,
      project_name: proj.name || t("digest.unassignedProject"),
      counts: c,
      headline: t("overview.projects.summary", {
        now: formatNumber(proj.now),
        rest: formatNumber(proj.rest),
        done24: formatNumber(proj.done24),
      }),
      top_need:
        proj.wait > 0
          ? {
              ask_id: null,
              title: t("digest.status.needs_you"),
              status: "needs_you",
              reason_code: null,
              reason: t("digest.status.needs_you"),
            }
          : proj.stalled > 0
            ? {
                ask_id: null,
                title: t("digest.reason.inactive_72h"),
                status: "not_moving",
                reason_code: "inactive_72h",
                reason: t("digest.reason.inactive_72h"),
              }
            : null,
      last_activity_at: null,
      last_organized_at: null,
      dirty: false,
    };
  });

  const actionRowsAll: OverviewActionRowDto[] = unattendedTasks.map((task) => ({
    project_key: task.projectKey ?? "",
    project_name:
      stopped.projectNames.get(task.projectKey ?? "") ??
      (task.projectKey || t("digest.unassignedProject")),
    kind: "unlinked_item",
    ask_id: null,
    source: task.source,
    uid: task.uid,
    title: [task.key, task.title].filter(Boolean).join(" · "),
    status: "not_moving",
    reason_code: "inactive_72h",
    reason_text: t("digest.reason.inactive_72h"),
    waiting_note: task.waitingNote ?? null,
    blocker_title: null,
    current_sessions: [],
    pending_offer: null,
    updated_at: task.at ?? merged.overview.asOf,
    actions: ["resume_new_session", "shelve"],
  }));

  const recoveryRowsAll: OverviewRecoveryRowDto[] = stopped.rows.map((row) => {
    if (row.recovery) return row.recovery;
    const pk = row.project_id ?? "";
    const failed = row.liveness === "failed" || row.status === "failed";
    return {
      session_id: row.id,
      project_key: pk,
      project_name: stopped.projectNames.get(pk) ?? (pk || t("digest.unassignedProject")),
      kind: "session_recovery",
      ask_id: null,
      source: row.linked_task?.source ?? null,
      uid: row.linked_task?.uid ?? null,
      title: row.linked_task?.title || row.title || row.id,
      status: "not_moving",
      reason_code: failed ? "session_failed" : "session_stopped",
      reason_text: failed ? t("digest.reason.session_failed") : t("digest.reason.session_stopped"),
      waiting_note: row.last_message_preview ?? null,
      blocker_title: null,
      current_sessions: [row.id],
      pending_offer: null,
      affected_count: 1,
      actions: failed
        ? ["view_failed_session", "resume", "shelve", "close_session"]
        : ["resume", "shelve", "close_session"],
      updated_at: merged.overview.asOf,
    };
  });

  const filteredProjects =
    filter === "running" ? projectsAll.filter((p) => p.counts.running > 0) : projectsAll;
  const runningProjCount = projectsAll.filter((p) => p.counts.running > 0).length;

  const start = Math.max(0, cursorIndex);
  const viewKind =
    filter === "need" ? "action_rows" : filter === "stopped" ? "recovery_rows" : "projects";
  const sliceProjects =
    viewKind === "projects" ? filteredProjects.slice(start, start + pageSize) : [];
  const sliceRows =
    viewKind === "action_rows"
      ? actionRowsAll.slice(start, start + pageSize)
      : viewKind === "recovery_rows"
        ? recoveryRowsAll.slice(start, start + pageSize)
        : [];
  const totalInView =
    viewKind === "projects"
      ? filteredProjects.length
      : viewKind === "action_rows"
        ? actionRowsAll.length
        : recoveryRowsAll.length;
  const hasMore = start + pageSize < totalInView;

  return {
    as_of: merged.overview.asOf,
    filter,
    view_kind: viewKind,
    backfill_days: 7,
    filter_counts: {
      all: projectsAll.length,
      need: actionRowsAll.length,
      stopped: recoveryRowsAll.length,
      running: runningProjCount,
    },
    totals: {
      shelved: merged.overview.tiles.shelved,
      done_48h: merged.overview.tiles.done24,
      awaiting_acceptance: 0,
      needs_you: merged.overview.tiles.waitingTasks,
      running: merged.overview.tiles.runningTasks,
      not_moving: merged.overview.tiles.otherOpen,
      possible_related: 0,
      active_projects: projectsAll.length,
      summary_line: t("overview.projects.title"),
    },
    projects: sliceProjects,
    rows: sliceRows,
    has_more: hasMore,
    next_cursor: hasMore ? String(start + pageSize) : null,
  };
}

function ProjectCard({
  project,
  onSelectProject,
}: {
  project: OverviewProjectCardDto;
  onSelectProject: (projectKey: string) => void;
}) {
  const c = project.counts;
  const total = Math.max(
    1,
    c.awaiting_acceptance + c.needs_you + c.running + c.not_moving + c.done_48h,
  );
  const pct = (val: number) => `${(100 * val) / total}%`;
  const subText = project.top_need?.reason || project.headline || t("digest.summaryLineFallback");
  const updatedTime = project.last_activity_at
    ? formatAgeChip(
        Math.max(0, Math.floor((Date.now() - Date.parse(project.last_activity_at)) / 1000)),
      )
    : null;
  const countsLabel = t("digest.card.counts", {
    awaiting: formatNumber(c.awaiting_acceptance),
    needs: formatNumber(c.needs_you),
    running: formatNumber(c.running),
    done: formatNumber(c.done_48h),
    shelved: formatNumber(c.shelved),
  });

  return (
    <button
      type="button"
      className="tb-dg-ov-card"
      data-testid={`dg-ov-card-${project.project_key || "__none"}`}
      aria-label={t("digest.filter.openProject", { name: project.project_name })}
      onClick={() => onSelectProject(project.project_key)}
    >
      <div className="tb-dg-ov-card-top">
        <FolderTreeIcon className="size-3.5 shrink-0" aria-hidden="true" />
        <span className="tb-dg-ov-card-name" title={project.project_name}>
          {project.project_name}
        </span>
        {updatedTime && <span className="tb-ov-muted">{updatedTime}</span>}
      </div>
      <div className="tb-dg-ov-bar" aria-hidden="true">
        {c.awaiting_acceptance > 0 && (
          <i className="tb-dg-seg-accept" style={{ width: pct(c.awaiting_acceptance) }} />
        )}
        {c.needs_you > 0 && <i className="tb-dg-seg-wait" style={{ width: pct(c.needs_you) }} />}
        {c.running > 0 && <i className="tb-dg-seg-run" style={{ width: pct(c.running) }} />}
        {c.not_moving > 0 && <i className="tb-dg-seg-idle" style={{ width: pct(c.not_moving) }} />}
        {c.done_48h > 0 && <i className="tb-dg-seg-done" style={{ width: pct(c.done_48h) }} />}
      </div>
      <p className="tb-dg-ov-card-sub" title={subText}>
        {subText}
      </p>
      <span className="tb-dg-ov-card-meta" title={countsLabel}>
        {countsLabel}
      </span>
    </button>
  );
}

export function TaskBoardOverviewProgress({
  digestAvailable,
  merged,
  stopped,
  unattendedTasks,
  onSelectProject,
  onSelectTask,
  onSelectAsk,
  onSelectSession,
  onOpenSessions,
}: {
  digestAvailable: boolean;
  merged: MergedOverview;
  stopped: StoppedListProps;
  unattendedTasks: OverviewTaskItem[];
  onSelectProject: (projectKey: string) => void;
  onSelectTask: (target: TimelineTarget) => void;
  onSelectAsk?: (askId: string) => void;
  onSelectSession: (sessionId: string) => void;
  onOpenSessions: (scope: SessionScope) => void;
}) {
  const queryClient = useQueryClient();
  const isPhone = useIsPhoneWidth();
  const [filter, setFilter] = useState<OverviewFilterMode>("all");
  const [cursorStack, setCursorStack] = useState<string[]>([]);
  const [quietOpen, setQuietOpen] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [rejectTarget, setRejectTarget] = useState<OverviewActionRowDto | null>(null);
  const [rejectText, setRejectText] = useState("");
  const [rejectError, setRejectError] = useState<string | null>(null);

  const pageSize = filter === "need" || filter === "stopped" ? (isPhone ? 2 : 3) : isPhone ? 2 : 4;
  const currentCursor = cursorStack.at(-1) ?? null;

  useEffect(() => {
    setCursorStack([]);
    setRejectTarget(null);
    setRejectText("");
    setRejectError(null);
  }, [filter, pageSize]);

  const progressQuery = useOverviewProgress({
    filter,
    cursor: currentCursor,
    pageSize,
    enabled: digestAvailable,
  });

  const data: OverviewProgressResponse | undefined = digestAvailable
    ? progressQuery.data
    : buildFallbackOverviewProgress({
        merged,
        stopped,
        unattendedTasks,
        filter,
        pageSize,
        cursorIndex: currentCursor ? Number(currentCursor) || 0 : 0,
      });

  const counts = data?.filter_counts ?? {
    all: merged.activeProjects.length,
    need: unattendedTasks.length,
    stopped: stopped.count,
    running: merged.activeProjects.filter((p) => p.run > 0).length,
  };

  async function runWithBusy(key: string, fn: () => Promise<void>) {
    if (busyKey) return;
    setBusyKey(key);
    try {
      await fn();
    } finally {
      setBusyKey(null);
    }
  }

  async function handleUndoOffer(decided: OfferMutationDto) {
    await runWithBusy(`undo:${decided.offer_id}`, async () => {
      try {
        const res = await undoAcceptanceOffer(decided.offer_id, {
          source: offerSourceId(decided),
          expected_rev: decided.responded_rev,
        });
        await invalidateDigestQueries(queryClient);
        if (res.conflict) {
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        toast.success(t("digest.actions.undoneToast"));
      } catch (err) {
        if (err instanceof DigestApiError && err.conflict) {
          await invalidateDigestQueries(queryClient);
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleAccept(row: OverviewActionRowDto) {
    const offer = row.pending_offer;
    if (!offer) return;
    await runWithBusy(`accept:${offer.offer_id}`, async () => {
      try {
        const res = await respondAcceptanceOffer(offer.offer_id, {
          decision: "accept",
          source: offer.source,
          expected_rev: offer.responded_rev,
        });
        if (res.conflict) {
          void invalidateDigestQueries(queryClient);
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        const decided = res.offer;
        const duration = offerUndoDurationMs(decided);
        toast.success(t("digest.actions.acceptedToast"), {
          ...(duration !== undefined ? { duration } : {}),
          action: isOfferUndoable(decided)
            ? {
                label: t("digest.actions.undo"),
                onClick: () => void handleUndoOffer(decided),
              }
            : undefined,
        });
        void invalidateDigestQueries(queryClient);
      } catch (err) {
        if (err instanceof DigestApiError && err.conflict) {
          void invalidateDigestQueries(queryClient);
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleSubmitReject() {
    if (!rejectTarget?.pending_offer) return;
    const trimmed = rejectText.trim();
    if (!trimmed) {
      setRejectError(t("digest.actions.rejectEmpty"));
      return;
    }
    const offer = rejectTarget.pending_offer;
    await runWithBusy(`reject:${offer.offer_id}`, async () => {
      try {
        const res = await respondAcceptanceOffer(offer.offer_id, {
          decision: "reject",
          feedback: trimmed,
          source: offer.source,
          expected_rev: offer.responded_rev,
        });
        setRejectTarget(null);
        setRejectText("");
        setRejectError(null);
        if (res.conflict) {
          void invalidateDigestQueries(queryClient);
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        const decided = res.offer;
        const duration = offerUndoDurationMs(decided);
        toast.success(t("digest.actions.rejectedToast"), {
          ...(duration !== undefined ? { duration } : {}),
          action: isOfferUndoable(decided)
            ? {
                label: t("digest.actions.undo"),
                onClick: () => void handleUndoOffer(decided),
              }
            : undefined,
        });
        void invalidateDigestQueries(queryClient);
      } catch (err) {
        if (err instanceof DigestApiError && err.conflict) {
          void invalidateDigestQueries(queryClient);
          setRejectTarget(null);
          showToast(t("digest.actions.conflictToast"));
          return;
        }
        setRejectError(t("digest.actions.failedToast"));
      }
    });
  }

  async function handleShelve(row: OverviewActionRowDto | OverviewRecoveryRowDto) {
    const key = `shelve:${row.ask_id ?? `${row.source}:${row.uid}`}`;
    await runWithBusy(key, async () => {
      try {
        if (row.ask_id) {
          await shelveAsk(row.ask_id, true);
          await invalidateDigestQueries(queryClient);
          toast.success(t("digest.actions.shelvedToast"), {
            action: {
              label: t("digest.actions.undo"),
              onClick: () => {
                void shelveAsk(row.ask_id!, false).then(() => invalidateDigestQueries(queryClient));
              },
            },
          });
          return;
        }
        if (row.source && row.uid) {
          if (row.source === "native") {
            const task = await readBoardJson<BoardTask & { sequence?: number }>(
              `/v1/me/tasks/item?${new URLSearchParams({ source: "native", uid: row.uid })}`,
            );
            await patchNativeTask(row.uid, { shelved: true, expected_sequence: task.sequence });
          } else {
            await patchAttentionItem(taskRef({ "omnigent.ai:source": row.source, uid: row.uid }), {
              board_mark: "shelved",
            });
          }
          await invalidateDigestQueries(queryClient);
          toast.success(t("digest.actions.shelvedToast"), {
            action: {
              label: t("digest.actions.undo"),
              onClick: () => {
                const undoCall =
                  row.source === "native"
                    ? patchNativeTask(row.uid!, { shelved: false })
                    : patchAttentionItem(
                        taskRef({ "omnigent.ai:source": row.source!, uid: row.uid! }),
                        { board_mark: null },
                      );
                void undoCall.then(() => invalidateDigestQueries(queryClient));
              },
            },
          });
        }
      } catch {
        toast.error(t("digest.actions.failedToast"));
      }
    });
  }

  const pageNumber = cursorStack.length + 1;
  const hasPrev = cursorStack.length > 0;
  const hasNext = Boolean(data?.has_more && data?.next_cursor);

  return (
    <section
      className="tb-ov-sect"
      data-testid="overview-project-progress"
      aria-label={t("overview.projects.title")}
    >
      <header className="tb-dg-ov-head">
        <h2>
          <FolderTreeIcon className="size-4 shrink-0" aria-hidden="true" />
          <span>{t("overview.projects.title")}</span>
        </h2>

        <div className="tb-dg-pills" role="group" aria-label={t("digest.filter.label")}>
          {(
            [
              ["all", t("digest.filter.all")],
              ["need", t("digest.filter.need", { count: formatNumber(counts.need) })],
              [
                "stopped",
                t("digest.filter.stopped", {
                  count: data?.stopped_partial
                    ? `${formatNumber(counts.stopped)}+`
                    : formatNumber(counts.stopped),
                }),
              ],
              ["running", t("digest.filter.running", { count: formatNumber(counts.running) })],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              className="tb-dg-pill"
              aria-pressed={filter === id}
              onClick={() => setFilter(id)}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="tb-dg-head-actions">
          {filter === "running" && (
            <button type="button" className="tb-ov-link" onClick={() => onOpenSessions("move")}>
              {t("stopped.openSessions")}
            </button>
          )}
          <div className="tb-dg-pager" role="group" aria-label={t("pager.title")}>
            <button
              type="button"
              className="tb-dg-pager-btn"
              aria-label={t("pager.previous")}
              disabled={!hasPrev}
              onClick={() => setCursorStack((stack) => stack.slice(0, -1))}
            >
              {t("digest.pager.prev")}
            </button>
            <span className="tb-dg-pager-cur">
              {t("digest.pager.range", { page: formatNumber(pageNumber) })}
            </span>
            <button
              type="button"
              className="tb-dg-pager-btn"
              aria-label={t("pager.next")}
              disabled={!hasNext}
              onClick={() => {
                if (data?.next_cursor) setCursorStack((stack) => [...stack, data.next_cursor!]);
              }}
            >
              {t("digest.pager.next")}
            </button>
          </div>
        </div>
      </header>

      <div className="tb-dg-ov-pad">
        <div className="tb-dg-ov-viewport" data-testid="overview-progress-viewport">
          {digestAvailable && progressQuery.isError && !data ? (
            <div className="tb-dg-ov-empty" role="alert">
              <span>{t("digest.loadFailed")}</span>
              <Button
                size="sm"
                variant="ghost"
                type="button"
                onClick={() => void progressQuery.refetch()}
              >
                {t("board.retry")}
              </Button>
            </div>
          ) : rejectTarget ? (
            <div className="tb-dg-reject-form" role="region" aria-label={rejectTarget.title}>
              <div className="tb-dg-ov-row-title">
                <span className="tb-dg-trunc">{rejectTarget.title}</span>
              </div>
              <textarea
                rows={3}
                className="w-full rounded-md border border-border bg-background p-2 text-xs"
                aria-label={t("digest.actions.reject")}
                placeholder={t("digest.actions.rejectPlaceholder")}
                value={rejectText}
                onChange={(e) => {
                  setRejectText(e.target.value);
                  setRejectError(null);
                }}
              />
              {rejectError && (
                <p role="alert" className="text-xs text-destructive">
                  {rejectError}
                </p>
              )}
              <div className="tb-dg-actions-row">
                <Button
                  size="sm"
                  type="button"
                  disabled={Boolean(busyKey)}
                  onClick={() => void handleSubmitReject()}
                >
                  {t("digest.actions.rejectSubmit")}
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  type="button"
                  onClick={() => {
                    setRejectTarget(null);
                    setRejectText("");
                    setRejectError(null);
                  }}
                >
                  {t("digest.actions.rejectCancel")}
                </Button>
              </div>
            </div>
          ) : data?.view_kind === "action_rows" ? (
            data.rows.length === 0 ? (
              <p className="tb-dg-ov-empty">{t("digest.empty.need")}</p>
            ) : (
              <div className="tb-dg-ov-rows" role="list" aria-label={t("digest.filter.label")}>
                {(data.rows as OverviewActionRowDto[]).map((row) => {
                  const rowKey = row.ask_id ?? `${row.source}:${row.uid}`;
                  const offer = row.pending_offer;
                  const reasonLabel =
                    row.status === "not_moving"
                      ? formatReasonLabel(row.reason_code, row.blocker_title, row.reason_text)
                      : formatStatusLabel(row.status);
                  const subtitle = [
                    row.project_name,
                    reasonLabel,
                    row.waiting_note || (offer ? formatRemainingAcceptance(offer) : null),
                  ]
                    .filter(Boolean)
                    .join(" · ");
                  return (
                    <div key={rowKey} role="listitem" className="tb-dg-ov-row">
                      <div className="tb-dg-ov-row-main">
                        <div className="tb-dg-ov-row-title">
                          <button
                            type="button"
                            className="tb-stopped-target"
                            onClick={() => {
                              if (row.ask_id && onSelectAsk) onSelectAsk(row.ask_id);
                              else if (row.source && row.uid)
                                onSelectTask({ source: row.source, uid: row.uid });
                              else onSelectProject(row.project_key);
                            }}
                          >
                            {row.title}
                          </button>
                        </div>
                        <p className="tb-dg-ov-card-sub" title={subtitle}>
                          {subtitle}
                        </p>
                      </div>
                      <div className="tb-dg-ov-row-actions">
                        {row.actions.includes("accept") && offer && (
                          <button
                            type="button"
                            className="tb-ov-btn tb-stopped-primary"
                            disabled={Boolean(busyKey)}
                            onClick={() => void handleAccept(row)}
                          >
                            {t("digest.actions.accept")}
                          </button>
                        )}
                        {row.actions.includes("reject") && offer && (
                          <button
                            type="button"
                            className="tb-ov-btn"
                            disabled={Boolean(busyKey)}
                            onClick={() => {
                              setRejectTarget(row);
                              setRejectText("");
                              setRejectError(null);
                            }}
                          >
                            {t("digest.actions.reject")}
                          </button>
                        )}
                        {row.actions.includes("handle") && row.current_sessions[0] && (
                          <Link
                            {...boardExitProps()}
                            className="tb-ov-btn"
                            to={boardSessionLink(row.current_sessions[0])}
                          >
                            {t("digest.actions.handle")}
                          </Link>
                        )}
                        {row.actions.includes("view_failed_session") && row.current_sessions[0] && (
                          <button
                            type="button"
                            className="tb-ov-btn"
                            onClick={() => onSelectSession(row.current_sessions[0])}
                          >
                            {t("digest.actions.viewFailedSession")}
                          </button>
                        )}
                        {row.actions.includes("resume_new_session") && (
                          <Link
                            {...boardExitProps()}
                            className="tb-ov-btn"
                            to={`/?${new URLSearchParams({
                              prompt: row.title,
                              ...(row.project_key && row.project_name
                                ? { project: row.project_name }
                                : {}),
                            })}`}
                          >
                            {t("digest.actions.resume")}
                          </Link>
                        )}
                        {row.actions.includes("shelve") && (
                          <button
                            type="button"
                            className="tb-ov-btn"
                            disabled={Boolean(busyKey)}
                            onClick={() => void handleShelve(row)}
                          >
                            {t("digest.actions.shelve")}
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )
          ) : data?.view_kind === "recovery_rows" ? (
            data.rows.length === 0 ? (
              <p className="tb-dg-ov-empty">
                {t(data.has_more ? "stopped.moreRoots" : "digest.empty.stopped")}
              </p>
            ) : (
              <div className="tb-dg-ov-rows" role="list" aria-label={t("stopped.title")}>
                {(data.rows as OverviewRecoveryRowDto[]).map((row) => {
                  const session = recoverySession(row);
                  const pending =
                    stopped.actions.pending.has(row.session_id) ||
                    stopped.actions.archivePendingId === row.session_id;
                  const sub = [
                    row.category
                      ? recoveryReason(row)
                      : formatReasonLabel(row.reason_code, null, row.reason_text),
                    row.project_name,
                    row.affected_count > 1
                      ? t("digest.recovery.affectedCount", { count: row.affected_count })
                      : null,
                  ]
                    .filter(Boolean)
                    .join(" · ");
                  return (
                    <div key={row.session_id} role="listitem" className="tb-dg-ov-row">
                      <div className="tb-dg-ov-row-main">
                        <div className="tb-dg-ov-row-title">
                          <button
                            type="button"
                            className="tb-stopped-target"
                            onClick={() => onSelectSession(row.session_id)}
                          >
                            {row.session_title ?? row.title}
                          </button>
                          <RecoveryContext row={session} />
                        </div>
                        <p className="tb-dg-ov-card-sub" title={sub}>
                          {sub}
                        </p>
                      </div>
                      <div className="tb-dg-ov-row-actions">
                        {row.actions.includes("view_failed_session") && !row.category && (
                          <Link
                            {...boardExitProps()}
                            className="tb-ov-btn"
                            to={boardSessionLink(row.session_id)}
                          >
                            {t("digest.actions.viewFailedSession")}
                          </Link>
                        )}
                        {row.actions.includes("resume") && (
                          <button
                            type="button"
                            className="tb-ov-btn tb-stopped-primary"
                            disabled={pending}
                            onClick={() => stopped.actions.continueSession(row.session_id, session)}
                          >
                            {t("digest.actions.continue")}
                          </button>
                        )}
                        {row.actions.includes("handover") && (
                          <button
                            type="button"
                            className="tb-ov-btn"
                            disabled={pending}
                            onClick={() => void stopped.actions.handOver(session)}
                          >
                            {t("stopped.handover")}
                          </button>
                        )}
                        {row.actions.includes("shelve") &&
                          (row.ask_id || (row.source && row.uid)) && (
                            <button
                              type="button"
                              className="tb-ov-btn"
                              disabled={Boolean(busyKey)}
                              onClick={() => void handleShelve(row)}
                            >
                              {t("digest.actions.shelve")}
                            </button>
                          )}
                        {row.actions.includes("close_session") && (
                          <button
                            type="button"
                            className="tb-ov-btn"
                            disabled={pending}
                            onClick={() => void stopped.actions.setArchived(row.session_id, true)}
                          >
                            {t("digest.actions.closeSession")}
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )
          ) : (data?.projects.length ?? 0) === 0 ? (
            <p className="tb-dg-ov-empty">
              {t(filter === "running" ? "digest.empty.running" : "overview.projects.empty")}
            </p>
          ) : (
            <div className="tb-dg-ov-grid">
              {data!.projects.map((proj) => (
                <ProjectCard
                  key={proj.project_key || "__none"}
                  project={proj}
                  onSelectProject={onSelectProject}
                />
              ))}
            </div>
          )}
        </div>
      </div>

      {filter === "stopped" && !!data?.folded_count && (
        <button type="button" className="tb-ov-link" onClick={() => onOpenSessions("all")}>
          {t("stopped.folded", { count: data.folded_count })}
        </button>
      )}

      {merged.quietProjects.length > 0 && (
        <details
          className="tb-ov-fold"
          open={quietOpen}
          onToggle={(event) => setQuietOpen(event.currentTarget.open)}
        >
          <summary>
            <b>{t("overview.projects.quietFold", { count: merged.quietProjects.length })}</b>
            <span className="tb-ov-muted">{t("overview.projects.quietSub")}</span>
          </summary>
          <div className="tb-ov-proj-grid">
            {merged.quietProjects.map((project) => (
              <button
                key={project.key || "__none"}
                type="button"
                className="tb-ov-proj-row"
                onClick={() => onSelectProject(project.key)}
              >
                <div className="tb-ov-proj-main">
                  <div className="tb-ov-proj-top">
                    <FolderTreeIcon className="size-3.5 shrink-0" aria-hidden="true" />
                    <span className="tb-ov-proj-name">{project.name || t("tag.noProject")}</span>
                  </div>
                </div>
                <span className="tb-ov-proj-meta">{t("digest.card.openDigest")}</span>
              </button>
            ))}
          </div>
        </details>
      )}

      <div className="tb-ov-proj-legend" aria-label={t("digest.legend.label")}>
        <span>
          <i className="tb-ov-swatch tb-dg-seg-accept" aria-hidden="true" />
          <span>{t("digest.status.awaiting_acceptance")}</span>
        </span>
        <span>
          <i className="tb-ov-swatch tb-dg-seg-wait" aria-hidden="true" />
          <span>{t("digest.status.needs_you")}</span>
        </span>
        <span>
          <i className="tb-ov-swatch tb-dg-seg-run" aria-hidden="true" />
          <span>{t("digest.status.running")}</span>
        </span>
        <span>
          <i className="tb-ov-swatch tb-dg-seg-idle" aria-hidden="true" />
          <span>{t("digest.status.not_moving")}</span>
        </span>
        <span>
          <i className="tb-ov-swatch tb-dg-seg-done" aria-hidden="true" />
          <span>{t("digest.status.done")}</span>
        </span>
      </div>
    </section>
  );
}
