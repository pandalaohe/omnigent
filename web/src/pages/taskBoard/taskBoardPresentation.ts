import { uiLanguage } from "@/lib/uiLanguage";
import { statusDuration } from "@/lib/statusFormat";
import type { BoardTask } from "./taskBoardData";
import { formatDate, t } from "./taskBoardText";

const looksInternal = (value: string) =>
  /^kit[-_]\S+$/i.test(value) ||
  /^\S+@[0-9a-f]{8,}$/i.test(value) ||
  /^[0-9a-f-]{16,}$/i.test(value);

export const activityName = (...values: (string | null | undefined)[]) =>
  values.find(
    (value): value is string =>
      typeof value === "string" && Boolean(value.trim()) && !looksInternal(value.trim()),
  );

export const activityTaskName = (task: BoardTask) =>
  activityName(
    task["omnigent.ai:sourceDisplay"]?.identity?.label,
    task.title,
    task["omnigent.ai:key"],
  ) ?? t("g6.untitledTask");

export const activityTaskKey = (task: BoardTask) => {
  return activityName(task["omnigent.ai:sourceDisplay"]?.identity?.key, task["omnigent.ai:key"]);
};

export const activityAgentName = (id?: string | null, label?: string | null) => {
  const name = activityName(label);
  if (name) return name;
  if (!id) return t("g6.unassigned");
  const known: Record<string, string> = {
    pi: t("g6.agent.pi"),
    codex: t("g6.agent.codex"),
    claude: t("g6.agent.claude"),
    antigravity: t("g6.agent.antigravity"),
  };
  return known[id] ?? known[id.split("@")[0]] ?? t("g6.agent.unknown");
};

export const activitySourceName = (
  source: string,
  _task?: BoardTask,
  sourceLabels?: Record<string, string>,
) => {
  return activityName(sourceLabels?.[source]) ?? t("g6.taskSource");
};

export const activityFieldName = (field: string, task?: BoardTask) =>
  task?.["omnigent.ai:sourceFields"]?.[field]?.label ??
  (
    {
      assignee: "Assignee",
      field: "Fields",
      other: "Other",
      progress: "Status",
      status: "Status",
      description: "Description",
      artifact: "Artifact",
      parent: "Parent",
      title: "Title",
    } as Record<string, string>
  )[field] ??
  t("g6.event.field");

export const activityEventLabel = (kind: string, label?: string, note?: string) => {
  if (label || note) return label ?? note;
  const key = `g6.event.${kind}`;
  const translated = t(key);
  return translated === key ? t("g6.event.other") : translated;
};

export const isBlankDetailValue = (value: string | null | undefined) =>
  !value?.trim() || ["—", "-", "not run", "none", "n/a"].includes(value.trim().toLowerCase());

export const activityHistoryValue = (value: string) =>
  value
    .replace(/\bkit-[\w-]+/gi, t("g6.taskSource"))
    .replace(/@[0-9a-f]{8,}/gi, "")
    .replace(
      /\b[0-9a-f]{16,}\b|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b/gi,
      t("g6.recordedReference"),
    );

/** Elapsed seconds as `Nm`, `Hh Mm` or `Dd Hh`, never below one minute. */
export const boardDuration = (seconds: number) => {
  if (uiLanguage === "zh-CN") return statusDuration(Math.max(60, Math.floor(seconds / 60) * 60));
  const hours = Math.floor(seconds / 3600),
    minutes = Math.max(1, Math.round(seconds / 60)),
    rest = Math.round((seconds % 3600) / 60);
  return hours < 1
    ? `${minutes}m`
    : hours >= 24
      ? `${Math.floor(hours / 24)}d ${hours % 24}h`
      : `${hours}h${rest ? ` ${rest}m` : ""}`;
};

const localDay = (date: Date) =>
  `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
const shiftedDay = (now: number, days: number) => {
  const date = new Date(now);
  date.setDate(date.getDate() + days);
  return localDay(date);
};

/** A moment as the board stamps it: the time today, else yesterday, tomorrow, MM-DD or, past 300 days, the full date. */
export function boardMoment(at: number, timeOnly = false) {
  const now = Date.now(),
    key = localDay(new Date(at)),
    time = formatDate(at, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  if (timeOnly || key === shiftedDay(now, 0)) return time;
  const prefix =
    key === shiftedDay(now, -1)
      ? t("routes.yesterday")
      : key === shiftedDay(now, 1)
        ? t("routes.tomorrow")
        : now - at > 300 * 86_400_000
          ? key
          : key.slice(5);
  return `${prefix} ${time}`;
}
