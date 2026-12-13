import {
  ClockIcon,
  ExternalLinkIcon,
  FolderTreeIcon,
  PauseCircleIcon,
  PlayIcon,
  SquareIcon,
} from "lucide-react";
import { showToast } from "@/components/ui/toast";
import type { SystemStatusHost } from "@/hooks/useSystemStatus";
import {
  closeNativeTask,
  patchAttentionItem,
  patchNativeTask,
  reopenNativeTask,
  taskRef,
} from "./taskAttentionApi";
import type { UsageAccountView } from "@/pages/usageBoard/usageBoardData";
import type { BoardPreferenceChange, BoardPreferences } from "./taskBoardPreferences";
import type {
  MergedOverview,
  OverviewProjectStats,
  OverviewTaskItem,
  OverviewWaitItem,
  WaitKindId,
} from "./taskBoardOverviewData";
import { TaskBoardHostRail } from "./TaskBoardHostRail";
import { TaskBoardTimeline, type TimelineTarget } from "./TaskBoardTimeline";
import { formatNumber, t } from "./taskBoardText";
import { useBoardTabState } from "./taskBoardTabState";
import { useRef, useState } from "react";
import { toast } from "sonner";
import { useQueryClient } from "@tanstack/react-query";
import { readBoardJson } from "./taskBoardRead";
import type { BoardTask } from "./taskBoardData";
import { TaskBoardStoppedList, type StoppedListProps } from "./TaskBoardStopped";
import { TaskBoardDocumentsToday } from "./TaskBoardDocumentsToday";
import type { DocJumpTarget } from "./taskBoardDocumentsData";

export function unattendedTaskRevision(task: { updated?: string | null; sequence?: number }) {
  return JSON.stringify([task.updated ? Date.parse(task.updated) : null, task.sequence ?? 0]);
}

export function TaskBoardUnattendedList({
  tasks,
  onSelectTask,
  renderActions,
}: {
  tasks: OverviewTaskItem[];
  onSelectTask: (target: TimelineTarget) => void;
  renderActions?: (task: OverviewTaskItem) => React.ReactNode;
}) {
  return (
    <section className="tb-ov-sect tb-stopped-list" aria-label={t("stopped.unattended")}>
      <header className="tb-ov-sect-head">
        <h2>{t("stopped.unattended")}</h2>
      </header>
      {tasks.length === 0 ? (
        <p className="tb-ov-sect-body tb-ov-empty">{t("stopped.noUnattended")}</p>
      ) : (
        <ul className="tb-unattended-rows">
          {tasks.map((task) => (
            <li className="tb-stopped-row" key={JSON.stringify([task.source, task.uid])}>
              <PauseCircleIcon className="tb-stopped-icon" size={14} aria-hidden />
              <strong className="tb-stopped-target" title={task.title}>
                {[task.key, task.title].filter(Boolean).join(" · ")}
              </strong>
              <div className="tb-stopped-actions">
                <button className="tb-ov-btn" type="button" onClick={() => onSelectTask(task)}>
                  {t("stopped.open")}
                </button>
                {task.source === "native" ? (
                  <NativeUnattendedActions uid={task.uid} />
                ) : (
                  renderActions?.(task)
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function NativeUnattendedActions({ uid }: { uid: string }) {
  const client = useQueryClient();
  const [busy, setBusy] = useState(false);
  const refresh = () => client.invalidateQueries({ queryKey: ["taskBoard"] });

  async function setShelved(value: boolean) {
    const params = new URLSearchParams({ source: "native", uid });
    const task = await readBoardJson<BoardTask & { sequence?: number }>(
      `/v1/me/tasks/item?${params}`,
    );
    const keywords = { ...task.keywords };
    if (value) keywords.shelved = true;
    else delete keywords.shelved;
    await patchNativeTask(uid, { keywords, expected_sequence: task.sequence });
  }

  async function apply(shelve: boolean) {
    setBusy(true);
    try {
      if (shelve) await setShelved(true);
      else await closeNativeTask(uid, "cancelled", t("stopped.unattended"));
      toast.success(t(shelve ? "stopped.taskShelved" : "stopped.taskClosed"), {
        action: {
          label: t("stopped.undo"),
          onClick: () => {
            void (shelve ? setShelved(false) : reopenNativeTask(uid)).then(refresh, () =>
              toast.error(t("stopped.taskActionFailed")),
            );
          },
        },
      });
      await refresh();
    } catch {
      toast.error(t("stopped.taskActionFailed"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <button className="tb-ov-btn" type="button" disabled={busy} onClick={() => void apply(true)}>
        {t("stopped.shelveTask")}
      </button>
      <button className="tb-ov-btn" type="button" disabled={busy} onClick={() => void apply(false)}>
        {t("stopped.closeTask")}
      </button>
    </>
  );
}
function ProjectRow({
  project,
  onSelectProject,
  activity,
}: {
  activity?: { stopped: number; moving: number };
  project: OverviewProjectStats;
  onSelectProject: (projectKey: string) => void;
}) {
  const total = Math.max(1, project.now + project.rest);
  const recentOnly = Math.max(0, project.now - project.wait - project.run);
  const pct = (value: number) => `${(100 * value) / total}%`;
  const label = project.name || t("tag.noProject");
  return (
    <button type="button" className="tb-ov-proj-row" onClick={() => onSelectProject(project.key)}>
      <div className="tb-ov-proj-main">
        <div className="tb-ov-proj-top">
          <FolderTreeIcon className="size-3.5 shrink-0" aria-hidden="true" />
          <span className="tb-ov-proj-name">{label}</span>
          {activity && activity.stopped > 0 && (
            <span className="tb-ov-pill tone-stop">
              {t("stopped.count", { count: activity.stopped })}
            </span>
          )}
          {activity && activity.moving > 0 && (
            <span className="tb-ov-pill tone-run">
              {t("stopped.movingCount", { count: activity.moving })}
            </span>
          )}
        </div>
        <div className="tb-ov-proj-bar" aria-hidden="true">
          {project.wait > 0 && (
            <i className="tb-ov-seg-wait" style={{ width: pct(project.wait) }} />
          )}
          {project.run > 0 && <i className="tb-ov-seg-run" style={{ width: pct(project.run) }} />}
          {recentOnly > 0 && <i className="tb-ov-seg-recent" style={{ width: pct(recentOnly) }} />}
          {project.rest > 0 && (
            <i className="tb-ov-seg-rest" style={{ width: pct(project.rest) }} />
          )}
        </div>
      </div>
      <span className="tb-ov-proj-meta">
        {t("overview.projects.summary", {
          now: formatNumber(project.now),
          rest: formatNumber(project.rest),
          done24: formatNumber(project.done24),
        })}
      </span>
    </button>
  );
}

export function TaskBoardOverview({
  merged,
  hosts,
  accounts,
  preferences,
  hostsLoading,
  hostsFailed,
  onRetryHosts,
  stopped,
  onOpenMoving,
  onOpenStalled,
  hiddenUnattended = 0,
  updatePreferences,
  saveFailed,
  onExpandTimeline,
  onSelectTask,
  onSelectProject,
  onOpenDocuments,
}: {
  merged: MergedOverview;
  hosts: SystemStatusHost[];
  accounts: UsageAccountView[];
  preferences: BoardPreferences;
  hostsLoading: boolean;
  hostsFailed: boolean;
  onRetryHosts: () => void;
  stopped: StoppedListProps;
  onOpenMoving: () => void;
  onOpenStalled: () => void;
  hiddenUnattended?: number;
  updatePreferences: (change: BoardPreferenceChange) => boolean | void;
  saveFailed?: boolean;
  onExpandTimeline: () => void;
  onSelectTask: (target: TimelineTarget) => void;
  onSelectProject: (projectKey: string) => void;
  onOpenDocuments?: (target?: DocJumpTarget) => void;
}) {
  const [quietOpen, setQuietOpen] = useBoardTabState("overview.quietOpen", false);
  const { overview, stalledCount, activeProjects, quietProjects } = merged;
  const stoppedSection = useRef<HTMLDivElement>(null);
  const counts = overview.sessions;
  const moving = counts?.moving ?? {
    running: merged.runningSessionCount,
    background: 0,
    timer: 0,
    stuck: 0,
  };
  const projects = new Map(
    counts?.by_project.map((item) => [item.project ?? "", { ...item, stopped: 0 }]),
  );
  for (const row of stopped.rows) {
    const project = projects.get(row.project_id ?? "");
    if (project) project.stopped++;
  }
  const kpis = [
    {
      id: "stopped",
      label: t("stopped.title"),
      value: stopped.count,
      sub: t("stopped.attention"),
      tone: "stop",
      Icon: SquareIcon,
      onClick: () => {
        stoppedSection.current?.focus({ preventScroll: true });
        stoppedSection.current?.scrollIntoView?.({ block: "start" });
      },
    },
    {
      id: "moving",
      label: t("stopped.moving"),
      value: moving.running + moving.background + moving.timer,
      sub: t("stopped.movingSub", moving),
      tone: "run",
      Icon: PlayIcon,
      onClick: onOpenMoving,
    },
    {
      id: "stalled",
      label: t("stopped.unattended"),
      value: Math.max(0, stalledCount - hiddenUnattended),
      sub: t("stopped.unattendedSub"),
      tone: "stall",
      Icon: PauseCircleIcon,
      onClick: onOpenStalled,
    },
  ];

  return (
    <section className="tb-ov-layout" aria-label={t("overview.region")}>
      <div className="tb-ov-main">
        <div className="tb-ov-kpis" role="group" aria-label={t("band.status")}>
          {kpis.map(({ id, label, value, sub, tone, Icon, onClick }) => (
            <button
              type="button"
              key={id}
              className={`tb-ov-kpi tone-${tone}`}
              aria-label={`${label} ${formatNumber(value)}. ${sub}`}
              onClick={onClick}
            >
              <span className="tb-ov-kpi-k">
                <Icon className="size-3.5 shrink-0" aria-hidden="true" />
                <span>{label}</span>
              </span>
              <strong className="tb-ov-kpi-v">{formatNumber(value)}</strong>
              <small className="tb-ov-kpi-s" title={sub}>
                {sub}
              </small>
            </button>
          ))}
        </div>

        <div ref={stoppedSection} tabIndex={-1} className="tb-stopped-anchor">
          <TaskBoardStoppedList {...stopped} />
        </div>

        <section className="tb-ov-sect" aria-label={t("overview.timeline.title")}>
          <header className="tb-ov-sect-head">
            <h2>
              <ClockIcon className="size-4 shrink-0" aria-hidden="true" />
              {t("overview.timeline.title")}
            </h2>
            <span className="tb-ov-muted tb-ov-hide-sm">{t("overview.timeline.narrowHint")}</span>
            <button type="button" className="tb-ov-btn tb-ov-head-end" onClick={onExpandTimeline}>
              <ExternalLinkIcon className="size-3.5 shrink-0" aria-hidden="true" />
              {t("overview.timeline.expand")}
            </button>
          </header>
          <div className="tb-ov-sect-body">
            <TaskBoardTimeline
              timeline={merged.timeline}
              mode="narrow"
              onSelectTask={onSelectTask}
            />
          </div>
        </section>

        <section className="tb-ov-sect" aria-label={t("overview.projects.title")}>
          <header className="tb-ov-sect-head">
            <h2>
              <FolderTreeIcon className="size-4 shrink-0" aria-hidden="true" />
              {t("overview.projects.title")}
            </h2>
            <span className="tb-ov-muted tb-ov-hide-sm">{t("overview.projects.subtitle")}</span>
          </header>
          {activeProjects.length > 0 ? (
            <div className="tb-ov-proj-grid">
              {activeProjects.map((project) => (
                <ProjectRow
                  key={project.key || "__none"}
                  project={project}
                  activity={projects.get(project.key)}
                  onSelectProject={onSelectProject}
                />
              ))}
            </div>
          ) : (
            <div className="tb-ov-sect-body">
              <p className="tb-ov-empty">{t("overview.projects.empty")}</p>
            </div>
          )}
          {quietProjects.length > 0 && (
            <details
              className="tb-ov-fold"
              open={quietOpen}
              onToggle={(event) => setQuietOpen(event.currentTarget.open)}
            >
              <summary>
                <b>{t("overview.projects.quietFold", { count: quietProjects.length })}</b>
                <span className="tb-ov-muted">{t("overview.projects.quietSub")}</span>
              </summary>
              <div className="tb-ov-proj-grid">
                {quietProjects.map((project) => (
                  <ProjectRow
                    key={project.key || "__none"}
                    project={project}
                    activity={projects.get(project.key)}
                    onSelectProject={onSelectProject}
                  />
                ))}
              </div>
            </details>
          )}
          <div className="tb-ov-proj-legend">
            <span>
              <i className="tb-ov-swatch tb-ov-seg-wait" aria-hidden="true" />
              {t("overview.projects.legendWait")}
            </span>
            <span>
              <i className="tb-ov-swatch tb-ov-seg-run" aria-hidden="true" />
              {t("overview.projects.legendRun")}
            </span>
            <span>
              <i className="tb-ov-swatch tb-ov-seg-recent" aria-hidden="true" />
              {t("overview.projects.legendRecent")}
            </span>
            <span>
              <i className="tb-ov-swatch tb-ov-seg-rest" aria-hidden="true" />
              {t("overview.projects.legendRest")}
            </span>
          </div>
        </section>

        <TaskBoardDocumentsToday
          docsToday={overview.docs_today}
          preferences={preferences}
          onOpenDocuments={onOpenDocuments}
        />
      </div>

      <TaskBoardHostRail
        hosts={hosts}
        accounts={accounts}
        preferences={preferences}
        hostsLoading={hostsLoading}
        hostsFailed={hostsFailed}
        onRetryHosts={onRetryHosts}
        updatePreferences={updatePreferences}
        saveFailed={saveFailed}
      />
    </section>
  );
}

export function TaskBoardOverviewWaitDrawer({
  merged,
  filterKind,
  nativeAttentionOn = true,
  onClose,
  onSelectTask,
  onSelectSession,
}: {
  merged: MergedOverview;
  filterKind: WaitKindId | "all";
  nativeAttentionOn?: boolean;
  onClose: () => void;
  onSelectTask: (target: TimelineTarget) => void;
  onSelectSession: (sessionId: string) => void;
}) {
  const client = useQueryClient();
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const groups =
    filterKind === "all"
      ? merged.waitKinds.filter((g) => !g.soft)
      : merged.waitKinds.filter((g) => g.id === filterKind);
  const title =
    filterKind === "stall"
      ? t("overview.waiting.drawerStalledTitle")
      : t("overview.waiting.drawerTitle");

  const invalidateBoard = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["taskBoard", "overview"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "tasks"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "tree"] }),
      client.invalidateQueries({ queryKey: ["taskBoard", "attention"] }),
    ]);
  };

  const handleStalledAction = async (
    task: NonNullable<OverviewWaitItem["task"]>,
    action: "shelve" | "close",
  ) => {
    const key = `${task.source}:${task.uid}`;
    if (busyKey === key) return;
    setBusyKey(key);
    const ref = taskRef({ "omnigent.ai:source": task.source, uid: task.uid });
    try {
      if (task.source === "native") {
        if (action === "shelve") {
          await patchNativeTask(task.uid, { shelved: true });
        } else {
          await closeNativeTask(task.uid, "cancelled");
        }
      } else {
        await patchAttentionItem(ref, {
          board_mark: action === "shelve" ? "shelved" : "closed",
        });
      }
      await invalidateBoard();
      showToast(
        <span className="flex items-center gap-2">
          <span>
            {t(
              action === "shelve"
                ? "overview.waiting.stalledActions.shelvedToast"
                : "overview.waiting.stalledActions.closedToast",
            )}
          </span>
          <button
            type="button"
            className="underline"
            onClick={() => {
              void (async () => {
                if (task.source === "native") {
                  if (action === "shelve") {
                    await patchNativeTask(task.uid, { shelved: false });
                  } else {
                    await reopenNativeTask(task.uid);
                  }
                } else {
                  await patchAttentionItem(ref, { board_mark: null });
                }
                await invalidateBoard();
              })();
            }}
          >
            {t("overview.waiting.stalledActions.undo")}
          </button>
        </span>,
      );
    } catch {
      showToast(t("overview.waiting.stalledActions.actionFailed"));
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <section className="tb-attention tb-ov-wait-panel" aria-label={title}>
      <header>
        <h2>{title}</h2>
        <button type="button" className="tb-ov-btn" onClick={onClose}>
          {t("detail.close")}
        </button>
      </header>
      <div className="tb-ov-wait-groups">
        {groups.map((group) => {
          const visibleItems = group.items;
          return (
            <div key={group.id} className="tb-ov-wait-group">
              <h3>
                <span>{t(`overview.waiting.${group.id}.title`)}</span>
                <span className="tb-ov-muted">{formatNumber(visibleItems.length)}</span>
              </h3>
              {visibleItems.length > 0 ? (
                <ul>
                  {visibleItems.map((item) => {
                    const taskKey = item.task ? `${item.task.source}:${item.task.uid}` : "";
                    const busy = Boolean(taskKey && busyKey === taskKey);
                    return (
                      <li key={item.id}>
                        <button
                          type="button"
                          onClick={() => {
                            if (item.task)
                              onSelectTask({ source: item.task.source, uid: item.task.uid });
                            else if (item.session) onSelectSession(item.session.id);
                          }}
                        >
                          {item.task?.key && <span className="tb-ov-key">{item.task.key}</span>}
                          <span className="tb-ov-wait-text">{item.text}</span>
                          {item.stale && (
                            <span className="tb-ov-pill tone-idle">
                              {t("overview.waiting.staleBadge")}
                            </span>
                          )}
                        </button>
                        {group.id === "stall" && item.task && (
                          <div className="mt-1 flex flex-wrap gap-1.5 pl-1 text-xs">
                            <button
                              type="button"
                              className="tb-ov-btn"
                              disabled={busy}
                              onClick={() =>
                                onSelectTask({ source: item.task!.source, uid: item.task!.uid })
                              }
                            >
                              {t("overview.waiting.stalledActions.resume")}
                            </button>
                            {nativeAttentionOn && (
                              <>
                                <button
                                  type="button"
                                  className="tb-ov-btn"
                                  disabled={busy}
                                  onClick={() => void handleStalledAction(item.task!, "shelve")}
                                >
                                  {t("overview.waiting.stalledActions.shelve")}
                                </button>
                                <button
                                  type="button"
                                  className="tb-ov-btn"
                                  disabled={busy}
                                  onClick={() => void handleStalledAction(item.task!, "close")}
                                >
                                  {t("overview.waiting.stalledActions.close")}
                                </button>
                              </>
                            )}
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ul>
              ) : (
                <p className="tb-ov-empty">{t("overview.waiting.empty")}</p>
              )}
            </div>
          );
        })}
        {filterKind === "all" && (
          <p className="tb-ov-muted tb-ov-wait-note">{t("overview.waiting.drawerStallNote")}</p>
        )}
      </div>
    </section>
  );
}
