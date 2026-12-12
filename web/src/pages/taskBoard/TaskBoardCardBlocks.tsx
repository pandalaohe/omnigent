import { useMemo, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  ActivityIcon,
  ArchiveIcon,
  BanIcon,
  CalendarClockIcon,
  CircleCheckIcon,
  CircleDashedIcon,
  CircleDotIcon,
  CircleXIcon,
  ClockIcon,
  HandIcon,
  PackageCheckIcon,
  PauseCircleIcon,
} from "lucide-react";
import { authenticatedFetch } from "@/lib/identity";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { useBoardModal } from "./taskBoardLayers";
import { Link } from "@/lib/routing";
import { boardExitProps } from "@/lib/boardFrame";
import { isOpenTask, taskIdentity, type BoardTask } from "./taskBoardData";
import type { BoardSession } from "./taskBoardNative";
import {
  boardRouteState,
  routeActivityMoment,
  routeState,
  type RouteState,
} from "./taskBoardRouteModel";
import { boardSessionLink } from "./TaskBoardActions";
import { TaskBoardFold } from "./TaskBoardFold";
import { TaskBoardFoldText } from "./TaskBoardFoldText";
import { activityTaskName } from "./taskBoardPresentation";
import { clipDisplayWidth } from "./taskBoardWidth";
import {
  RELATION_PAGE,
  cardBadge,
  cardChecklist,
  cardRelations,
  cardSessionGroups,
  cardSteps,
  hasCloseChecklistSnapshot,
  markLookupSummary,
  overlayGroups,
  relationLookupRefs,
  type CardRelation,
  type RelationSideView,
  type TaskRef,
} from "./taskBoardCardData";
import { formatDate, formatNumber, t } from "./taskBoardText";
import "./taskBoardCard.css";

const stateIcons: Record<RouteState, typeof ActivityIcon> = {
  done: CircleCheckIcon,
  ready: PackageCheckIcon,
  running: ActivityIcon,
  user: HandIcon,
  stopped: PauseCircleIcon,
  scheduled: CalendarClockIcon,
  failed: CircleXIcon,
  blocked: BanIcon,
  queued: ClockIcon,
  held: CircleDotIcon,
  shelved: ArchiveIcon,
};
const shortDate = (moment: number) =>
  formatDate(moment, {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });

/** One titled block of the card. */
export function TaskCardBlock({
  title,
  aside,
  children,
  className = "",
}: {
  title: string;
  aside?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={`tb-card-block ${className}`.trim()} aria-label={title}>
      <h5>
        <span>{title}</span>
        {aside !== undefined && <small>{aside}</small>}
      </h5>
      {children}
    </section>
  );
}

/** Summaries of tasks the board has not loaded, read by primary key. */
export function useTaskLookup(refs: TaskRef[], enabled = true) {
  const ids = refs.map((ref) => JSON.stringify([ref.source, ref.uid])).sort();
  return useQuery({
    queryKey: ["taskBoard", "lookup", ids],
    queryFn: async () => {
      const response = await authenticatedFetch("/v1/me/tasks/lookup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refs }),
      });
      if (!response.ok) throw new Error(`Task lookup failed (${response.status})`);
      const { entries } = (await response.json()) as { entries: BoardTask[] };
      entries.forEach(markLookupSummary);
      return entries;
    },
    enabled: enabled && refs.length > 0,
    staleTime: 60_000,
    // Keep the marked objects themselves: a shared copy would lose the lookup mark.
    structuralSharing: false,
    retry: false,
  });
}

/** Next step as an intro and numbered items when the text lists several. */
export function TaskNextSteps({ text }: { text: string }) {
  const { intro, items } = cardSteps(text);
  if (items.length < 2) return <TaskBoardFoldText key={text} value={text} />;
  return (
    <>
      {intro && <span className="tb-card-steps-intro">{intro}</span>}
      <ol className="tb-card-steps">
        {items.map((item) => (
          <li key={item}>{item}</li>
        ))}
      </ol>
    </>
  );
}

/** Why the card shows its state: lifecycle, activity over every linked session, the rule used. */
export function TaskStateBlock({
  task,
  live,
  now,
  sessionsById,
  boardMark,
}: {
  task: BoardTask;
  live: number;
  now: number;
  sessionsById?: ReadonlyMap<string, BoardSession>;
  boardMark?: "shelved" | "closed" | null;
}) {
  const state = routeState(task, sessionsById, now, boardMark);
  const boardState = boardRouteState(task, now, sessionsById, boardMark);
  const lifecycle =
    !isOpenTask(task) || boardMark === "closed"
      ? "done"
      : task.keywords?.shelved || boardMark === "shelved"
        ? "shelved"
        : "open";
  const spans = task["omnigent.ai:workedBy"]?.length ?? 0;
  const last = routeActivityMoment(task);
  const Icon = stateIcons[state];
  return (
    <TaskCardBlock title={t("card.stateTitle")} className="tb-card-state">
      <dl>
        <dt>{t("card.lifecycle")}</dt>
        <dd>
          {t(`card.lifecycle.${lifecycle}`)} <small>{t("card.lifecycleRule")}</small>
        </dd>
        <dt>{t("card.activity")}</dt>
        <dd>
          {live > 0
            ? t("card.activityLive", { count: live })
            : last !== undefined
              ? t("card.activityLast", {
                  time: shortDate(Math.min(last, now)),
                  count: spans,
                })
              : t("card.activityNone")}
        </dd>
        <dt>{t("card.shownAs")}</dt>
        <dd>
          <span className={`tb-card-state-pill state-${state}`}>
            <Icon size={12} />
            {t(`detail.state.${state}`)}
          </span>{" "}
          <small>{t(`card.rule.${boardState}`)}</small>
        </dd>
      </dl>
    </TaskCardBlock>
  );
}

export interface CardSession {
  id: string;
  title: string;
  live: boolean;
  stopped?: boolean;
  archived?: boolean;
  waitingTag?: string;
  from?: string;
  to?: string;
  agent?: string;
  host?: string;
  /** Translated session state. */
  status: string;
  link: boolean;
  /** Session cost the source reports, in dollars. */
  cost?: number;
  alsoWorked: BoardTask[];
}

function SessionLine({
  session,
  onSelect,
  onOpenSession,
}: {
  session: CardSession;
  onSelect: (task: BoardTask) => void;
  onOpenSession?: (sessionId: string) => void;
}) {
  return (
    <li className={session.live ? "live" : ""}>
      <span className="tb-card-session-title">
        {session.link ? (
          onOpenSession && !session.archived ? (
            <button type="button" onClick={() => onOpenSession(session.id)}>
              {session.title}
            </button>
          ) : (
            <Link {...boardExitProps()} to={boardSessionLink(session.id)}>
              {session.title}
            </Link>
          )
        ) : (
          session.title
        )}
        {session.waitingTag && (
          <span className="tb-tag" data-kind="kind" title={session.waitingTag}>
            {t("card.stoppedWaitingTag")}
          </span>
        )}
        {session.archived && session.link && (
          <Link
            {...boardExitProps()}
            to={boardSessionLink(session.id)}
            className="ml-2 text-xs underline"
          >
            {t("card.viewTranscript")}
          </Link>
        )}
      </span>
      <small>
        {[
          session.status,
          session.agent,
          session.host,
          session.from &&
            (session.to
              ? `${shortDate(Date.parse(session.from))} – ${shortDate(Date.parse(session.to))}`
              : t("card.sessionSince", { time: shortDate(Date.parse(session.from)) })),
        ]
          .filter(Boolean)
          .join(" · ")}
        {session.cost != null && (
          <>
            {" · "}
            <span className="tb-card-cost">
              {"$"}
              {formatNumber(session.cost, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
            </span>
          </>
        )}
      </small>
      {session.alsoWorked.length > 0 && (
        <span className="tb-card-also">
          {t("card.alsoWorked")}{" "}
          {session.alsoWorked.slice(0, 3).map((task) => (
            <button key={taskIdentity(task)} type="button" onClick={() => onSelect(task)}>
              {cardBadge(task) ?? activityTaskName(task)}
            </button>
          ))}
        </span>
      )}
    </li>
  );
}

/** Every session linked to the task: all current ones, the five latest past ones, the rest folded. */
export function TaskSessionsBlock({
  taskId,
  sessions,
  onSelect,
  onOpenSession,
}: {
  taskId: string;
  sessions: CardSession[];
  onSelect: (task: BoardTask) => void;
  onOpenSession?: (sessionId: string) => void;
}) {
  const groups = cardSessionGroups(sessions);
  return (
    <TaskCardBlock
      title={t("card.sessionsTitle")}
      aside={t("card.sessionCount", { count: sessions.length })}
      className="tb-card-sessions"
    >
      {!sessions.length ? (
        <p className="tb-card-muted">{t("card.noSessions")}</p>
      ) : (
        <>
          <h6>
            {t("card.currentSessions", { count: groups.current.length })}
            {!groups.current.length && <small> {t("card.noLiveSession")}</small>}
          </h6>
          {groups.current.length > 0 && (
            <ul>
              {groups.current.map((session) => (
                <SessionLine
                  key={session.id}
                  session={session}
                  onSelect={onSelect}
                  onOpenSession={onOpenSession}
                />
              ))}
            </ul>
          )}
          {groups.past.length > 0 && (
            <>
              <h6>
                {t("card.pastSessions", { count: groups.past.length + groups.earlier.length })}
              </h6>
              <ul>
                {groups.past.map((session) => (
                  <SessionLine
                    key={session.id}
                    session={session}
                    onSelect={onSelect}
                    onOpenSession={onOpenSession}
                  />
                ))}
              </ul>
            </>
          )}
          {groups.earlier.length > 0 && (
            <TaskBoardFold
              id={`sessions:${taskId}`}
              summary={t("card.earlierSessions", { count: groups.earlier.length })}
            >
              <ul>
                {groups.earlier.map((session) => (
                  <SessionLine
                    key={session.id}
                    session={session}
                    onSelect={onSelect}
                    onOpenSession={onOpenSession}
                  />
                ))}
              </ul>
            </TaskBoardFold>
          )}
        </>
      )}
    </TaskCardBlock>
  );
}

function RelationLine({
  entry,
  onSelect,
}: {
  entry: CardRelation;
  onSelect: (task: BoardTask) => void;
}) {
  const task = entry.task;
  const state = task ? routeState(task) : undefined;
  const Icon = entry.group === "gone" ? CircleDashedIcon : state ? stateIcons[state] : ClockIcon;
  const badge = task ? cardBadge(task) : undefined;
  const title =
    entry.group === "gone"
      ? t("card.relationGone", { key: entry.key })
      : task
        ? activityTaskName(task)
        : entry.key;
  const status =
    entry.group === "gone"
      ? "—"
      : entry.group === "closed"
        ? entry.closed !== undefined
          ? shortDate(entry.closed)
          : t("detail.state.done")
        : state
          ? t(`detail.state.${state}`)
          : "";
  const body = (
    <>
      <Icon size={13} className={`tb-card-rel-icon group-${entry.group} state-${state ?? ""}`} />
      {badge && <b title={badge}>{clipDisplayWidth(badge)}</b>}
      <span title={title}>{title}</span>
      <small>{status}</small>
    </>
  );
  return task ? (
    <button
      type="button"
      className="tb-card-rel"
      aria-label={badge ? `${badge} ${title}` : title}
      onClick={() => onSelect(task)}
    >
      {body}
    </button>
  ) : (
    <div className="tb-card-rel">{body}</div>
  );
}

function RelationSide({
  name,
  side,
  onSelect,
  onMore,
}: {
  name: string;
  side: RelationSideView;
  onSelect: (task: BoardTask) => void;
  onMore: () => void;
}) {
  return (
    <div className="tb-card-rel-side">
      <h6>{t("card.sideCount", { side: name, count: side.total })}</h6>
      {!side.total && <p className="tb-card-muted">{t("card.none")}</p>}
      {side.kinds.map((kind) => (
        <div key={kind.kind}>
          <div className="tb-card-rel-kind">
            <span>{t(`card.kind.${kind.kind}`)}</span> {kind.total}
            {kind.total > 1 && (
              <small>
                {" "}
                {t("card.kindCounts", { open: kind.open, closed: kind.closed })}
                {kind.gone > 0 && ` · ${t("card.kindGone", { count: kind.gone })}`}
              </small>
            )}
          </div>
          {side.shown
            .filter((entry) => entry.kind === kind.kind)
            .map((entry) => (
              <RelationLine key={`${entry.kind}:${entry.key}`} entry={entry} onSelect={onSelect} />
            ))}
        </div>
      ))}
      {side.more > 0 && (
        <button type="button" className="tb-card-more" onClick={onMore}>
          {t("card.more", { count: side.more })}
        </button>
      )}
    </div>
  );
}

function OverlayPage({
  entries,
  board,
  onSelect,
}: {
  entries: CardRelation[];
  board: BoardTask[];
  onSelect: (task: BoardTask) => void;
}) {
  const [page, setPage] = useState(0);
  const pages = Math.ceil(entries.length / RELATION_PAGE);
  const shown = entries.slice(page * RELATION_PAGE, (page + 1) * RELATION_PAGE);
  const lookup = useTaskLookup(relationLookupRefs(shown));
  const known = new Map(
    [...board, ...(lookup.data ?? [])].map((task) => [taskIdentity(task), task]),
  );
  return (
    <>
      <div className="tb-card-rel-list">
        {shown.map((entry) => (
          <RelationLine
            key={`${entry.kind}:${entry.key}`}
            entry={
              entry.task || !entry.ref
                ? entry
                : { ...entry, task: known.get(JSON.stringify([entry.ref.source, entry.ref.uid])) }
            }
            onSelect={onSelect}
          />
        ))}
      </div>
      {pages > 1 && (
        <div className="tb-card-pages">
          <button type="button" disabled={page === 0} onClick={() => setPage(page - 1)}>
            {t("pager.previous")}
          </button>
          <span>
            {page + 1}
            {"/"}
            {pages}
          </span>
          <button type="button" disabled={page + 1 >= pages} onClick={() => setPage(page + 1)}>
            {t("pager.next")}
          </button>
        </div>
      )}
    </>
  );
}

/** Up to ten relations per side; the overlay lists all of one side, paged by 50. */
export function TaskRelationsBlock({
  task,
  board,
  base,
  ready,
  sessionsById,
  onSelect,
}: {
  task: BoardTask;
  board: BoardTask[];
  /** cardRelations(task, board), computed once by the card. */
  base: ReturnType<typeof cardRelations>;
  /** The item read has settled, so the shown relations will not change under the lookup. */
  ready: boolean;
  sessionsById?: ReadonlyMap<string, BoardSession>;
  onSelect: (task: BoardTask) => void;
}) {
  const [overlay, setOverlay] = useState<"up" | "down" | null>(null);
  const modal = useBoardModal();
  const show = (side: "up" | "down") => {
    setOverlay(side);
    modal.open();
  };
  const refs = relationLookupRefs([...base.up.shown, ...base.down.shown]);
  const lookup = useTaskLookup(refs, ready);
  const sides = useMemo(
    () => (lookup.data?.length ? cardRelations(task, board, lookup.data, sessionsById) : base),
    [base, board, lookup.data, sessionsById, task],
  );
  const id = taskIdentity(task);
  const select = (target: BoardTask) => {
    setOverlay(null);
    onSelect(target);
  };
  return (
    <TaskCardBlock title={t("card.relationsTitle")} className="tb-card-relations">
      {!sides.up.total && !sides.down.total ? (
        <p className="tb-card-muted">{t("card.noRelations")}</p>
      ) : (
        <div className="tb-card-rel-sides">
          <RelationSide
            name={t("card.upstream")}
            side={sides.up}
            onSelect={onSelect}
            onMore={() => show("up")}
          />
          <RelationSide
            name={t("card.downstream")}
            side={sides.down}
            onSelect={onSelect}
            onMore={() => show("down")}
          />
        </div>
      )}
      <Dialog
        open={overlay !== null && modal.visible}
        onOpenChange={(open) => {
          if (!open) {
            setOverlay(null);
            modal.close();
          }
        }}
      >
        <DialogContent
          className="tb-card-overlay max-h-[85dvh] overflow-y-auto sm:max-w-2xl"
          aria-describedby={undefined}
        >
          <DialogHeader>
            <DialogTitle>
              {overlay &&
                t("card.overlayTitle", {
                  side: t(overlay === "up" ? "card.upstream" : "card.downstream"),
                  title: cardBadge(task) ?? activityTaskName(task),
                  count: sides[overlay].total,
                })}
            </DialogTitle>
          </DialogHeader>
          {overlay &&
            overlayGroups(sides[overlay].all).map((group) => (
              <TaskBoardFold
                key={`${group.kind}:${group.group}`}
                id={`relations:${id}:${overlay}:${group.kind}:${group.group}`}
                defaultOpen={group.group === "open"}
                lazy
                summary={`${t(`card.kind.${group.kind}`)} · ${t(`card.group.${group.group}`)} ${group.entries.length}`}
              >
                <OverlayPage entries={group.entries} board={board} onSelect={select} />
              </TaskBoardFold>
            ))}
        </DialogContent>
      </Dialog>
    </TaskCardBlock>
  );
}

/** Reported checklist, or the close-time checklist snapshot on a closed card. */
export function TaskChecklistBlock({
  task,
  loading = false,
}: {
  task: BoardTask;
  loading?: boolean;
}) {
  const list = cardChecklist(task);
  const isNative = task["omnigent.ai:source"] === "native";
  const pct = list.total ? Math.round((100 * list.done) / list.total) : 0;
  return (
    <TaskCardBlock
      title={t(list.atClose ? "card.checklistAtClose" : "card.checklist")}
      aside={list.total ? `${list.done}/${list.total}` : undefined}
      className="tb-card-checklist"
    >
      {list.total ? (
        <>
          <div className="tb-card-checklist-bar" aria-hidden="true">
            <i style={{ width: `${pct}%` }} />
          </div>
          <ul>
            {(() => {
              const seen = new Map<string, number>();
              return list.items.map((item) => {
                const base = `${item.state}:${item.text}`;
                const occurrence = seen.get(base) ?? 0;
                seen.set(base, occurrence + 1);
                return (
                  <li
                    key={occurrence ? `${base}#${occurrence}` : base}
                    className={`check-${item.state}`}
                  >
                    <input
                      type="checkbox"
                      disabled
                      checked={item.state !== "open"}
                      aria-label={t(`card.check.${item.state}`)}
                    />
                    <span className="tb-card-check-body">
                      <span>{item.text}</span>
                      {item.evidence && <small className="tb-card-check-ev">{item.evidence}</small>}
                    </span>
                  </li>
                );
              });
            })()}
          </ul>
        </>
      ) : list.atClose && isNative ? (
        <p className="tb-card-muted">
          {loading
            ? t("card.checklistLoading")
            : hasCloseChecklistSnapshot(task)
              ? t("card.checklistEmptyAtClose")
              : t("card.checklistNotRecordedAtClose")}
        </p>
      ) : (
        <p className="tb-card-muted">
          {task.percentComplete !== undefined && !list.atClose
            ? t("card.checklistPercentOnly", { percent: task.percentComplete })
            : t("card.checklistNotSent")}
        </p>
      )}
    </TaskCardBlock>
  );
}
