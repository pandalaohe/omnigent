import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  DAY_MS,
  localDayEnd,
  localDayKey,
  localDayKeys,
  localDayStart,
  readSummaryCounts,
  type SummaryOutcome,
} from "./taskBoardHistoryQuery";
import { activityNumber } from "./TaskBoardActivityParts";
import { t } from "./taskBoardText";

const dayText = (day: string) => day.slice(5);

/** Sum one row's selected outcome counters. */
export function summaryAmount(
  counts: { done: number; failed: number; cancelled: number },
  outcomes: SummaryOutcome[],
) {
  return outcomes.reduce((sum, outcome) => sum + counts[outcome], 0);
}

function monthTicks(keys: string[], width: number) {
  const firsts = keys.filter((key) => key.endsWith("-01"));
  const max = Math.max(3, Math.floor(width / 90));
  if (firsts.length > max) return firsts.filter((_, index) => index % 2 === 0);
  return firsts.length
    ? firsts
    : keys.filter((_, index) => index % Math.max(1, Math.floor(keys.length / 6)) === 0);
}

/**
 * Stacked per-day closed task bars, one colour per project. The selected range is
 * bracketed and everything outside it dimmed; dragging selects a new range.
 */
export function TaskBoardHistoryChart({
  now,
  firstAt,
  from,
  to,
  outcomes,
  selectedProjects,
  projectLabel,
  projectColor,
  onProject,
  onRange,
}: {
  now: number;
  firstAt: number | null;
  from: number;
  to: number;
  outcomes: SummaryOutcome[];
  selectedProjects: string[];
  projectLabel: (project: string | undefined) => string;
  projectColor: (project: string) => string;
  onProject: (project: string | null) => void;
  onRange: (from: number, to: number) => void;
}) {
  const today = localDayStart(now);
  const start = Math.max(today - 364 * DAY_MS, localDayStart(firstAt ?? today));
  const year = useQuery({
    queryKey: ["taskBoard", "summaryCountsYear", start, today],
    queryFn: () => readSummaryCounts(start, localDayEnd(now)),
    retry: false,
  });
  const keys = localDayKeys(start, localDayEnd(now));
  const position = new Map(keys.map((key, at) => [key, at]));
  const byDay = keys.map(() => new Map<string, number>());
  for (const row of year.data?.days ?? []) {
    const at = position.get(row.day);
    const amount = summaryAmount(row, outcomes);
    if (at === undefined || !amount) continue;
    byDay[at].set(row.project, (byDay[at].get(row.project) ?? 0) + amount);
  }
  const projectTotals = new Map<string, number>();
  for (const day of byDay)
    for (const [project, amount] of day)
      projectTotals.set(project, (projectTotals.get(project) ?? 0) + amount);
  const ranked = [...projectTotals.entries()].sort(
    (a, b) => b[1] - a[1] || a[0].localeCompare(b[0]),
  );
  const top = ranked.slice(0, 6).map(([project]) => project);
  const stacks = [...top, ...(ranked.length > 6 ? ["other"] : [])];
  const legend = [
    ...ranked.slice(0, 7).map(([project]) => project),
    ...(ranked.length > 7 ? ["other"] : []),
  ];
  const visible = (project: string) =>
    !selectedProjects.length || selectedProjects.includes(project);
  const totals = byDay.map((day) =>
    [...day.entries()].reduce((sum, [project, amount]) => sum + (visible(project) ? amount : 0), 0),
  );
  const rankedTotals = [...totals].sort((a, b) => b - a);
  const max = Math.max(
    1,
    (rankedTotals[0] ?? 1) > (rankedTotals[1] ?? 1) * 2.5
      ? (rankedTotals[1] ?? 1) * 1.3
      : (rankedTotals[0] ?? 1),
  );
  const [preview, setPreview] = useState<[number, number] | null>(null);
  const [hover, setHover] = useState<{ x: number; y: number; at: number } | null>(null);
  const box = useRef<HTMLDivElement>(null);
  const drag = useRef<{ x: number; at: number } | null>(null);
  const [width, setWidth] = useState(1000);
  useEffect(() => {
    const element = box.current;
    if (!element) return;
    const update = () => setWidth(Math.max(240, element.clientWidth - 2));
    update();
    const observer = new ResizeObserver(update);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const W = width,
    H = W > 620 ? 170 : 132,
    pad = 20,
    ih = H - pad - 16,
    slot = W / Math.max(1, keys.length),
    x = (at: number) => at * slot;
  // Local day keys, not fixed millisecond steps: a DST transition makes one local
  // day shorter or longer, so arithmetic on DAY_MS would shift the edge by a day.
  const dayStart = (at: number) =>
    at < keys.length ? Date.parse(`${keys[at]}T00:00:00`) : localDayEnd(now);
  const rangeStart = Math.max(0, Math.min(keys.length, keys.indexOf(localDayKey(from))));
  const rangeEnd = Math.max(
    rangeStart,
    Math.min(keys.length, keys.indexOf(localDayKey(to - 1)) + 1),
  );
  const at = (clientX: number) => {
    const bounds = box.current?.querySelector("svg")?.getBoundingClientRect();
    const offset = clientX - (bounds?.left ?? 0);
    const widthPx = Math.max(1, bounds?.width ?? W);
    return Math.max(0, Math.min(keys.length - 1, Math.floor((offset / widthPx) * keys.length)));
  };
  return (
    <div className="hc" ref={box} role="group" aria-label={t("hq.chart.title")}>
      <div className="hc-h">
        <h3>{t("hq.chart.title")}</h3>
        {legend.map((project) => (
          <button
            type="button"
            key={project}
            className={`lg ${
              selectedProjects.length && !selectedProjects.includes(project) ? "off" : ""
            } ${selectedProjects.includes(project) ? "sel" : ""}`}
            aria-pressed={!selectedProjects.length || selectedProjects.includes(project)}
            title={project === "other" ? t("hq.chart.otherHint") : projectLabel(project)}
            onClick={() =>
              onProject(
                project === "other" ? null : selectedProjects.includes(project) ? null : project,
              )
            }
          >
            <i style={{ background: project === "other" ? "var(--fg3)" : projectColor(project) }}>
              {project === "other" ? "…" : projectLabel(project).slice(0, 1)}
            </i>
            <span>{project === "other" ? t("hq.chart.other") : projectLabel(project)}</span>
          </button>
        ))}
        <small className="hint">{t("hq.chart.hint")}</small>
      </div>
      {year.isError && (
        <p role="alert">
          {t("hq.chart.failed")}{" "}
          <button type="button" onClick={() => void year.refetch()}>
            {t("board.retry")}
          </button>
        </p>
      )}
      <svg
        width={W}
        height={H}
        viewBox={`0 0 ${W} ${H}`}
        onPointerDown={(event) => {
          setHover(null);
          drag.current = { x: event.clientX, at: at(event.clientX) };
          event.currentTarget.setPointerCapture?.(event.pointerId);
        }}
        onPointerMove={(event) => {
          const current = drag.current;
          if (current && Math.abs(event.clientX - current.x) > 6) {
            const end = at(event.clientX);
            setPreview([Math.min(current.at, end), Math.max(current.at, end)]);
          }
        }}
        onPointerUp={() => {
          if (preview) {
            const [a, b] = preview;
            if (b - a >= 1) onRange(dayStart(a), dayStart(b + 1));
          }
          setPreview(null);
          drag.current = null;
        }}
        onPointerCancel={() => {
          setPreview(null);
          drag.current = null;
        }}
      >
        {[1, 2, 3].map((line) => (
          <line
            key={line}
            x1={0}
            x2={W}
            y1={H - pad - (ih * line) / 4}
            y2={H - pad - (ih * line) / 4}
            stroke="var(--chart-grid)"
          />
        ))}
        {keys.map((key, index) => {
          let y = H - pad;
          const total = totals[index];
          const scale = (Math.min(1, max / Math.max(1, total)) * ih) / max;
          const barWidth = Math.max(1, slot - (slot > 8 ? 2 : 1));
          return (
            <g key={key} opacity={index >= rangeStart - 0.5 && index < rangeEnd + 0.5 ? 1 : 0.26}>
              {stacks.map((project) => {
                const amount =
                  project === "other"
                    ? [...byDay[index]]
                        .filter(([id]) => !top.includes(id) && visible(id))
                        .reduce((sum, [, value]) => sum + value, 0)
                    : visible(project)
                      ? (byDay[index].get(project) ?? 0)
                      : 0;
                if (!amount) return null;
                const height = Math.max(1, amount * scale);
                y -= height;
                return (
                  <rect
                    key={project}
                    x={x(index)}
                    y={y}
                    width={barWidth}
                    height={Math.max(1, height - 0.6)}
                    fill={project === "other" ? "var(--fg3)" : projectColor(project)}
                  />
                );
              })}
              {total > max && (
                <text className="r-cap" x={x(index) + slot / 2} y={12}>
                  {activityNumber(total)}
                </text>
              )}
              <rect
                className="r-hit"
                onPointerEnter={(event) =>
                  setHover({ x: event.clientX, y: event.clientY, at: index })
                }
                onPointerLeave={() => setHover(null)}
                x={x(index)}
                y={12}
                width={Math.max(2, slot)}
                height={ih}
              >
                <title>
                  {key}
                  {": "}
                  {activityNumber(total)} {t("hq.col.tasks")}
                </title>
              </rect>
            </g>
          );
        })}
        {monthTicks(keys, W).map((key) => {
          const index = position.get(key) ?? 0;
          if (x(index) < 20 || x(index) > W - 20) return null;
          return (
            <text
              key={key}
              x={x(index)}
              y={H - 5}
              fill="var(--fg2)"
              fontSize={12}
              textAnchor="middle"
            >
              {dayText(key)}
            </text>
          );
        })}
        {[rangeStart, rangeEnd].map((edge, index) => (
          <line
            key={index ? "end" : "start"}
            role="slider"
            aria-label={t(index ? "hq.chart.rangeEnd" : "hq.chart.rangeStart")}
            aria-valuemin={start}
            aria-valuemax={localDayEnd(now)}
            aria-valuenow={dayStart(edge)}
            tabIndex={0}
            x1={x(edge)}
            x2={x(edge)}
            y1={4}
            y2={H - pad}
            className="r-edge"
            onKeyDown={(event) => {
              if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
              event.preventDefault();
              const step = event.key === "ArrowLeft" ? -1 : 1;
              if (index) {
                // The end edge moves one local day, never before the start edge.
                const next = Math.max(rangeStart + 1, rangeEnd + step);
                onRange(from, dayStart(Math.min(keys.length, next)));
              } else {
                const next = Math.max(0, Math.min(rangeEnd - 1, rangeStart + step));
                onRange(dayStart(next), to);
              }
            }}
          />
        ))}
        {preview && (
          <rect
            className="r-shade"
            x={x(preview[0])}
            y={4}
            width={Math.max(1, (preview[1] - preview[0] + 1) * slot)}
            height={ih + 8}
          />
        )}
      </svg>
      {hover && (
        <div
          role="tooltip"
          className="hc-tip"
          style={{ left: Math.min(hover.x + 12, Math.max(8, width - 240)), top: hover.y + 14 }}
        >
          <b>
            {keys[hover.at]}
            {" · "}
            {activityNumber(totals[hover.at])} {t("hq.col.tasks")}
          </b>
          {[...byDay[hover.at]]
            .filter(([project]) => visible(project))
            .sort((a, b) => b[1] - a[1])
            .slice(0, 5)
            .map(([project, amount]) => (
              <span className="r" key={project}>
                <i style={{ background: projectColor(project) }} />
                {projectLabel(project)}
                <em>{activityNumber(amount)}</em>
              </span>
            ))}
          {!(byDay[hover.at]?.size ?? 0) && <span className="r">{t("hq.chart.emptyDay")}</span>}
        </div>
      )}
      {year.isSuccess && !ranked.length && <p className="hq-empty">{t("hq.noProjects")}</p>}
    </div>
  );
}
