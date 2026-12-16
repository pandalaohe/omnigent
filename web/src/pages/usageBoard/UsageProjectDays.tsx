import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { useProjects } from "@/hooks/useConversations";
import { UsageBoardFrame } from "./UsageBoardFrame";
import { AnalysisSection } from "./UsageAnalysisPanel";
import { usageJson } from "./usagePriceSourceData";
import { t, usageLocaleCode } from "./usageText";

interface ProjectDay {
  day: string;
  project_id: string;
  total_tokens: number;
  cost_usd: number;
  sessions: number;
}

interface ProjectDaysResult {
  days: ProjectDay[];
  truncated: boolean;
}

const ROWS_PER_PAGE = 25;
const DAY_MS = 86_400_000;

export function UsageProjectDays() {
  const [end, setEnd] = useState(() => new Date().toISOString().slice(0, 10));
  const [days, setDays] = useState(7);
  const [project, setProject] = useState<string | null>(null);
  const [page, setPage] = useState(0);
  const from = new Date(Date.parse(end) - (days - 1) * DAY_MS).toISOString().slice(0, 10);
  const projects = useProjects();
  const ids = new Map(projects.data?.flatMap(({ id, name }) => (id ? [[id, name] as const] : [])));
  const params = new URLSearchParams({ from, to: end });
  if (project !== null) params.set("project", project);
  const query = params.toString();
  const reading = useQuery({
    queryKey: ["usage-project-days", query],
    queryFn: ({ signal }) => usageJson<ProjectDaysResult>(`projects?${query}`, { signal }),
    staleTime: 60_000,
    retry: false,
  });
  const list = reading.data?.days ?? [];
  const pageCount = Math.max(1, Math.ceil(list.length / ROWS_PER_PAGE));
  const currentPage = Math.min(page, pageCount - 1);
  const count = new Intl.NumberFormat(usageLocaleCode());
  const dollars = new Intl.NumberFormat(usageLocaleCode(), { style: "currency", currency: "USD" });

  return (
    <UsageBoardFrame title={t("boardTitle")}>
      <AnalysisSection id="project-days" title={t("projectDailyTitle")}>
        <div className="mb-3 flex flex-wrap items-end gap-3 text-sm">
          <label className="grid gap-1">
            {t("projectDayRange")}
            <select
              className="rounded-md border border-input bg-background px-2 py-1"
              value={days}
              onChange={(event) => {
                setDays(Number(event.target.value));
                setPage(0);
              }}
            >
              <option value={1}>{t("projectDayOne")}</option>
              <option value={7}>{t("projectDaySeven")}</option>
              <option value={30}>{t("projectDayThirty")}</option>
            </select>
          </label>
          <label className="grid gap-1">
            {t("projectEndDay")}
            <input
              type="date"
              className="max-w-full rounded-md border border-input bg-background px-2 py-1"
              max={new Date().toISOString().slice(0, 10)}
              min="2000-01-01"
              value={end}
              onChange={(event) => {
                if (!event.target.value || !event.target.validity.valid) return;
                setEnd(event.target.value);
                setPage(0);
              }}
            />
          </label>
          <label className="grid min-w-0 max-w-full gap-1">
            {t("projectsTab")}
            <select
              className="max-w-full rounded-md border border-input bg-background px-2 py-1"
              value={project === null ? "all" : `id:${project}`}
              onChange={(event) => {
                setProject(event.target.value === "all" ? null : event.target.value.slice(3));
                setPage(0);
              }}
            >
              <option value="all">{t("projectAll")}</option>
              <option value="id:">{t("projectUnassigned")}</option>
              {[...ids].map(([id, name]) => (
                <option key={id} value={`id:${id}`}>
                  {name}
                </option>
              ))}
            </select>
          </label>
        </div>
        <p className="usage-caption">{t("projectDailyBasis")}</p>
        {reading.isPending ? <p role="status">{t("readingUsage")}</p> : null}
        {reading.isError ? <p role="alert">{t("readErrorTitle")}</p> : null}
        {reading.data?.truncated ? <p role="status">{t("projectDailyTruncated")}</p> : null}
        {reading.data && list.length === 0 ? <p>{t("noDailyRecords")}</p> : null}
        {list.length > 0 ? (
          <div className="mt-3 overflow-x-auto">
            <table className="w-full text-start text-sm">
              <thead>
                <tr className="border-b border-border">
                  <th scope="col" className="py-1 text-start">
                    {t("dateLabel")}
                  </th>
                  <th scope="col" className="px-2 text-start">
                    {t("projectsTab")}
                  </th>
                  <th scope="col" className="text-end">
                    {t("overviewTokens")}
                  </th>
                  <th scope="col" className="px-2 text-end">
                    {t("sessionsLabel")}
                  </th>
                  <th scope="col" className="text-end">
                    {t("atApiPrice")}
                  </th>
                </tr>
              </thead>
              <tbody>
                {list
                  .slice(currentPage * ROWS_PER_PAGE, (currentPage + 1) * ROWS_PER_PAGE)
                  .map((row) => (
                    <tr key={`${row.day}/${row.project_id}`} className="border-b border-border">
                      <td className="py-1.5 tabular-nums">{row.day}</td>
                      <td className="px-2 wrap-anywhere">
                        {row.project_id
                          ? (ids.get(row.project_id) ?? t("projectUnavailable"))
                          : t("projectUnassigned")}
                      </td>
                      <td className="text-end tabular-nums">{count.format(row.total_tokens)}</td>
                      <td className="px-2 text-end tabular-nums">{count.format(row.sessions)}</td>
                      <td className="text-end tabular-nums">
                        {row.cost_usd > 0 ? dollars.format(row.cost_usd) : "—"}
                      </td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
        ) : null}
        {pageCount > 1 ? (
          <div className="mt-2 flex items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              disabled={currentPage === 0}
              onClick={() => setPage(currentPage - 1)}
            >
              {t("projectPrevPage")}
            </Button>
            <span className="usage-caption">
              {currentPage + 1} / {pageCount}
            </span>
            <Button
              variant="outline"
              size="sm"
              disabled={currentPage + 1 === pageCount}
              onClick={() => setPage(currentPage + 1)}
            >
              {t("projectNextPage")}
            </Button>
          </div>
        ) : null}
      </AnalysisSection>
    </UsageBoardFrame>
  );
}
