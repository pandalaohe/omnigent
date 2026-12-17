import { StatusBlock, StatusDetails } from "@/components/StatusBlock";
import { statusText as text } from "@/lib/statusFormat";
import { useEffect } from "react";
import { useLocation, useNavigate, useParams, useSearchParams } from "@/lib/routing";

import { Spinner } from "@/components/ui/spinner";
import { usageBoardAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { UsageBoardPage } from "./UsageBoardPage";
import { UsageCostPage } from "./UsageCostPage";
import { UsageIssuesPage } from "./UsageIssuesPage";
import { UsageProjectDays } from "./UsageProjectDays";
import { t } from "./usageText";

export const USAGE_BOARD_SETTINGS_PATH = "/usage/board?settings=1";

function UsageBoardLegacyRedirect({
  accountId,
  fromSubpage,
  poolView,
}: {
  accountId?: string;
  fromSubpage?: boolean;
  poolView?: "settings" | "models" | "issues";
}) {
  const { pathname, search, hash } = useLocation();
  const navigate = useNavigate();
  useEffect(() => {
    if (accountId !== undefined) {
      const query = new URLSearchParams(search);
      query.delete("account");
      query.delete("view");
      query.delete("settings");
      query.set("pool", accountId);
      if (poolView) query.set("poolView", poolView);
      navigate(
        {
          pathname: poolView
            ? pathname.replace(/\/[^/]+\/[^/]+\/?$/, "")
            : fromSubpage
              ? pathname.replace(/\/[^/]+\/?$/, "")
              : pathname,
          search: query.toString(),
          hash,
        },
        { replace: true },
      );
    } else {
      navigate(
        { pathname: pathname.replace(/\/cost\/?$/, "/analysis"), search, hash },
        {
          replace: true,
          state: { keepLegacyQuery: true },
        },
      );
    }
  }, [accountId, fromSubpage, hash, navigate, pathname, poolView, search]);
  return null;
}

export function UsageBoardRoute({
  view = "board",
}: {
  view?: "board" | "account" | "account_settings" | "models" | "cost" | "issues";
}) {
  const info = useServerInfo();
  const { pathname } = useLocation();
  const { accountId } = useParams();
  const [search] = useSearchParams();
  if (info === "loading") {
    return (
      <div className="flex items-center justify-center py-16">
        <Spinner className="size-5 text-muted-foreground" aria-label="Loading" />
      </div>
    );
  }
  if (!usageBoardAvailable(info)) {
    return (
      <div className="mx-auto w-full max-w-[720px] px-4 py-10 text-sm">
        <h1 className="mb-2 text-lg font-semibold">{t("serverOffTitle")}</h1>
        <StatusBlock
          state="info"
          title={t("boardTitle")}
          metrics={[
            [text("Service", "服务状态"), text("Disabled", "未启用")],
            [text("Managed in", "设置位置"), text("Server settings", "服务器配置")],
          ]}
        >
          <StatusDetails>{"usage.enabled: false"}</StatusDetails>
        </StatusBlock>
      </div>
    );
  }
  if (view === "account" && accountId !== undefined) {
    return <UsageBoardLegacyRedirect accountId={accountId} fromSubpage />;
  }
  if (view === "cost" && /\/cost\/?$/.test(pathname)) return <UsageBoardLegacyRedirect />;
  const selected = search.get("account");
  if (view === "board" && selected && !search.has("pool")) {
    return <UsageBoardLegacyRedirect accountId={selected} />;
  }
  if (accountId && (view === "account_settings" || view === "models" || view === "issues")) {
    return (
      <UsageBoardLegacyRedirect
        accountId={accountId}
        poolView={view === "account_settings" ? "settings" : view}
      />
    );
  }
  if (view === "cost") {
    const analysisView = search.get("view");
    if (analysisView === "projects") return <UsageProjectDays />;
    return <UsageCostPage requestsOnly={analysisView === "requests"} />;
  }
  if (view === "issues") return <UsageIssuesPage />;
  return <UsageBoardPage />;
}
