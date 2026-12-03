import { useEffect } from "react";
import { useLocation, useNavigate, useParams, useSearchParams } from "@/lib/routing";

import { Spinner } from "@/components/ui/spinner";
import { usageBoardAvailable } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { UsageAccountSettingsPage } from "./UsageAccountSettingsPage";
import { UsageBoardPage } from "./UsageBoardPage";
import { UsageModelsPage } from "./UsageModelsPage";
import { UsageCostPage } from "./UsageCostPage";
import { UsageIssuesPage } from "./UsageIssuesPage";
import { t } from "./usageText";

export const USAGE_BOARD_SETTINGS_PATH = "/usage/board?settings=1";

function UsageBoardLegacyRedirect({
  accountId,
  fromSubpage,
}: {
  accountId?: string;
  fromSubpage?: boolean;
}) {
  const { pathname, search, hash } = useLocation();
  const navigate = useNavigate();
  useEffect(() => {
    if (accountId !== undefined) {
      const query = new URLSearchParams(search);
      query.delete("account");
      query.delete("view");
      query.set("pool", accountId);
      navigate(
        {
          pathname: fromSubpage ? pathname.replace(/\/[^/]+\/?$/, "") : pathname,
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
  }, [accountId, fromSubpage, hash, navigate, pathname, search]);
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
        <p className="text-muted-foreground">
          {t("serverOffHint", { flag: "usage.enabled: false" })}
        </p>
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
  if (view === "account_settings") return <UsageAccountSettingsPage />;
  if (view === "models") return <UsageModelsPage />;
  if (view === "cost") return <UsageCostPage />;
  if (view === "issues") return <UsageIssuesPage />;
  return <UsageBoardPage />;
}
