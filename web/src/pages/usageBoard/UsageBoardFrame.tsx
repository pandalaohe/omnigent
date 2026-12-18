import { clearUsagePool, useBoardPath, usageBoardTheme } from "./usageBoardLinks";
// Page chrome shared by every Usage route: the title row, the actions on
// its right, the in-module Settings drawer (?settings=1), and the loading / failed / off states.

import { SettingsIcon } from "lucide-react";
import { useState, type ReactNode } from "react";
import { useLocation, Link, useSearchParams } from "@/lib/routing";

import { Button } from "@/components/ui/button";
import { PortalContainerContext } from "@/components/ui/portalContainer";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import { t } from "./usageText";
import { formatAge } from "./usageBoardFormat";
import { analysisLink, analysisPath } from "./usageAnalysisFilters";
import { UsageName } from "./UsageName";
import { UsageSettingsDrawer } from "./UsageSettingsDrawer";
import { useUsageThemeScope } from "./usageThemeScope";
import "./usageBoard.css";

interface UsageBoardFrameProps {
  title: ReactNode;
  /** Where the back control goes; the board itself has none. */
  back?: { to: string; label: string };
  actions?: ReactNode;
  loading?: boolean;
  error?: unknown;
  generatedAt?: number;
  children: ReactNode;
}

function stripSettingsParam(search: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(search);
  next.delete("settings");
  return next;
}

export function UsageBoardFrame({
  title,
  back,
  actions,
  loading = false,
  error,
  generatedAt,
  children,
}: UsageBoardFrameProps) {
  const boardPath = useBoardPath();

  const location = useLocation();
  const [search, setSearch] = useSearchParams();
  const analysis = location.pathname.endsWith(analysisPath);
  const view = search.get("view");
  const active =
    analysis && (view === "projects" || view === "requests")
      ? view
      : analysis
        ? "analysis"
        : "overview";
  const theme = usageBoardTheme(search);
  const themeScope = useUsageThemeScope(theme);
  const [portalContainer, setPortalContainer] = useState<HTMLDivElement | null>(null);
  const settingsOpen = search.get("settings") === "1";
  const overview = boardPath("/usage/board");
  const tabSearch = stripSettingsParam(search);
  const analysisSearch = new URLSearchParams(tabSearch);
  analysisSearch.delete("view");
  const requestsSearch = new URLSearchParams(analysisSearch);
  requestsSearch.set("view", "requests");
  const projectSearch = new URLSearchParams(analysisSearch);
  projectSearch.set("view", "projects");
  const tabLink = (query: URLSearchParams) =>
    boardPath(query.size ? `${analysisPath}?${query}` : analysisPath);

  function setSettingsOpen(open: boolean) {
    const next = clearUsagePool(search);
    if (open) next.set("settings", "1");
    else next.delete("settings");
    setSearch(next, { replace: search.has("pool") });
  }

  return (
    <PortalContainerContext.Provider value={portalContainer}>
      <div
        className={cn(
          "usage-scroll min-h-0 min-w-0 flex-1 overflow-y-auto max-md:overflow-x-hidden max-md:overscroll-x-none",
          theme,
        )}
        data-theme={themeScope.dataTheme}
        style={themeScope.style}
      >
        <div className="usage-surface @container">
          <header className="usage-top">
            <h1>
              {typeof title === "string" ? (
                <UsageName>{title === "Cost" ? t("boardTitle") : title}</UsageName>
              ) : (
                title
              )}
            </h1>
            <nav className="usage-tabs" aria-label={t("usagePages")}>
              <Link to={overview} aria-current={active === "overview" ? "page" : undefined}>
                {t("usageTab")}
              </Link>
              <Link
                to={analysis ? tabLink(analysisSearch) : boardPath(analysisLink(tabSearch))}
                aria-current={active === "analysis" ? "page" : undefined}
              >
                {t("analysisTab")}
              </Link>
              <Link
                to={tabLink(projectSearch)}
                aria-current={active === "projects" ? "page" : undefined}
              >
                {t("projectsTab")}
              </Link>
              <Link
                to={tabLink(requestsSearch)}
                aria-current={active === "requests" ? "page" : undefined}
              >
                {t("requestsTab")}
              </Link>
            </nav>
            {generatedAt != null ? (
              <span className="usage-data-age text-xs text-muted-foreground">
                {Date.now() / 1000 - generatedAt < 60
                  ? t("dataJustNow")
                  : t("dataAgo", { age: formatAge(Math.max(0, Date.now() / 1000 - generatedAt)) })}
              </span>
            ) : null}
            <span className="usage-top-actions">
              {actions}
              <Button
                type="button"
                variant="ghost"
                size="icon"
                aria-label={t("overviewSettings")}
                aria-expanded={settingsOpen}
                data-testid="usage-settings-trigger"
                onClick={() => setSettingsOpen(!settingsOpen)}
              >
                <SettingsIcon className="size-4" aria-hidden="true" />
              </Button>
            </span>
          </header>
          {back ? (
            <Button variant="ghost" size="sm" className="mb-3 max-w-full" asChild>
              <Link to={boardPath(back.to)} title={back.label}>
                <span aria-hidden="true" className="shrink-0">
                  ‹{" "}
                </span>
                <UsageName>{back.label}</UsageName>
              </Link>
            </Button>
          ) : null}
          {error ? <FailedReading error={error} /> : null}
          {loading ? (
            <div className="flex items-center gap-2 py-10 text-sm text-muted-foreground">
              <Spinner className="size-4" />
              {t("readingUsage")}
            </div>
          ) : null}
          {!loading ? children : null}
        </div>
        <div ref={setPortalContainer} />
        <UsageSettingsDrawer open={settingsOpen} onOpenChange={setSettingsOpen} theme={theme} />
      </div>
    </PortalContainerContext.Provider>
  );
}

function FailedReading({ error }: { error: unknown }) {
  const message = error instanceof Error ? error.message : t("readErrorFallback");
  return (
    <div className="mb-3 rounded-[11px] border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm">
      <p className="font-medium text-destructive">{t("readErrorTitle")}</p>
      <p className="text-xs text-muted-foreground">{message}</p>
    </div>
  );
}
