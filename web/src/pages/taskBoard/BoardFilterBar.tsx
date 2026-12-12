import { useRef, type ReactNode } from "react";
import { Combobox, COMBOBOX_OPTION_THRESHOLD } from "@/components/ui/combobox";
import { useLocation, useNavigate } from "@/lib/routing";
import { useBoardKeyboard } from "./boardKeyboard";
import { boardTabEntryKey } from "./taskBoardLayers";
import { t } from "./taskBoardText";

export const boardFilterFields = [
  "project",
  "group",
  "parent",
  "state",
  "host",
  "agent",
  "window",
  "sort",
] as const;
export type BoardFilterField = (typeof boardFilterFields)[number];
export type BoardFilters = Partial<Record<BoardFilterField, string>>;
export type BoardFilterOptions = Partial<
  Record<BoardFilterField, { value: string; label: string }[]>
>;
export interface SavedBoardFilter {
  id: string;
  name: string;
  filters: BoardFilters;
}
const EMPTY_SAVED_FILTERS: SavedBoardFilter[] = [];

export function readBoardFilters(params: URLSearchParams): BoardFilters {
  const hasProject = Boolean(params.get("project"));
  return Object.fromEntries(
    boardFilterFields.flatMap((key) => {
      if (key === "group" && hasProject && params.has("group")) {
        return [["group", params.get("group") ?? ""]];
      }
      const value = params.get(key);
      return value ? [[key, value]] : [];
    }),
  );
}

export function writeBoardFilters(params: URLSearchParams, filters: BoardFilters) {
  const next = new URLSearchParams(params);
  for (const key of boardFilterFields) {
    const value = filters[key];
    if (key === "group" && value === "" && filters.project) {
      next.set(key, "");
    } else if (value) {
      next.set(key, value);
    } else {
      next.delete(key);
    }
  }
  return next;
}

export function useBoardFilters(savedFilters?: Map<string, BoardFilters>) {
  const location = useLocation();
  const navigate = useNavigate();
  const params = new URLSearchParams(location.search);
  const localFilters = useRef(new Map<string, BoardFilters>());
  const memory = savedFilters ?? localFilters.current;
  const tabKey = boardTabEntryKey(location);
  const filters = memory.get(tabKey) ?? readBoardFilters(params);
  return {
    filters,
    search: writeBoardFilters(params, filters).toString(),
    onFilterChange: (nextFilters: BoardFilters) => {
      memory.set(tabKey, nextFilters);
      if (memory.size > 100) memory.delete(memory.keys().next().value!);
      navigate(
        {
          pathname: location.pathname,
          hash: location.hash,
          search: writeBoardFilters(params, nextFilters).toString(),
        },
        { replace: true, state: { ...location.state, taskBoardTabKey: tabKey } },
      );
    },
  };
}

export function BoardFilterBar({
  filters,
  onFilterChange,
  options,
  savedFilters = EMPTY_SAVED_FILTERS,
  extra,
}: Pick<ReturnType<typeof useBoardFilters>, "filters" | "onFilterChange"> & {
  options: BoardFilterOptions;
  savedFilters?: SavedBoardFilter[];
  extra?: ReactNode;
}) {
  const bar = useRef<HTMLDivElement>(null);
  useBoardKeyboard({ "/": () => bar.current?.querySelector<HTMLElement>("select,input")?.focus() });
  return (
    <div ref={bar} role="group" aria-label={t("filter.title")} className="tb-filter-bar">
      {boardFilterFields.map((field) => {
        const choices = options[field];
        if (!choices) return null;
        const value = filters[field] ?? "";
        const label = t(`filter.${field}`);
        const clearLabel = t(field === "sort" ? "filter.defaultSort" : "filter.all");
        const change = (next: string) => onFilterChange({ ...filters, [field]: next || undefined });
        const available =
          value && !choices.some((choice) => choice.value === value)
            ? [{ value, label: value }, ...choices]
            : choices;
        if (choices.length > COMBOBOX_OPTION_THRESHOLD) {
          return (
            <div key={field} className="tb-filter-control">
              <span>{label}</span>
              <Combobox
                mode="select"
                aria-label={label}
                value={value}
                options={[
                  { key: "", label: clearLabel },
                  ...available.map((choice) => ({ key: choice.value, label: choice.label })),
                ]}
                onValueChange={change}
                className="w-32"
              />
            </div>
          );
        }
        return (
          <label key={field} className="tb-filter-control">
            {label}
            <select value={value} onChange={(event) => change(event.target.value)}>
              <option value="">{clearLabel}</option>
              {available.map((choice) => (
                <option key={choice.value} value={choice.value}>
                  {choice.label}
                </option>
              ))}
            </select>
          </label>
        );
      })}
      {savedFilters.length > 0 && (
        <label className="tb-filter-control">
          {t("filter.saved")}
          <select
            value=""
            onChange={(event) => {
              const saved = savedFilters.find((entry) => entry.id === event.target.value);
              if (saved) onFilterChange(saved.filters);
            }}
          >
            <option value="">{t("filter.chooseSaved")}</option>
            {savedFilters.map((entry) => (
              <option key={entry.id} value={entry.id}>
                {entry.name}
              </option>
            ))}
          </select>
        </label>
      )}
      {extra}
    </div>
  );
}
