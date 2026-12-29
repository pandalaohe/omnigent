import { useEffect, useId, useRef, useState } from "react";
import {
  AlertTriangleIcon,
  CheckCircle2Icon,
  FileTextIcon,
  PlugIcon,
  PlusIcon,
  Settings2Icon,
} from "lucide-react";
import { McpServiceForm } from "@/components/McpServiceForm";
import { SettingsPager } from "@/components/SettingsPager";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import {
  useAdminMcpServices,
  useAllMemberMcpServices,
  useMcpRegistryCatalog,
  useMcpRegistryPage,
  useRegistrySignIn,
} from "@/hooks/useMcpRegistry";
import { useSettingsPageCursor } from "@/hooks/useSettingsPageCursor";
import { useViewerId } from "@/hooks/useViewerId";
import { withBasePath } from "@/lib/basePath";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isSingleUserMode } from "@/lib/capabilities";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { interfaceText } from "@/lib/interfaceText";
import { registryRequest, type RegistryService } from "@/lib/mcpRegistry";
import {
  deleteAdminMcpService,
  setAdminMcpServiceDefault,
  takeoverAdminMcpService,
  testAdminMcpService,
  type AdminMcpCapabilities,
  type AdminMcpService,
} from "@/lib/mcpRegistryAdmin";
import { uiLanguage } from "@/lib/uiLanguage";
import { cn } from "@/lib/utils";
import { MCP_SERVICES_ENTRY } from "@/pages/settings/search/catalog/mcp";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import {
  SettingsDataRegion,
  settingsRowOverlayProps,
} from "@/pages/settings/search/settingsOwnership";

const MCP_PAGE_CURSOR_PARAM = "mcp_page_after";

const DEFAULT_CAPABILITIES: AdminMcpCapabilities = {
  cipher_configured: false,
  cipher_backend: null,
  oauth_state_secret_configured: false,
  public_url_configured: false,
  max_services: 40,
};

export function McpRegistryConnections() {
  const viewerId = useViewerId();
  const scope = JSON.stringify([
    getOmnigentServerIdentity(),
    getOmnigentHostGeneration(),
    viewerId,
  ]);
  return <McpRegistryConnectionsPage key={scope} scope={scope} enabled={viewerId !== null} />;
}

function McpRegistryConnectionsPage({ scope, enabled }: { scope: string; enabled: boolean }) {
  const isAdmin = useIsAdmin();
  const serverInfo = useServerInfo();
  const canManage = isAdmin || isSingleUserMode(serverInfo);

  const [callback] = useState(() => {
    const params = new URLSearchParams(window.location.search);
    const outcomes = [...params].filter(
      ([key, status]) => key.startsWith("mcp-") && (status === "connected" || status === "error"),
    );
    return { outcomes, cursors: params.getAll(MCP_PAGE_CURSOR_PARAM) };
  });
  const { cursor, cursors, page, next, previous } = useSettingsPageCursor(
    callback.outcomes.length &&
      callback.cursors.every((value) => value.length > 0 && value.length <= 64)
      ? callback.cursors
      : [],
  );
  useEffect(() => {
    // Let the resolved viewer restore the page before removing the one-time callback.
    if (!enabled || !callback.outcomes.length) return;
    const url = new URL(window.location.href);
    for (const [key, status] of callback.outcomes) url.searchParams.delete(key, status);
    url.searchParams.delete(MCP_PAGE_CURSOR_PARAM);
    if (url.href !== window.location.href) {
      window.history.replaceState(window.history.state, "", url);
    }
  }, [callback, enabled]);
  const returnParams = new URLSearchParams();
  for (const after of cursors) returnParams.append(MCP_PAGE_CURSOR_PARAM, after);
  const returnTo = window.location.pathname + (cursors.length ? `?${returnParams}` : "");
  const { data, error, isPending, isFetching, refetch } = useMcpRegistryPage(
    scope,
    enabled && !canManage,
    cursor,
  );
  const adminMemberQuery = useAllMemberMcpServices(scope, enabled && canManage);
  const adminQuery = useAdminMcpServices(scope, enabled && canManage);
  const adminServices = adminQuery.data?.services ?? [];
  const capabilities = adminQuery.data?.capabilities ?? DEFAULT_CAPABILITIES;

  const formSessionRef = useRef(0);
  const [formState, setFormState] = useState<{
    mode: "add" | "edit";
    service: AdminMcpService | null;
  } | null>(null);
  const updateFormState = (
    nextFormState: { mode: "add" | "edit"; service: AdminMcpService | null } | null,
  ) => {
    formSessionRef.current += 1;
    setFormState(nextFormState);
  };
  const [removingService, setRemovingService] = useState<AdminMcpService | null>(null);
  const [removeBusy, setRemoveBusy] = useState(false);
  const [removeError, setRemoveError] = useState<string | null>(null);
  const [banner, setBanner] = useState<string | null>(null);
  const [adminError, setAdminError] = useState<string | null>(null);

  const memberServices = canManage ? (adminMemberQuery.data ?? []) : (data?.data ?? []);
  const memberById = new Map<string, RegistryService>(
    memberServices.map((entry) => [entry.id, entry]),
  );
  const adminById = new Map<string, AdminMcpService>(
    adminServices.map((entry) => [entry.id, entry]),
  );
  const usingAdminInventory = canManage && adminQuery.data !== undefined;
  const displayedServices: RegistryService[] = usingAdminInventory
    ? adminServices.map((admin) => {
        const member = memberById.get(admin.id);
        if (member) {
          return {
            ...member,
            title: admin.title,
            description: admin.description,
            tools: admin.tools,
            tool_mode: admin.tool_mode,
            default: admin.default,
            source: admin.source,
            status: admin.status === "unavailable" ? "unavailable" : member.status,
          };
        }
        const serverManaged = admin.auth === "env" || admin.auth === "api_key";
        return {
          id: admin.id,
          title: admin.title,
          description: admin.description,
          auth: admin.auth,
          source: admin.source,
          connected: false,
          status:
            admin.status === "unavailable"
              ? "unavailable"
              : serverManaged
                ? "configured"
                : undefined,
          tools: admin.tools,
          tool_mode: admin.tool_mode,
          default: admin.default,
          connect_provider: null,
        };
      })
    : memberServices;
  const nextCursor = usingAdminInventory || canManage ? null : data?.next_cursor;
  const memberLoadError = canManage
    ? (adminMemberQuery.error?.message ?? null)
    : (error?.message ?? null);
  const adminLoadError =
    canManage && adminQuery.error
      ? adminQuery.error.message || interfaceText("mcpAdminLoadFailed")
      : null;
  const loadErrorMessages = Array.from(
    new Set([memberLoadError, adminLoadError].filter((msg): msg is string => Boolean(msg))),
  );
  const loadingInitial = canManage
    ? (adminMemberQuery.isPending || adminQuery.isPending) && !displayedServices.length
    : isPending;
  useEffect(() => {
    if (page > 0 && !usingAdminInventory && !canManage && data?.data.length === 0 && !isFetching) {
      previous();
    }
  }, [page, usingAdminInventory, canManage, data, isFetching, previous]);
  const callbackFailed = callback.outcomes.some(([, status]) => status === "error");

  async function refreshAll() {
    await Promise.all([
      canManage ? adminMemberQuery.refetch() : refetch(),
      canManage ? adminQuery.refetch() : Promise.resolve(),
    ]);
  }

  async function handleTakeover(serviceId: string) {
    setAdminError(null);
    setBanner(null);
    try {
      const res = await takeoverAdminMcpService(serviceId);
      await refreshAll();
      setBanner(interfaceText("mcpTakeoverDone", { title: res.service.title }));
    } catch (e) {
      setAdminError(e instanceof Error ? e.message : interfaceText("mcpSaveFailed"));
    }
  }

  async function handleConfirmRemove() {
    if (!removingService) return;
    setRemoveBusy(true);
    setRemoveError(null);
    setAdminError(null);
    setBanner(null);
    try {
      const target = removingService;
      const res = await deleteAdminMcpService(target.id);
      setRemovingService(null);
      await refreshAll();
      setBanner(
        res.reverted_to_file
          ? interfaceText("mcpRemovedReverted", { title: target.title })
          : interfaceText("mcpRemovedDone", { title: target.title }),
      );
    } catch (e) {
      setRemoveError(e instanceof Error ? e.message : interfaceText("mcpRemoveFailed"));
    } finally {
      setRemoveBusy(false);
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <h3 className="text-sm font-medium">{MCP_SERVICES_ENTRY.label}</h3>
          <p className="text-sm text-muted-foreground">{MCP_SERVICES_ENTRY.description}</p>
        </div>
        {canManage && (
          <Button
            {...settingsControlProps(MCP_SERVICES_ENTRY, "add")}
            type="button"
            size="sm"
            onClick={() => {
              setBanner(null);
              setAdminError(null);
              updateFormState({ mode: "add", service: null });
            }}
          >
            <PlusIcon className="size-4" />
            {interfaceText("mcpAddService")}
          </Button>
        )}
      </div>

      {canManage && adminQuery.data && !capabilities.cipher_configured && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-md border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs text-amber-800 dark:text-amber-300"
        >
          <AlertTriangleIcon className="mt-0.5 size-4 shrink-0" />
          <span>{interfaceText("mcpCipherRequiredHint")}</span>
        </div>
      )}

      {banner && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-md border border-emerald-500/30 bg-emerald-500/5 px-3 py-2 text-sm text-emerald-800 dark:text-emerald-300"
        >
          <CheckCircle2Icon className="mt-0.5 size-4 shrink-0" />
          <span>{banner}</span>
        </div>
      )}

      {adminError && (
        <p role="alert" className="text-sm text-destructive">
          {adminError}
        </p>
      )}

      {callbackFailed && (
        <p role="alert" className="text-sm text-destructive">
          {interfaceText("mcpOAuthConnectFailed")}
        </p>
      )}
      {loadErrorMessages.length > 0 && (
        <p role="alert" className="text-sm text-destructive">
          {loadErrorMessages.join(" · ")}{" "}
          <Button type="button" variant="outline" size="sm" onClick={() => void refreshAll()}>
            {interfaceText("mcpRetry")}
          </Button>
        </p>
      )}
      <SettingsDataRegion entry={MCP_SERVICES_ENTRY} region="services" className="space-y-4">
        {displayedServices.map((service) => (
          <ServiceConnection
            key={service.id}
            service={service}
            adminService={canManage ? (adminById.get(service.id) ?? null) : null}
            hasMemberRecord={!canManage || memberById.has(service.id)}
            canManage={canManage}
            returnTo={returnTo}
            onChanged={refreshAll}
            onEdit={(svc) => {
              setBanner(null);
              setAdminError(null);
              updateFormState({ mode: "edit", service: svc });
            }}
            onManageHere={(id) => void handleTakeover(id)}
            onRemove={(svc) => {
              setBanner(null);
              setAdminError(null);
              setRemoveError(null);
              setRemovingService(svc);
            }}
          />
        ))}
      </SettingsDataRegion>
      {loadingInitial && <p className="text-sm text-muted-foreground">Loading MCP services…</p>}
      {!loadingInitial && page === 0 && !displayedServices.length && !loadErrorMessages.length && (
        <p className="text-sm text-muted-foreground">
          {canManage
            ? interfaceText("mcpEmptyAdmin")
            : "No managed services are available for your account."}
        </p>
      )}
      <SettingsPager
        label="Managed MCP service pages"
        page={page}
        hasNext={Boolean(nextCursor)}
        busy={isFetching}
        onPrevious={previous}
        onNext={() => next(nextCursor)}
      />

      {formState && (
        <McpServiceForm
          key={`${formState.mode}:${formState.service?.id ?? "new"}:${formState.service?.revision ?? ""}`}
          onReload={async () => {
            const session = formSessionRef.current;
            const targetId = formState.service?.id;
            const result = await adminQuery.refetch();
            if (formSessionRef.current !== session) return;
            const fresh = result.data?.services.find((item) => item.id === targetId);
            if (result.isError || !fresh) throw new Error(interfaceText("mcpAdminLoadFailed"));
            setFormState((current) => {
              if (
                formSessionRef.current !== session ||
                current?.mode !== "edit" ||
                current.service?.id !== targetId
              ) {
                return current;
              }
              return { mode: "edit", service: fresh };
            });
          }}
          open
          mode={formState.mode}
          initial={formState.service}
          oauthConnected={Boolean(
            formState.service && memberById.get(formState.service.id)?.connected,
          )}
          capabilities={capabilities}
          onClose={() => updateFormState(null)}
          onSaved={(saved, savedMode) => {
            updateFormState(null);
            setBanner(
              savedMode === "add"
                ? interfaceText("mcpAddedBanner", { title: saved.title })
                : interfaceText("mcpUpdatedBanner", { title: saved.title }),
            );
            void refreshAll();
          }}
        />
      )}

      <Dialog
        open={removingService !== null}
        onOpenChange={(isOpen) => {
          if (!isOpen && !removeBusy) {
            setRemovingService(null);
            setRemoveError(null);
          }
        }}
      >
        <DialogContent
          {...settingsRowOverlayProps(MCP_SERVICES_ENTRY, "services", "remove")}
          className="sm:max-w-[440px]"
        >
          <DialogHeader>
            <DialogTitle>
              {interfaceText("mcpRemoveConfirmTitle", { title: removingService?.title ?? "" })}
            </DialogTitle>
            <DialogDescription>
              {removingService?.overrides_file
                ? interfaceText("mcpRemoveRevertBody")
                : interfaceText("mcpRemoveConfirmBody")}
            </DialogDescription>
          </DialogHeader>
          {removeError && (
            <p
              role="alert"
              className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-xs text-destructive"
            >
              {removeError}
            </p>
          )}
          <DialogFooter>
            <Button
              data-settings-row-action="cancel"
              type="button"
              variant="ghost"
              disabled={removeBusy}
              onClick={() => {
                setRemovingService(null);
                setRemoveError(null);
              }}
            >
              {interfaceText("mcpCancel")}
            </Button>
            <Button
              data-settings-row-action="remove"
              type="button"
              variant="destructive"
              disabled={removeBusy}
              onClick={() => void handleConfirmRemove()}
            >
              {interfaceText("mcpRemoveConfirmAction")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function ServiceConnection({
  service,
  adminService,
  hasMemberRecord,
  canManage,
  returnTo,
  onChanged,
  onEdit,
  onManageHere,
  onRemove,
}: {
  service: RegistryService;
  adminService: AdminMcpService | null;
  hasMemberRecord: boolean;
  canManage: boolean;
  returnTo: string;
  onChanged: () => Promise<void>;
  onEdit: (svc: AdminMcpService) => void;
  onManageHere: (serviceId: string) => void;
  onRemove: (svc: AdminMcpService) => void;
}) {
  const [token, setToken] = useState("");
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const serviceTitleId = useId();

  const serverManaged = service.auth === "env" || service.auth === "api_key";
  const adminAvailable = adminService?.status === "available";
  const canTestSavedService = hasMemberRecord && service.connected;
  const source = adminService?.source ?? service.source;
  const oauthStatus =
    service.auth === "oauth" && hasMemberRecord ? service.oauth_status : undefined;
  const oauthStatusText = oauthStatus
    ? interfaceText(
        (
          {
            active: "mcpOAuthAccountActive",
            non_refreshable: "mcpOAuthAccountNonRefreshable",
            refresh_due: "mcpOAuthAccountRefreshDue",
            reconnect: "mcpOAuthAccountReconnect",
            unknown: "mcpOAuthAccountUnknown",
          } as const
        )[oauthStatus],
      )
    : service.auth === "oauth" && hasMemberRecord
      ? interfaceText(
          service.connected ? "mcpOAuthAccountConnected" : "mcpOAuthAccountNotConnected",
        )
      : null;
  const reconnect = service.connected || oauthStatus === "reconnect";
  const expiry = service.expires_at == null ? null : new Date(service.expires_at * 1000);
  const expiryText =
    expiry && Number.isFinite(expiry.getTime()) ? expiry.toLocaleString(uiLanguage) : null;
  const renewable = oauthStatus === "active" || oauthStatus === "refresh_due";

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await action();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Request failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-2 rounded-md border border-border p-3">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-1.5">
            <p id={serviceTitleId} className="text-sm font-medium">
              {service.title}
            </p>
            {canManage && source === "file" && (
              <span
                title={interfaceText("mcpSourceFileTooltip")}
                className="inline-flex items-center gap-1 rounded-full border border-border px-2 py-0.5 text-[11px] text-muted-foreground"
              >
                <FileTextIcon className="size-3" />
                {interfaceText("mcpSourceFile")}
              </span>
            )}
            {canManage && source === "settings" && (
              <span
                title={
                  adminService?.overrides_file
                    ? interfaceText("mcpSourceManagedOverrideTooltip")
                    : interfaceText("mcpSourceManagedTooltip")
                }
                className="inline-flex items-center gap-1 rounded-full bg-blue-500/10 px-2 py-0.5 text-[11px] text-blue-700 dark:text-blue-400"
              >
                <Settings2Icon className="size-3" />
                {interfaceText("mcpSourceManaged")}
              </span>
            )}
            {canManage && source === "file" && service.default && (
              <span className="inline-flex items-center rounded-full bg-secondary px-2 py-0.5 text-[11px] text-secondary-foreground">
                {interfaceText("mcpOnForNewSessions")}
              </span>
            )}
          </div>
          {service.description && (
            <p className="text-sm text-muted-foreground">{service.description}</p>
          )}
        </div>
        {canManage && adminAvailable && service.auth === "oauth" ? (
          <span className="shrink-0 text-xs text-muted-foreground">
            {interfaceText("mcpOAuthServiceConfigured")}
          </span>
        ) : canManage && adminService ? (
          <span
            title={
              adminService.status === "available"
                ? service.tool_mode === "automatic"
                  ? interfaceText("mcpAutoSummary")
                  : interfaceText("mcpStatusWorkingTooltip", { count: service.tools.length })
                : (adminService.status_reason ?? interfaceText("mcpStatusUnavailable"))
            }
            aria-label={
              adminService.status === "available"
                ? interfaceText("mcpStatusWorking")
                : interfaceText("mcpStatusUnavailable")
            }
            className={cn(
              "inline-flex shrink-0 items-center justify-center rounded-md p-1",
              adminService.status === "available"
                ? "text-emerald-600 dark:text-emerald-400"
                : "text-amber-600 dark:text-amber-400",
            )}
          >
            {adminService.status === "available" ? (
              <CheckCircle2Icon className="size-4" />
            ) : (
              <AlertTriangleIcon className="size-4" />
            )}
          </span>
        ) : oauthStatus ? null : (
          <span className="shrink-0 text-xs text-muted-foreground">
            {serverManaged
              ? service.connected && service.status !== "unavailable"
                ? "Configured by server"
                : "Unavailable"
              : service.connected
                ? "Connected"
                : "Not connected"}
          </span>
        )}
      </div>
      {oauthStatusText && (
        <div className="space-y-1 text-xs text-muted-foreground">
          <div className="flex flex-wrap items-baseline gap-x-3">
            <p
              className={cn(
                (oauthStatus === "reconnect" || oauthStatus === "non_refreshable") &&
                  "font-medium text-amber-700 dark:text-amber-400",
              )}
            >
              {oauthStatusText}
            </p>
            {(renewable || expiryText) && (
              <details className="min-w-0">
                <summary
                  data-settings-row-action="tokenDetails"
                  className="cursor-pointer py-1 font-medium text-foreground"
                >
                  {interfaceText("mcpOAuthTokenDetails")}
                </summary>
                {expiryText && (
                  <p>{interfaceText("mcpOAuthAccountExpires", { time: expiryText })}</p>
                )}
                {renewable && <p>{interfaceText("mcpOAuthRenewalHint")}</p>}
              </details>
            )}
          </div>
          {oauthStatus === "non_refreshable" && (
            <p>
              {interfaceText(
                canManage && adminService?.source === "settings" && adminService.editable
                  ? "mcpOAuthRenewalAdmin"
                  : "mcpOAuthRenewalMember",
              )}
            </p>
          )}
        </div>
      )}
      <p className="text-xs text-muted-foreground">
        {service.tool_mode === "automatic"
          ? interfaceText("mcpAutoSummary")
          : service.tools.length > 0
            ? interfaceText("mcpEnabledTools", { tools: service.tools.join(", ") })
            : interfaceText("mcpNoToolsYet")}
      </p>
      <div className="flex flex-wrap gap-2">
        {hasMemberRecord &&
          service.auth === "bearer" &&
          (service.connected ? (
            <Button
              data-settings-row-action="updateToken"
              size="sm"
              variant="outline"
              disabled={busy}
              onClick={() => setEditing(!editing)}
            >
              Update token
            </Button>
          ) : (
            <Button
              data-settings-row-action="connect"
              size="sm"
              variant="outline"
              disabled={busy}
              onClick={() => setEditing(!editing)}
            >
              Connect
            </Button>
          ))}
        {hasMemberRecord && service.auth === "oauth" && service.connect_provider !== null && (
          <Button asChild size="sm" variant="outline" disabled={busy}>
            <a
              data-settings-row-action={reconnect ? "reconnect" : "connect"}
              aria-disabled={busy || undefined}
              href={
                busy
                  ? undefined
                  : withBasePath(
                      `/v1/connections/${encodeURIComponent(service.connect_provider)}/connect?return_to=${encodeURIComponent(returnTo)}`,
                    )
              }
            >
              {interfaceText(reconnect ? "mcpOAuthReconnect" : "mcpOAuthConnect")}
            </a>
          </Button>
        )}
        {hasMemberRecord && (service.auth === "github" || service.auth === "databricks") && (
          <p className="text-sm text-muted-foreground">
            Uses your shared {service.auth === "github" ? "GitHub" : "Databricks"} connection.{" "}
            <a
              className="underline"
              data-settings-row-action="manageAccount"
              href={withBasePath("/settings/integrations")}
            >
              Manage account in Sandbox Integrations
            </a>
          </p>
        )}
        {(canTestSavedService ||
          (canManage && adminService && adminAvailable && service.auth !== "oauth")) && (
          <Button
            data-settings-row-action="test"
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={() =>
              void run(async () => {
                // The member test only lists tools already enabled for agents.
                const useAdminTest =
                  canManage &&
                  adminService !== null &&
                  (service.auth === "oauth" || !canTestSavedService);
                const result = useAdminTest
                  ? await testAdminMcpService({ id: adminService.id })
                  : await registryRequest<{ tools: string[] }>(`/${service.id}/test`, {
                      method: "POST",
                    });
                const message = useAdminTest
                  ? result.tools.length > 0
                    ? "mcpRowTestPassed"
                    : "mcpTestPassedNoTools"
                  : "mcpRowTestEnabled";
                setNotice(
                  interfaceText(message, {
                    tools: result.tools.join(", ") || interfaceText("mcpRowTestNoTools"),
                  }),
                );
              })
            }
          >
            {interfaceText("mcpTestConnection")}
          </Button>
        )}
        {hasMemberRecord &&
          (service.connected || oauthStatus === "reconnect") &&
          (service.auth === "bearer" || service.auth === "oauth") && (
            <Button
              data-settings-row-action="disconnect"
              size="sm"
              variant="ghost"
              disabled={busy}
              onClick={() =>
                void run(async () => {
                  await registryRequest(`/${service.id}/connection`, { method: "DELETE" });
                  setToken("");
                  setEditing(false);
                  await onChanged();
                })
              }
            >
              {service.auth === "oauth" ? interfaceText("eventDisconnect") : "Disconnect"}
            </Button>
          )}
        {canManage && adminService?.source === "file" && (
          <Button
            data-settings-row-action="manageHere"
            size="sm"
            variant="outline"
            disabled={busy}
            onClick={() => onManageHere(adminService.id)}
          >
            {interfaceText("mcpManageHere")}
          </Button>
        )}
        {canManage && adminService?.source === "settings" && (
          <>
            <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-border/70 px-2 py-1 text-xs text-muted-foreground">
              <Switch
                data-settings-row-action="toggleDefault"
                aria-label={interfaceText("mcpDefaultForNewSessions")}
                aria-describedby={serviceTitleId}
                checked={adminService.default}
                disabled={busy}
                onCheckedChange={(checked) =>
                  void run(async () => {
                    await setAdminMcpServiceDefault(adminService.id, checked);
                    await onChanged();
                  })
                }
              />
              <span>{interfaceText("mcpDefaultForNewSessions")}</span>
            </label>
            <Button
              data-settings-row-action="edit"
              size="sm"
              variant="outline"
              disabled={busy}
              onClick={() => onEdit(adminService)}
            >
              {interfaceText("mcpEdit")}
            </Button>
            <Button
              data-settings-row-action="remove"
              size="sm"
              variant="ghost"
              className="text-destructive"
              disabled={busy}
              onClick={() => onRemove(adminService)}
            >
              {interfaceText("mcpRemove")}
            </Button>
          </>
        )}
      </div>
      {editing && (
        <form
          className="flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void run(async () => {
              await registryRequest(`/${service.id}/connection`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ token }),
              });
              setToken("");
              setEditing(false);
              await onChanged();
            });
          }}
        >
          <Input
            data-settings-row-field="token"
            type="password"
            aria-label={`Token for ${service.title}`}
            autoComplete="off"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            placeholder="Personal access token"
          />
          <Button
            data-settings-row-action="saveToken"
            size="sm"
            disabled={busy || !token.trim()}
            type="submit"
          >
            Save token
          </Button>
        </form>
      )}
      {notice && (
        <p role="status" className="text-sm">
          {notice}
        </p>
      )}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}

export function McpRegistryPicker({
  attached,
  reservedNames,
  onToggle,
  busy,
  onAuthorizingChange,
  catalog,
}: {
  attached: string[];
  reservedNames?: string[];
  onToggle: (id: string, enabled: boolean) => void;
  busy: boolean;
  onAuthorizingChange?: (pending: boolean) => void;
  catalog?: ReturnType<typeof useMcpRegistryCatalog>;
}) {
  const ownCatalog = useMcpRegistryCatalog(!catalog);
  const { services, error, loading, refresh } = catalog ?? ownCatalog;
  const { signIn, authorizing, error: connectionError, clearError } = useRegistrySignIn(refresh);
  const [workspaceService, setWorkspaceService] = useState<string | null>(null);
  const [workspace, setWorkspace] = useState("");
  useEffect(() => {
    onAuthorizingChange?.(authorizing !== null);
  }, [authorizing, onAuthorizingChange]);
  useEffect(() => () => onAuthorizingChange?.(false), [onAuthorizingChange]);

  async function enable(service: RegistryService, workspaceUrl?: string) {
    clearError();
    if (service.status === "unavailable") return;
    if (service.connected) {
      onToggle(service.id, true);
      return;
    }
    if (service.auth === "env" || service.auth === "api_key") return;
    if (service.auth === "databricks" && !workspaceUrl) {
      setWorkspaceService(service.id);
      return;
    }
    if (!(await signIn(service, workspaceUrl))) return;
    setWorkspaceService(null);
    if (!attached.includes(service.id)) onToggle(service.id, true);
  }

  const missingServices = attached.filter((id) => !services.some((s) => s.id === id));
  return (
    <div className="flex min-h-0 flex-col">
      {error && (
        <div className="px-3 py-2 text-xs">
          <p role="alert" className="text-destructive">
            {error}
          </p>
          <Button size="sm" variant="link" onClick={() => void refresh()}>
            Retry loading MCP services
          </Button>
        </div>
      )}
      {loading && <p className="px-3 py-2 text-xs text-muted-foreground">Loading MCP services…</p>}
      {!loading && !error && !services.length && (
        <p className="px-3 py-2 text-xs text-muted-foreground">
          No managed services are available for your account.
        </p>
      )}
      <ul className="min-h-0 overflow-y-auto py-1 empty:hidden">
        {services.map((service) => {
          const configuredByServer = service.auth === "env" || service.auth === "api_key";
          const unavailable =
            service.status === "unavailable" || (configuredByServer && !service.connected);
          const selected = attached.includes(service.id);
          const tokenNeeded = service.auth === "bearer" && !service.connected;
          const conflict = reservedNames?.includes(service.id);
          return (
            <li key={service.id} className="px-3 py-1.5">
              <label className="flex items-center gap-3" title={service.description}>
                <span className="flex min-w-0 flex-1 items-center gap-2">
                  <PlugIcon className="size-4 shrink-0 text-muted-foreground" />
                  <span className="min-w-0">
                    <span className="block truncate text-sm text-foreground">{service.title}</span>
                    <span
                      className={cn(
                        "block text-xs",
                        selected &&
                          !service.connected &&
                          !configuredByServer &&
                          authorizing !== service.id &&
                          !conflict &&
                          !unavailable
                          ? "text-amber-600 dark:text-amber-500"
                          : "text-muted-foreground",
                      )}
                    >
                      {conflict
                        ? "A custom server already uses this name"
                        : unavailable
                          ? "Unavailable"
                          : configuredByServer
                            ? "Configured by server"
                            : authorizing === service.id
                              ? "Authorizing…"
                              : service.connected
                                ? "Connected"
                                : tokenNeeded
                                  ? "Connect your account in settings"
                                  : "Needs sign-in"}
                    </span>
                  </span>
                </span>
                <Switch
                  aria-label={service.title}
                  checked={selected}
                  disabled={
                    busy ||
                    authorizing !== null ||
                    conflict ||
                    ((unavailable || tokenNeeded) && !selected)
                  }
                  onCheckedChange={(next) =>
                    next ? void enable(service) : onToggle(service.id, false)
                  }
                />
              </label>
              {selected &&
                !service.connected &&
                !tokenNeeded &&
                !configuredByServer &&
                !unavailable && (
                  <Button
                    size="sm"
                    variant="link"
                    disabled={busy || authorizing !== null}
                    onClick={() => void enable(service)}
                  >
                    Reconnect
                  </Button>
                )}
              {service.auth === "databricks" && !unavailable && workspaceService === service.id && (
                <div className="mt-3 space-y-2">
                  <Input
                    aria-label="Databricks workspace URL"
                    placeholder="https://your-workspace.cloud.databricks.com"
                    value={workspace}
                    onChange={(e) => setWorkspace(e.target.value)}
                    disabled={busy || authorizing !== null}
                  />
                  <Button
                    size="sm"
                    disabled={busy || authorizing !== null || !workspace.trim()}
                    onClick={() => void enable(service, workspace.trim())}
                  >
                    Connect workspace
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={authorizing !== null}
                    onClick={() => setWorkspaceService(null)}
                  >
                    Cancel
                  </Button>
                </div>
              )}
              {connectionError?.id === service.id && (
                <p role="alert" className="mt-2 text-sm text-destructive">
                  {connectionError.message}
                </p>
              )}
            </li>
          );
        })}
        {!loading &&
          missingServices.map((id) => (
            <li key={id} className="px-3 py-1.5">
              <label className="flex items-center justify-between gap-3 text-sm">
                <span className="min-w-0">
                  <span className="block truncate">{id}</span>
                  <span className="block text-xs text-muted-foreground">
                    {error ? "Could not load service" : "No longer available"} · turn off to remove
                  </span>
                </span>
                <Switch
                  aria-label={id}
                  checked
                  disabled={busy || authorizing !== null}
                  onCheckedChange={() => onToggle(id, false)}
                />
              </label>
            </li>
          ))}
      </ul>
      <a
        className="shrink-0 border-t border-border px-3 py-2.5 text-xs text-muted-foreground hover:text-foreground hover:underline"
        href={withBasePath("/settings/mcp")}
        target="_blank"
        rel="noopener noreferrer"
      >
        Manage MCP accounts
      </a>
    </div>
  );
}
