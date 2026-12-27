import { CalendarClockIcon, CheckIcon, ClockIcon, PlayIcon } from "lucide-react";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import * as PopoverPrimitive from "radix-ui/popover";
import { useEffect, useState, useRef } from "react";
import { TaskBoardRouteMap } from "./TaskBoardRouteMap";
import type { BoardSession } from "./taskBoardNative";
import type { TaskSource } from "./taskBoardData";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@/lib/routing";
import { OverflowTooltip } from "@/components/ui/overflow-tooltip";
import {
  buildNarrowTimelineModel,
  buildWideTimelineModel,
  boardOverviewKey,
  type OverviewResponse,
  type OverviewClosedItem,
  type OverviewTaskItem,
  type OverviewTimeline,
} from "./taskBoardOverviewData";
import { HOUR } from "./taskBoardRouteData";
import { useTaskBoardTree } from "./taskBoardTreeData";
import { readBoardJson, useBoardReadScope } from "./taskBoardRead";
import { formatDate, formatNumber, t } from "./taskBoardText";

export interface TimelineTarget {
  source: string;
  uid: string;
}

function shortClock(ms: number): string {
  return formatDate(ms, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
}

function shortDayClock(ms: number, now: number): string {
  const d = new Date(ms);
  const n = new Date(now);
  if (d.getDate() === n.getDate() && d.getMonth() === n.getMonth()) return shortClock(ms);
  return formatDate(ms, {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
}

function itemLabel(item: { key: string | null; title: string }): string {
  return item.key || item.title;
}

function BucketPopoverList({
  doneHeading,
  doneItems,
  startedHeading,
  startedItems,
  onSelectTask,
}: {
  doneHeading?: string;
  doneItems?: OverviewClosedItem[];
  startedHeading?: string;
  startedItems?: OverviewTaskItem[];
  onSelectTask: (target: TimelineTarget) => void;
}) {
  return (
    <div className="tb-tl-pop">
      {doneItems && doneItems.length > 0 && (
        <div className="tb-tl-pop-group">
          {doneHeading && <h4>{doneHeading}</h4>}
          <ul>
            {doneItems.map((item) => (
              <li key={`${item.source}:${item.uid}`}>
                <PopoverPrimitive.Close asChild>
                  <button
                    type="button"
                    onClick={() => onSelectTask({ source: item.source, uid: item.uid })}
                  >
                    {item.key && <span className="tb-ov-key">{item.key}</span>}
                    <span className="tb-tl-pop-title">{item.title}</span>
                    <span className="tb-tl-pop-time">{shortClock(Date.parse(item.closedAt))}</span>
                  </button>
                </PopoverPrimitive.Close>
              </li>
            ))}
          </ul>
        </div>
      )}
      {startedItems && startedItems.length > 0 && (
        <div className="tb-tl-pop-group">
          {startedHeading && <h4>{startedHeading}</h4>}
          <ul>
            {startedItems.map((item) => (
              <li key={`${item.source}:${item.uid}`}>
                {item.scheduleId ? (
                  <Link
                    to={`/tasks/${encodeURIComponent(item.scheduleId)}`}
                    className="tb-tl-pop-link"
                  >
                    <span className="tb-tl-pop-title">{item.title}</span>
                    {item.plannedAt && (
                      <span className="tb-tl-pop-time">
                        {shortClock(Date.parse(item.plannedAt))}
                      </span>
                    )}
                  </Link>
                ) : (
                  <PopoverPrimitive.Close asChild>
                    <button
                      type="button"
                      onClick={() => onSelectTask({ source: item.source, uid: item.uid })}
                    >
                      {item.key && <span className="tb-ov-key">{item.key}</span>}
                      <span className="tb-tl-pop-title">{item.title}</span>
                      {item.plannedAt && (
                        <span className="tb-tl-pop-time">
                          {shortClock(Date.parse(item.plannedAt))}
                        </span>
                      )}
                    </button>
                  </PopoverPrimitive.Close>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function MissingDates({ ids }: { ids: string[] }) {
  const scope = useBoardReadScope();
  const [visible, setVisible] = useState<"peek" | "pinned" | null>(null);
  const close = useRef<ReturnType<typeof setTimeout>>(undefined);
  const cancel = () => clearTimeout(close.current);
  useEffect(() => () => clearTimeout(close.current), []);
  const peek = () => {
    cancel();
    setVisible((value) => value ?? "peek");
  };
  const hide = () => {
    cancel();
    close.current = setTimeout(() => setVisible((value) => (value === "peek" ? null : value)), 160);
  };
  const sources = useQuery({
    queryKey: ["taskBoard", "sourceNames", scope],
    queryFn: ({ signal }) =>
      readBoardJson<{ sources: TaskSource[] }>("/v1/me/tasks/sources", signal),
    enabled: visible !== null && ids.length > 0,
    staleTime: 60_000,
    retry: false,
  });
  if (!ids.length) return null;
  const names = new Map(sources.data?.sources?.map((source) => [source.id, source.name]));
  const caption = t("overview.timeline.missingDates", { count: ids.length });
  return (
    <Popover
      open={visible !== null}
      onOpenChange={(open) => {
        cancel();
        setVisible((current) => (open || current === "peek" ? "pinned" : null));
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          className="tb-tl-source"
          onPointerEnter={(event) => {
            if (event.pointerType === "mouse") peek();
          }}
          onPointerLeave={hide}
          onFocus={(event) => {
            if (event.currentTarget.matches(":focus-visible")) peek();
          }}
          onBlur={hide}
        >
          {caption}
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        aria-label={caption}
        className="max-h-[52dvh] max-w-[90vw] overflow-auto"
        onOpenAutoFocus={(event) => event.preventDefault()}
        onCloseAutoFocus={(event) => event.preventDefault()}
        onEscapeKeyDown={() => setVisible(null)}
        onInteractOutside={() => setVisible(null)}
        onPointerEnter={cancel}
        onPointerLeave={hide}
      >
        <strong>{caption}</strong>
        <ul className="grid gap-1.5 text-sm wrap-anywhere">
          {ids.map((id) => (
            <li key={id} title={id}>
              {names.get(id) || id}
            </li>
          ))}
        </ul>
      </PopoverContent>
    </Popover>
  );
}

function RouteSchedule({
  timeline,
  onSelectTask,
}: {
  timeline: OverviewTimeline;
  onSelectTask: (item: TimelineTarget) => void;
}) {
  const now = Date.parse(timeline.now);
  return (
    <div className="tb-tl-route-footer">
      {timeline.future12h.count > 0 && (
        <section className="tb-tl-plan-row">
          <h3>
            <CalendarClockIcon size={16} />
            {t("overview.timeline.next12")}
          </h3>
          {timeline.future12h.items.map((item) => (
            <LaterChip
              key={JSON.stringify([item.source, item.uid])}
              item={item}
              now={now}
              onSelectTask={onSelectTask}
            />
          ))}
        </section>
      )}
      <div className="tb-tl-legend">
        <MissingDates ids={timeline.sourcesWithoutPlanned} />
        {(
          [
            ["earlier", t("overview.timeline.earlierTitle")],
            ["later", t("overview.timeline.later")],
            ["unplannedTodo", t("overview.timeline.unplannedTitle")],
          ] as const
        ).map(([key, label]) => {
          const list = timeline[key];
          return (
            list.count > 0 && (
              <Popover key={key}>
                <PopoverTrigger asChild>
                  <button type="button" className="tb-ov-link">
                    {label}
                    {" · "}
                    {list.count}
                  </button>
                </PopoverTrigger>
                <PopoverContent className="max-h-[60dvh] max-w-[90vw] overflow-auto">
                  <BucketPopoverList
                    startedHeading={label}
                    startedItems={list.items}
                    onSelectTask={onSelectTask}
                  />
                </PopoverContent>
              </Popover>
            )
          );
        })}
      </div>
    </div>
  );
}

function LaterChip({
  item,
  now,
  onSelectTask,
}: {
  item: OverviewTaskItem;
  now: number;
  onSelectTask: (target: TimelineTarget) => void;
}) {
  const prefix =
    item.laterKind === "recurring"
      ? item.recurText || t("overview.timeline.recurLabel")
      : item.laterKind === "deferred"
        ? t("overview.timeline.deferredLabel")
        : item.plannedAt
          ? shortDayClock(Date.parse(item.plannedAt), now)
          : "";
  const label = [prefix, itemLabel(item)].filter(Boolean).join(" ");
  if (item.scheduleId) {
    return (
      <Link
        to={`/tasks/${encodeURIComponent(item.scheduleId)}`}
        className="tb-tl-later-chip"
        title={item.title}
      >
        {label}
      </Link>
    );
  }
  return (
    <button
      type="button"
      className="tb-tl-later-chip"
      title={item.title}
      onClick={() => onSelectTask({ source: item.source, uid: item.uid })}
    >
      {label}
    </button>
  );
}

export function TaskBoardTimeline({
  timeline,
  mode,
  onSelectTask,
}: {
  timeline: OverviewTimeline;
  mode: "narrow" | "wide";
  onSelectTask: (target: TimelineTarget) => void;
}) {
  const narrow = mode === "narrow";
  const narrowModel = narrow ? buildNarrowTimelineModel(timeline) : null;
  const wideModel = !narrow ? buildWideTimelineModel(timeline) : null;
  const now = narrowModel?.now ?? wideModel!.now;
  const pastFrom = narrowModel?.pastFrom ?? wideModel!.pastFrom;
  const futureShown = narrowModel?.futureShown ?? wideModel!.futureShown;
  const futureMore = narrowModel?.futureMore ?? wideModel!.futureMore;
  const futureMoreCount = narrowModel?.futureMoreCount ?? wideModel!.futureMoreCount;
  const laterShown = narrowModel?.laterShown ?? wideModel!.laterShown;
  const laterMoreCount = narrowModel?.laterMoreCount ?? wideModel!.laterMoreCount;
  const hasLater = timeline.later.count > 0;
  const sourcesWithoutPlanned = timeline.sourcesWithoutPlanned;

  const pastTickHours = narrow ? [0, 12] : [0, 6, 12, 18];
  const futureTickHours = narrow ? [6] : [4, 8];

  const renderFutureItemTrigger = (item: OverviewTaskItem, text: string) => {
    const extraTitle = item.key && item.key !== item.title ? item.title : undefined;
    return item.scheduleId ? (
      <OverflowTooltip text={extraTitle ? `${text} · ${extraTitle}` : text}>
        <Link
          to={`/tasks/${encodeURIComponent(item.scheduleId)}`}
          className="tb-tl-node-inner"
          title={item.title}
        >
          <span className="tb-tl-dot" aria-hidden="true" />
          {/* The swipeable label shares the link's single keyboard stop. */}
          <span className="tb-tl-lb" tabIndex={-1}>
            {text}
          </span>
        </Link>
      </OverflowTooltip>
    ) : (
      <button
        type="button"
        className="tb-tl-node-inner"
        title={item.title}
        onClick={() => onSelectTask({ source: item.source, uid: item.uid })}
      >
        <span className="tb-tl-dot" aria-hidden="true" />
        <span className="tb-tl-lb">{text}</span>
      </button>
    );
  };

  return (
    <div className={`tb-tl ${narrow ? "narrow" : "wide"}`}>
      <div className={`tb-tl-axis ${narrow ? "narrow" : "wide"} ${hasLater ? "has-later" : ""}`}>
        <div className="tb-tl-seg tb-tl-seg-earlier">
          <div className="tb-tl-collapsed">
            <Popover>
              <PopoverTrigger asChild>
                <button
                  type="button"
                  className="tb-ov-link tb-tl-earlier-btn"
                  title={t("overview.timeline.earlierTitle")}
                >
                  <span>{t("overview.timeline.earlier")}</span>
                  <strong>{formatNumber(timeline.earlier.count)}</strong>
                </button>
              </PopoverTrigger>
              <PopoverContent align="start" className="max-h-[60dvh] w-80 overflow-auto p-2">
                {timeline.earlier.items.length > 0 ? (
                  <BucketPopoverList
                    startedHeading={t("overview.timeline.earlierTitle")}
                    startedItems={timeline.earlier.items}
                    onSelectTask={onSelectTask}
                  />
                ) : (
                  <p className="tb-ov-empty">{t("overview.timeline.emptyList")}</p>
                )}
              </PopoverContent>
            </Popover>
          </div>
        </div>

        <div className="tb-tl-seg tb-tl-seg-past">
          <div className="tb-tl-seg-head">
            <span>{t("overview.timeline.past24", { count: timeline.done24Total })}</span>
            <span>{t("overview.timeline.started24", { count: timeline.started24Total })}</span>
          </div>
          {narrowModel &&
            narrowModel.pastNodes.map((node) => (
              <Popover key={`q-${node.index}`}>
                <PopoverTrigger asChild>
                  <button
                    type="button"
                    className={`tb-tl-node tb-tl-done ${node.anchor}`}
                    style={{ left: `${node.xPct}%`, top: `${node.row === 0 ? 34 : 80}px` }}
                  >
                    <span className="tb-tl-dot" aria-hidden="true" />
                    <span className="tb-tl-lb">
                      {node.doneCount > 0 && (
                        <span>{t("overview.timeline.doneNode", { count: node.doneCount })}</span>
                      )}
                      {node.startedCount > 0 && (
                        <strong className="tb-tl-lb-run">
                          {t("overview.timeline.startedNode", { count: node.startedCount })}
                        </strong>
                      )}
                    </span>
                  </button>
                </PopoverTrigger>
                <PopoverContent align="center" className="max-h-[60dvh] w-80 overflow-auto p-2">
                  <BucketPopoverList
                    doneHeading={t("overview.timeline.bucketDone", { count: node.doneCount })}
                    doneItems={node.doneItems}
                    startedHeading={t("overview.timeline.bucketStarted", {
                      count: node.startedCount,
                    })}
                    startedItems={node.startedItems}
                    onSelectTask={onSelectTask}
                  />
                </PopoverContent>
              </Popover>
            ))}
          {wideModel && (
            <>
              {wideModel.doneNodes.map((node) => (
                <Popover key={`d-${node.index}`}>
                  <PopoverTrigger asChild>
                    <button
                      type="button"
                      className={`tb-tl-node tb-tl-done ${node.anchor}`}
                      style={{ left: `${node.xPct}%`, top: `${34 + node.row * 40}px` }}
                    >
                      <span className="tb-tl-dot" aria-hidden="true" />
                      <span className="tb-tl-lb">
                        {node.count === 1 && node.items[0]
                          ? itemLabel(node.items[0])
                          : t("overview.timeline.doneNode", { count: node.count })}
                      </span>
                    </button>
                  </PopoverTrigger>
                  <PopoverContent align="center" className="max-h-[60dvh] w-80 overflow-auto p-2">
                    <BucketPopoverList
                      doneHeading={t("overview.timeline.bucketDone", { count: node.count })}
                      doneItems={node.items}
                      onSelectTask={onSelectTask}
                    />
                  </PopoverContent>
                </Popover>
              ))}
              {wideModel.startedNodes.map((node) => (
                <Popover key={`s-${node.index}`}>
                  <PopoverTrigger asChild>
                    <button
                      type="button"
                      className={`tb-tl-node tb-tl-run ${node.anchor}`}
                      style={{ left: `${node.xPct}%`, top: `${118 + node.row * 30}px` }}
                    >
                      <span className="tb-tl-dot" aria-hidden="true" />
                      <span className="tb-tl-lb">
                        {t("overview.timeline.startedNode", { count: node.count })}
                      </span>
                    </button>
                  </PopoverTrigger>
                  <PopoverContent align="center" className="max-h-[60dvh] w-80 overflow-auto p-2">
                    <BucketPopoverList
                      startedHeading={t("overview.timeline.bucketStarted", { count: node.count })}
                      startedItems={node.items}
                      onSelectTask={onSelectTask}
                    />
                  </PopoverContent>
                </Popover>
              ))}
            </>
          )}
          <div className="tb-tl-ticks">
            {pastTickHours.map((h) => (
              <span
                key={h}
                style={{ left: `${(h / 24) * 100}%` }}
                className={h === 0 ? "tb-tl-tick-start" : undefined}
              >
                {shortClock(pastFrom + h * HOUR)}
              </span>
            ))}
            <span className="tb-tl-tick-end">{t("overview.timeline.nowTick")}</span>
          </div>
        </div>

        <div className="tb-tl-seg tb-tl-seg-future">
          <div className="tb-tl-seg-head">
            <span>{t("overview.timeline.next12")}</span>
            <span>{t("overview.timeline.itemsCount", { count: timeline.future12h.count })}</span>
          </div>
          {futureShown.length > 0 ? (
            <>
              {futureShown.map((node) => {
                const top = narrow ? 34 + node.row * 48 : 34 + node.row * 42;
                const isCluster = node.items.length > 1;
                const label = isCluster
                  ? t("overview.timeline.clusterCount", {
                      time: shortClock(node.at),
                      count: node.items.length,
                    })
                  : `${shortClock(node.at)} ${itemLabel(node.item)}`;
                return (
                  <div
                    key={`${node.item.source}:${node.item.uid}`}
                    className={`tb-tl-node tb-tl-plan ${node.anchor}`}
                    style={{ left: `${node.xPct}%`, top: `${top}px` }}
                  >
                    {isCluster ? (
                      <Popover>
                        <PopoverTrigger asChild>
                          <button
                            type="button"
                            className="tb-tl-pill tb-tl-pill-plan"
                            title={label}
                          >
                            <CalendarClockIcon className="size-3" aria-hidden="true" />
                            <span>{label}</span>
                          </button>
                        </PopoverTrigger>
                        <PopoverContent
                          align="center"
                          className="max-h-[60dvh] w-80 overflow-auto p-2"
                        >
                          <BucketPopoverList
                            startedHeading={t("overview.timeline.next12")}
                            startedItems={node.items}
                            onSelectTask={onSelectTask}
                          />
                        </PopoverContent>
                      </Popover>
                    ) : (
                      renderFutureItemTrigger(node.item, label)
                    )}
                  </div>
                );
              })}
              {futureMoreCount > 0 && (
                <Popover>
                  <PopoverTrigger asChild>
                    <button type="button" className="tb-ov-link tb-tl-fut-more">
                      {t("overview.timeline.futureMore", { count: futureMoreCount })}
                    </button>
                  </PopoverTrigger>
                  <PopoverContent align="end" className="max-h-[60dvh] w-80 overflow-auto p-2">
                    <BucketPopoverList
                      startedHeading={t("overview.timeline.next12")}
                      startedItems={futureMore}
                      onSelectTask={onSelectTask}
                    />
                  </PopoverContent>
                </Popover>
              )}
            </>
          ) : (
            <div className="tb-tl-collapsed tb-tl-empty-future">
              <span>{t("overview.timeline.futureEmpty")}</span>
            </div>
          )}
          <div className="tb-tl-ticks">
            {futureTickHours.map((h) => (
              <span key={h} style={{ left: `${(h / 12) * 100}%` }}>
                {shortClock(now + h * HOUR)}
              </span>
            ))}
            <span className="tb-tl-tick-end">{t("overview.timeline.plus12h")}</span>
          </div>
        </div>

        {hasLater && (
          <div className="tb-tl-seg tb-tl-seg-later">
            <div className="tb-tl-seg-head">
              <span>{t("overview.timeline.later")}</span>
            </div>
            <div className="tb-tl-undated">
              {laterShown.map((item) => (
                <LaterChip
                  key={`${item.source}:${item.uid}`}
                  item={item}
                  now={now}
                  onSelectTask={onSelectTask}
                />
              ))}
              {laterMoreCount > 0 && (
                <Popover>
                  <PopoverTrigger asChild>
                    <button type="button" className="tb-ov-link">
                      {t("overview.timeline.laterMore", { count: laterMoreCount })}
                    </button>
                  </PopoverTrigger>
                  <PopoverContent align="end" className="max-h-[60dvh] w-80 overflow-auto p-2">
                    <BucketPopoverList
                      startedHeading={t("overview.timeline.later")}
                      startedItems={timeline.later.items}
                      onSelectTask={onSelectTask}
                    />
                  </PopoverContent>
                </Popover>
              )}
            </div>
          </div>
        )}
      </div>

      {/* Narrow / mobile chronological list (replaces horizontal axis below 720px). */}
      <div className="tb-tl-list">
        <div className="tb-tl-list-seg">
          <h4>
            <span>{t("overview.timeline.past24", { count: timeline.done24Total })}</span>
            <Popover>
              <PopoverTrigger asChild>
                <button type="button" className="tb-ov-link">
                  {`${t("overview.timeline.earlier")} ${formatNumber(timeline.earlier.count)}`}
                </button>
              </PopoverTrigger>
              <PopoverContent align="end" className="max-h-[60dvh] w-72 overflow-auto p-2">
                <BucketPopoverList
                  startedHeading={t("overview.timeline.earlierTitle")}
                  startedItems={timeline.earlier.items}
                  onSelectTask={onSelectTask}
                />
              </PopoverContent>
            </Popover>
          </h4>
          <ul>
            {narrowModel && narrowModel.pastNodes.length > 0 ? (
              [...narrowModel.pastNodes].reverse().map((node) => (
                <li key={`m-q-${node.index}`}>
                  <Popover>
                    <PopoverTrigger asChild>
                      <button type="button">
                        <span className="tb-tl-list-tm">{shortClock(node.from)}</span>
                        <span className="tb-tl-list-txt">
                          {[
                            node.doneCount > 0
                              ? t("overview.timeline.doneNode", { count: node.doneCount })
                              : "",
                            node.startedCount > 0
                              ? t("overview.timeline.startedNode", { count: node.startedCount })
                              : "",
                          ]
                            .filter(Boolean)
                            .join(" · ")}
                        </span>
                      </button>
                    </PopoverTrigger>
                    <PopoverContent align="start" className="max-h-[60dvh] w-72 overflow-auto p-2">
                      <BucketPopoverList
                        doneHeading={t("overview.timeline.bucketDone", { count: node.doneCount })}
                        doneItems={node.doneItems}
                        startedHeading={t("overview.timeline.bucketStarted", {
                          count: node.startedCount,
                        })}
                        startedItems={node.startedItems}
                        onSelectTask={onSelectTask}
                      />
                    </PopoverContent>
                  </Popover>
                </li>
              ))
            ) : wideModel &&
              (wideModel.doneNodes.length > 0 || wideModel.startedNodes.length > 0) ? (
              [
                ...wideModel.doneNodes.map((n) => ({ kind: "done" as const, at: n.from, node: n })),
                ...wideModel.startedNodes.map((n) => ({
                  kind: "start" as const,
                  at: n.from,
                  node: n,
                })),
              ]
                .sort((a, b) => b.at - a.at)
                .map((entry) => (
                  <li key={`m-${entry.kind}-${entry.node.index}`}>
                    <Popover>
                      <PopoverTrigger asChild>
                        <button type="button">
                          <span className="tb-tl-list-tm">{shortClock(entry.at)}</span>
                          <span className="tb-tl-list-txt">
                            {entry.kind === "done"
                              ? t("overview.timeline.doneNode", { count: entry.node.count })
                              : t("overview.timeline.startedNode", { count: entry.node.count })}
                          </span>
                        </button>
                      </PopoverTrigger>
                      <PopoverContent
                        align="start"
                        className="max-h-[60dvh] w-72 overflow-auto p-2"
                      >
                        {entry.kind === "done" ? (
                          <BucketPopoverList
                            doneHeading={t("overview.timeline.bucketDone", {
                              count: entry.node.count,
                            })}
                            doneItems={entry.node.items}
                            onSelectTask={onSelectTask}
                          />
                        ) : (
                          <BucketPopoverList
                            startedHeading={t("overview.timeline.bucketStarted", {
                              count: entry.node.count,
                            })}
                            startedItems={entry.node.items}
                            onSelectTask={onSelectTask}
                          />
                        )}
                      </PopoverContent>
                    </Popover>
                  </li>
                ))
            ) : (
              <li className="tb-ov-empty">{t("overview.timeline.emptyList")}</li>
            )}
          </ul>
        </div>

        <div className="tb-tl-list-seg">
          <h4>
            <span>{t("overview.timeline.next12")}</span>
            <span>{t("overview.timeline.itemsCount", { count: timeline.future12h.count })}</span>
          </h4>
          <ul>
            {futureShown.length > 0 ? (
              <>
                {futureShown.flatMap((node) =>
                  node.items.map((entry) => {
                    const entryAt = entry.plannedAt ? Date.parse(entry.plannedAt) : node.at;
                    return (
                      <li key={`m-f-${entry.source}:${entry.uid}`}>
                        {entry.scheduleId ? (
                          <Link to={`/tasks/${encodeURIComponent(entry.scheduleId)}`}>
                            <span className="tb-tl-list-tm">{shortClock(entryAt)}</span>
                            <span className="tb-tl-list-txt">{entry.title}</span>
                          </Link>
                        ) : (
                          <button
                            type="button"
                            onClick={() => onSelectTask({ source: entry.source, uid: entry.uid })}
                          >
                            <span className="tb-tl-list-tm">{shortClock(entryAt)}</span>
                            {entry.key && <span className="tb-ov-key">{entry.key}</span>}
                            <span className="tb-tl-list-txt">{entry.title}</span>
                          </button>
                        )}
                      </li>
                    );
                  }),
                )}
                {futureMoreCount > 0 && (
                  <li>
                    <Popover>
                      <PopoverTrigger asChild>
                        <button type="button" className="tb-ov-link">
                          {t("overview.timeline.futureMore", { count: futureMoreCount })}
                        </button>
                      </PopoverTrigger>
                      <PopoverContent
                        align="start"
                        className="max-h-[60dvh] w-72 overflow-auto p-2"
                      >
                        <BucketPopoverList
                          startedHeading={t("overview.timeline.next12")}
                          startedItems={futureMore}
                          onSelectTask={onSelectTask}
                        />
                      </PopoverContent>
                    </Popover>
                  </li>
                )}
              </>
            ) : (
              <li className="tb-ov-empty">{t("overview.timeline.futureEmpty")}</li>
            )}
          </ul>
        </div>

        {hasLater && (
          <div className="tb-tl-list-seg">
            <h4>
              <span>{t("overview.timeline.later")}</span>
              <span>{t("overview.timeline.itemsCount", { count: timeline.later.count })}</span>
            </h4>
            <div className="tb-tl-undated tb-tl-list-pad">
              {laterShown.map((item) => (
                <LaterChip
                  key={`m-l-${item.source}:${item.uid}`}
                  item={item}
                  now={now}
                  onSelectTask={onSelectTask}
                />
              ))}
            </div>
          </div>
        )}
      </div>

      <div className="tb-tl-legend">
        <MissingDates ids={sourcesWithoutPlanned} />
        <span className="tb-tl-leg-done">
          <CheckIcon className="size-3.5" aria-hidden="true" />
          {t("overview.timeline.legendDone")}
        </span>
        <span className="tb-tl-leg-run">
          <PlayIcon className="size-3.5" aria-hidden="true" />
          {t("overview.timeline.legendStarted")}
        </span>
        <span className="tb-tl-leg-plan">
          <CalendarClockIcon className="size-3.5" aria-hidden="true" />
          {t("overview.timeline.legendScheduled")}
        </span>
        <span className="tb-ov-muted">{t("overview.timeline.legendDashed")}</span>
        {timeline.unplannedTodo.count > 0 && (
          <Popover>
            <PopoverTrigger asChild>
              <button type="button" className="tb-ov-link">
                {t("overview.timeline.unplannedTodo", { count: timeline.unplannedTodo.count })}
              </button>
            </PopoverTrigger>
            <PopoverContent align="end" className="max-h-[60dvh] w-80 overflow-auto p-2">
              <BucketPopoverList
                startedHeading={t("overview.timeline.unplannedTitle")}
                startedItems={timeline.unplannedTodo.items}
                onSelectTask={onSelectTask}
              />
            </PopoverContent>
          </Popover>
        )}
      </div>
    </div>
  );
}

export function TaskBoardTimelinePage({
  sessions,
  hiddenSources,
  timeline,
  overview,
  scopeTitle,
  loading,
  error,
  onRetry,
  project,
  series,
  onScopeChange,
  onSelectTask,
}: {
  sessions: BoardSession[];
  hiddenSources: string[];
  timeline: OverviewTimeline | null;
  overview?: OverviewResponse;
  scopeTitle?: string | null;
  loading?: boolean;
  error?: boolean;
  onRetry?: () => void;
  project: string | null;
  series: string | null;
  onScopeChange: (project: string | null, series?: string | null) => void;
  onSelectTask: (target: TimelineTarget) => void;
}) {
  const viewerScope = useBoardReadScope();
  const tree = useTaskBoardTree(project, null);
  const client = useQueryClient();
  const projects = new Map<string, string | null>();
  const groups = new Map<string, string | null>();
  // Broader projections may already be cached from before the user narrowed the
  // scope. Keep their choices available without issuing a broader request.
  const cached = (key?: string) =>
    client.getQueryData<OverviewResponse>(boardOverviewKey(viewerScope, key));
  const readings = [cached(), project ? cached(project) : undefined, overview];
  for (const reading of new Set(readings)) {
    for (const { key, name } of reading?.projects ?? []) projects.set(key, name);
    for (const scope of reading?.timeline?.closedScopes ?? []) {
      if (!projects.has(scope.projectKey)) projects.set(scope.projectKey, null);
      if (scope.projectKey === project && (!groups.has(scope.groupId) || scope.name)) {
        groups.set(scope.groupId, scope.name);
      }
    }
  }
  for (const entry of tree.data?.projects ?? []) {
    if (entry.name || !projects.has(entry.key)) projects.set(entry.key, entry.name);
    if (entry.key !== project) continue;
    for (const { id, name } of entry.series) {
      if (name || !groups.has(id)) groups.set(id, name);
    }
  }
  const hasProject = project !== null && projects.has(project);
  const projectLabel =
    (project && projects.get(project)) ||
    scopeTitle ||
    project ||
    t("overview.timeline.allProjects");
  const heading = t("overview.timeline.pageTitle", {
    scope:
      series === null
        ? projectLabel
        : `${projectLabel} › ${groups.get(series) || series || t("tree.ungroupedSeries")}`,
  });
  return (
    <section className="tb-tl-page" aria-label={heading}>
      <div className="tb-tl-page-head">
        <h2>
          <ClockIcon className="size-4" aria-hidden="true" />
          {heading}
        </h2>
        <span className="tb-ov-muted tb-ov-hide-sm">{t("overview.timeline.connections")}</span>
        <select
          className="tb-filter-control"
          aria-label={t("overview.timeline.project")}
          value={project ?? ""}
          onChange={(event) => onScopeChange(event.target.value || null)}
        >
          <option value="">{t("overview.timeline.allProjects")}</option>
          {project && !hasProject && <option value={project}>{projectLabel}</option>}
          {[...projects]
            .filter(([key]) => key !== "")
            .map(([key, name]) => (
              <option key={key} value={key}>
                {name || key}
              </option>
            ))}
        </select>
        {project && (
          <select
            className="tb-filter-control"
            aria-label={t("overview.timeline.series")}
            value={series === null ? "" : `series:${series}`}
            onChange={(event) =>
              onScopeChange(project, event.target.value ? event.target.value.slice(7) : null)
            }
          >
            <option value="">{t("overview.timeline.allSeries")}</option>
            {series !== null && !groups.has(series) && (
              <option value={`series:${series}`}>{series || t("tree.ungroupedSeries")}</option>
            )}
            {[...groups].map(([id, name]) => (
              <option key={id} value={`series:${id}`}>
                {name || id || t("tree.ungroupedSeries")}
              </option>
            ))}
          </select>
        )}
      </div>
      <div className="tb-ov-sect">
        <div className="tb-ov-sect-body">
          {timeline ? (
            <div className="tb-tl">
              <TaskBoardRouteMap
                key={JSON.stringify([project, series])}
                sessions={sessions}
                hiddenSources={hiddenSources}
                projects={projects}
                now={Date.parse(timeline.now) || Date.now()}
                project={project}
                series={series}
                onSelectTask={onSelectTask}
              />
              <RouteSchedule timeline={timeline} onSelectTask={onSelectTask} />
            </div>
          ) : loading ? (
            <div className="py-10 text-center">
              <span className="tb-ov-muted">{t("board.loading")}</span>
            </div>
          ) : error ? (
            <div role="alert" className="tb-read-error">
              <span>{t("overview.loadFailed")}</span>
              {onRetry && (
                <button type="button" className="tb-ov-btn" onClick={onRetry}>
                  {t("board.retry")}
                </button>
              )}
            </div>
          ) : null}
        </div>
      </div>
    </section>
  );
}
