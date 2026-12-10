import {
  ActivityIcon,
  CheckIcon,
  ClockIcon,
  ExternalLinkIcon,
  FolderTreeIcon,
  HandIcon,
  HourglassIcon,
  MessageSquareIcon,
  PauseCircleIcon,
  PlayIcon,
  ReplyIcon,
} from "lucide-react";
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { showToast } from "@/components/ui/toast";
import type { SystemStatusHost } from "@/hooks/useSystemStatus";
import type { BoardTask } from "./taskBoardData";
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
  OverviewWaitItem,
  WaitKindId,
} from "./taskBoardOverviewData";
import { TaskBoardHostRail } from "./TaskBoardHostRail";
import { TaskBoardTimeline, type TimelineTarget } from "./TaskBoardTimeline";
import { formatNumber, t } from "./taskBoardText";
import { useBoardTabState } from "./taskBoardTabState";

const WAIT_KIND_ICONS = {
  card: MessageSquareIcon,
  reply: ReplyIcon,
  decide: HandIcon,
  stall: PauseCircleIcon,
} as const;

function ProjectRow({
  project,
  onSelectProject,
}: {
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
          {project.wait > 0 && (
            <span className="tb-ov-pill tone-wait">{formatNumber(project.wait)}</span>
          )}
          {project.run > 0 && (
            <span className="tb-ov-pill tone-run">{formatNumber(project.run)}</span>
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
  onNavigateView,
  onOpenWaitingPanel,
  updatePreferences,
  saveFailed,
  onExpandTimeline,
  onSelectTask,
  onSelectSession,
  onSelectProject,
}: {
  merged: MergedOverview;
  hosts: SystemStatusHost[];
  accounts: UsageAccountView[];
  preferences: BoardPreferences;
  hostsLoading: boolean;
  hostsFailed: boolean;
  onRetryHosts: () => void;
  onNavigateView: (view: "sessions" | "routes" | "history") => void;
  onOpenWaitingPanel: (kind: WaitKindId | "all") => void;
  updatePreferences: (change: BoardPreferenceChange) => boolean | void;
  saveFailed?: boolean;
  onExpandTimeline: () => void;
  onSelectTask: (target: TimelineTarget) => void;
  onSelectSession: (sessionId: string) => void;
  onSelectProject: (projectKey: string) => void;
}) {
  const [quietOpen, setQuietOpen] = useBoardTabState("overview.quietOpen", false);
  const { overview, waitKinds, waitCount, stalledCount, activeProjects, quietProjects } = merged;
  const tiles = overview.tiles;
  const cardCount = waitKinds.find((k) => k.id === "card")?.items.length ?? 0;
  const replyCount = waitKinds.find((k) => k.id === "reply")?.items.length ?? 0;
  const decideCount = waitKinds.find((k) => k.id === "decide")?.items.length ?? 0;

  const openWaitItem = (item: OverviewWaitItem) => {
    if (item.task) onSelectTask({ source: item.task.source, uid: item.task.uid });
    else if (item.session) onSelectSession(item.session.id);
  };

  const kpis = [
    {
      id: "active",
      label: t("overview.kpi.active"),
      value: formatNumber(merged.liveSessionCount),
      sub: t("overview.kpi.activeSub", { running: formatNumber(merged.runningSessionCount) }),
      tone: "run",
      Icon: PlayIcon,
      onClick: () => onNavigateView("sessions"),
    },
    {
      id: "waiting",
      label: t("overview.kpi.waiting"),
      value: formatNumber(waitCount),
      sub: t("overview.kpi.waitingSub", {
        cards: formatNumber(cardCount),
        replies: formatNumber(replyCount),
        decisions: formatNumber(decideCount),
      }),
      tone: "wait",
      Icon: HandIcon,
      onClick: () => onOpenWaitingPanel("all"),
    },
    {
      id: "done24",
      label: t("overview.kpi.done24"),
      value: formatNumber(tiles.done24),
      sub: t("overview.kpi.done24Sub", { count: tiles.done24Projects }),
      tone: "done",
      Icon: CheckIcon,
      onClick: () => onNavigateView("history"),
    },
    {
      id: "now",
      label: t("overview.kpi.now"),
      value: formatNumber(tiles.now),
      sub: t("overview.kpi.nowSub"),
      tone: "run",
      Icon: ActivityIcon,
      onClick: () => onNavigateView("routes"),
    },
    {
      id: "other",
      label: t("overview.kpi.otherOpen"),
      value: formatNumber(tiles.otherOpen),
      sub: t("overview.kpi.otherOpenSub", { shelved: formatNumber(tiles.shelved) }),
      tone: "todo",
      Icon: HourglassIcon,
      onClick: () => onNavigateView("routes"),
    },
    {
      id: "stalled",
      label: t("overview.kpi.stalled"),
      value: formatNumber(stalledCount),
      sub: t("overview.kpi.stalledSub"),
      tone: "stall",
      Icon: PauseCircleIcon,
      onClick: () => onOpenWaitingPanel("stall"),
    },
  ];

  return (
    <section className="tb-ov-layout" aria-label={t("overview.region")}>
      <div className="tb-ov-main">
        <div className="tb-ov-kpis" role="group" aria-label={t("band.status")}>
          {kpis.map(({ id, label, value, sub, tone, Icon, onClick }) => (
            <button type="button" key={id} className={`tb-ov-kpi tone-${tone}`} onClick={onClick}>
              <span className="tb-ov-kpi-k">
                <Icon className="size-3.5 shrink-0" aria-hidden="true" />
                {label}
              </span>
              <strong className="tb-ov-kpi-v">{value}</strong>
              <small className="tb-ov-kpi-s" title={sub}>
                {sub}
              </small>
            </button>
          ))}
        </div>

        <section className="tb-ov-sect" aria-label={t("overview.waiting.title")}>
          <header className="tb-ov-sect-head">
            <h2>
              <HandIcon className="size-4 shrink-0" aria-hidden="true" />
              {t("overview.waiting.title")}
            </h2>
            <span className="tb-ov-muted tb-ov-hide-sm">{t("overview.waiting.subtitle")}</span>
            <button
              type="button"
              className="tb-ov-link tb-ov-head-end"
              onClick={() => onOpenWaitingPanel("all")}
            >
              {t("overview.waiting.openAll", { count: waitCount })}
            </button>
          </header>
          <div className="tb-ov-sect-body">
            <div className="tb-ov-kinds">
              {waitKinds.map((group) => {
                const Icon = WAIT_KIND_ICONS[group.id];
                const staleCount =
                  group.id === "decide" ? group.items.filter((i) => i.stale).length : 0;
                const overflow = Math.max(0, group.items.length - 3);
                return (
                  <div
                    key={group.id}
                    className={`tb-ov-kind ${group.soft ? "tone-stall" : "tone-wait"}`}
                  >
                    <header>
                      <Icon className="size-3.5 shrink-0" aria-hidden="true" />
                      <b>{t(`overview.waiting.${group.id}.title`)}</b>
                      <span className="tb-ov-kind-cnt">{formatNumber(group.items.length)}</span>
                    </header>
                    {group.items.length > 0 ? (
                      <ul>
                        {group.items.slice(0, 3).map((item) => (
                          <li key={item.id}>
                            <button type="button" onClick={() => openWaitItem(item)}>
                              {item.task?.key && <span className="tb-ov-key">{item.task.key}</span>}
                              <span className="tb-ov-kind-text">{item.text}</span>
                            </button>
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <p className="tb-ov-empty">{t("overview.waiting.empty")}</p>
                    )}
                    <div className="tb-ov-kind-foot">
                      <span className="tb-ov-muted">{t(`overview.waiting.${group.id}.sub`)}</span>
                      {staleCount > 0 && (
                        <span className="tb-ov-muted">
                          {t("overview.waiting.staleHint", { count: staleCount })}
                        </span>
                      )}
                      {overflow > 0 && (
                        <button
                          type="button"
                          className="tb-ov-link"
                          onClick={() => onOpenWaitingPanel(group.id)}
                        >
                          {t("overview.waiting.more", { count: overflow })}
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        </section>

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

const EMPTY_TASKS: BoardTask[] = [];

export function TaskBoardOverviewWaitDrawer({
  merged,
  filterKind,
  tasks = EMPTY_TASKS,
  onClose,
  onSelectTask,
  onSelectSession,
}: {
  merged: MergedOverview;
  filterKind: WaitKindId | "all";
  tasks?: BoardTask[];
  onClose: () => void;
  onSelectTask: (target: TimelineTarget) => void;
  onSelectSession: (sessionId: string) => void;
}) {
  const client = useQueryClient();
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [hiddenStalledKeys, setHiddenStalledKeys] = useState<Set<string>>(() => new Set());
  const groups =
    filterKind === "all"
      ? merged.waitKinds.filter((g) => !g.soft)
      : merged.waitKinds.filter((g) => g.id === filterKind);
  const title =
    filterKind === "stall"
      ? t("overview.waiting.drawerStalledTitle")
      : t("overview.waiting.drawerTitle");
  const tasksByKey = new Map(
    tasks.map((task) => [`${task["omnigent.ai:source"]}:${task.uid}`, task]),
  );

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
    const fullTask = tasksByKey.get(key);
    const ref = taskRef({ "omnigent.ai:source": task.source, uid: task.uid });
    const prevKeywords = { ...(fullTask?.keywords ?? {}) };
    try {
      if (task.source === "native") {
        if (action === "shelve") {
          await patchNativeTask(task.uid, { keywords: { ...prevKeywords, shelved: true } });
        } else {
          await closeNativeTask(task.uid, "cancelled");
        }
      } else {
        await patchAttentionItem(ref, {
          board_mark: action === "shelve" ? "shelved" : "closed",
        });
      }
      setHiddenStalledKeys((prev) => new Set(prev).add(key));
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
                    await patchNativeTask(task.uid, {
                      keywords: { ...prevKeywords, shelved: false },
                    });
                  } else {
                    await reopenNativeTask(task.uid);
                  }
                } else {
                  await patchAttentionItem(ref, { board_mark: null });
                }
                setHiddenStalledKeys((prev) => {
                  const next = new Set(prev);
                  next.delete(key);
                  return next;
                });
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
          const visibleItems =
            group.id === "stall"
              ? group.items.filter(
                  (item) =>
                    !item.task || !hiddenStalledKeys.has(`${item.task.source}:${item.task.uid}`),
                )
              : group.items;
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
