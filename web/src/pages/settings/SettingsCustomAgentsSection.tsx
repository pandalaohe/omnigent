import { interfaceText } from "@/lib/interfaceText";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { TrashIcon } from "lucide-react";
import { useNavigate, useSearchParams } from "@/lib/routing";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { customAgentsSettingsEnabled } from "@/lib/capabilities";
import {
  AGENT_CATALOG_QUERY_KEY,
  AVAILABLE_AGENTS_STALE_MS,
  fetchAgentCatalog,
  useAvailableAgents,
} from "@/hooks/useAvailableAgents";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { AgentBadgeEditor } from "@/components/AgentBadgeEditor";
import { AgentNameTag } from "@/components/AgentNameTag";
import { ComposerAgentIcon } from "@/shell/NewChatDialog";
import {
  AgentDetailPin,
  AgentTeamActions,
  AgentSettingsEditor,
  LegacyAgentDetail,
  saveBadge,
} from "@/components/AgentsSettings";
import { AGENT_SETTINGS_TABLE_PATH, customAgentSettingsPath } from "@/lib/agentSettings";
import { buildAgentBundle } from "@/lib/agentBundle";
import type { AgentBadgeValue } from "@/lib/agentBadgePreferences";
import {
  CUSTOM_AGENTS_QUERY_KEY,
  createCustomAgent,
  useCustomAgents as useLibraryAgents,
} from "@/lib/customAgentsApi";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { CreateAgentForm } from "@/shell/CreateAgentDialog";
import { useSettingsRoute } from "@/shell/settingsNav";
import {
  useCustomAgent,
  useSaveCustomAgent,
  useDeleteCustomAgent,
  useSettingsOwnedAgents,
  type ManagedAgent,
} from "@/hooks/useCustomAgents";
import { CustomAgentConfigForm } from "./CustomAgentConfigForm";
import {
  CUSTOM_AGENT_CREATE_ENTRY,
  CUSTOM_AGENT_DETAIL_ENTRY,
} from "./search/catalog/customAgents";
import { SettingsItem } from "./search/SettingsItem";
import { settingsControlProps } from "./search/settingsControl";
import { SettingsOwner, settingsOverlayProps } from "./search/settingsOwnership";
import { BackButton } from "./HarnessCatalog";
import { AgentPickerVisibility, InstalledAgentPreferences } from "./AgentDetailPreferences";
import { ApiError } from "@/lib/sessionsApi";

export function SettingsCustomAgentsSection() {
  const info = useServerInfo();
  const canInstall = customAgentsSettingsEnabled(info);
  const canReadDetail = info !== "loading" && info.agent_detail === true;
  const { agentId } = useSettingsRoute();
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const returnTo = AGENT_SETTINGS_TABLE_PATH;
  const returnLabel = "Agents";
  const save = useSaveCustomAgent();
  const client = useQueryClient();
  const isLibraryAgent = agentId?.startsWith("ca_") === true;
  const isCreate = agentId === "new";
  const library = useLibraryAgents(isLibraryAgent || isCreate);
  const saved = library.data?.find((agent) => agent.id === agentId);
  const fromSession = params.get("source") === "session";
  const detailId = !isCreate && !isLibraryAgent && !fromSession ? agentId : undefined;
  const detail = useCustomAgent(detailId, canReadDetail);
  const legacyDetail = info !== "loading" && !!detailId && !canReadDetail;
  const owned = useSettingsOwnedAgents(legacyDetail && canInstall);
  const ownedAgent = legacyDetail ? owned.data?.find((agent) => agent.id === agentId) : undefined;
  const catalog = useQuery({
    queryKey: AGENT_CATALOG_QUERY_KEY,
    queryFn: fetchAgentCatalog,
    staleTime: AVAILABLE_AGENTS_STALE_MS,
    enabled: legacyDetail,
  });
  const available = useAvailableAgents({ enabled: fromSession });
  const known =
    available.data?.find((agent) => agent.id === agentId) ??
    catalog.data?.agents.find((agent) => agent.id === agentId);
  const fallbackFailed =
    (legacyDetail && (catalog.isError || (canInstall && owned.isError))) ||
    (fromSession &&
      !available.sessionDiscoveryLoading &&
      (available.isError || (available.sessionDiscoveryError && !known))) ||
    (isLibraryAgent && library.isError);
  const [saveToLibrary, setSaveToLibrary] = useState(false);
  const [badge, setBadge] = useState<AgentBadgeValue | null>(null);
  const [badgeValid, setBadgeValid] = useState(true);

  if (ownedAgent) {
    return (
      <SettingsItem entry={CUSTOM_AGENT_DETAIL_ENTRY} className="@container">
        <AgentDetail
          key={ownedAgent.id}
          agent={ownedAgent}
          owned
          editable={info !== "loading" && info.agent_config_edit === true}
          returnLabel={returnLabel}
          returnTo={returnTo}
          onDeleted={() => navigate(returnTo)}
        />
      </SettingsItem>
    );
  }
  if (
    saved ||
    (known &&
      !fallbackFailed &&
      (fromSession || legacyDetail) &&
      !(legacyDetail && canInstall && owned.isLoading))
  ) {
    return <LegacyAgentDetail key={agentId} available={known} saved={saved} />;
  }
  if (!agentId) return null;
  const back = (
    <SettingsOwner entry={CUSTOM_AGENT_DETAIL_ENTRY} part="back">
      <BackButton label={returnLabel} to={returnTo} componentId="settings.custom_agents.back" />
    </SettingsOwner>
  );
  if (agentId === "new") {
    return (
      <SettingsItem entry={CUSTOM_AGENT_CREATE_ENTRY} className="@container">
        <SettingsOwner entry={CUSTOM_AGENT_CREATE_ENTRY} part="back">
          <BackButton label="Agents" to={returnTo} componentId="settings.custom_agents.back" />
        </SettingsOwner>
        <h1 className="settings-page-title mb-6 text-2xl font-medium">
          {CUSTOM_AGENT_CREATE_ENTRY.label}
        </h1>
        <CreateAgentForm
          notice={
            canInstall && !saveToLibrary
              ? "Reusing an installed agent's name replaces its configuration and updates its sessions. Use a new name to keep both agents."
              : undefined
          }
          extraFields={
            <>
              {canInstall && !library.isError && (
                <label className="flex items-center gap-3 text-ui">
                  {interfaceText("agentDetailLibrary")}
                  <Switch
                    {...settingsControlProps(CUSTOM_AGENT_CREATE_ENTRY, "saveToLibrary")}
                    checked={saveToLibrary}
                    onCheckedChange={setSaveToLibrary}
                  />
                </label>
              )}
              <SettingsOwner entry={CUSTOM_AGENT_CREATE_ENTRY} part="showBadge">
                <AgentBadgeEditor
                  value={badge}
                  onChange={setBadge}
                  onValidityChange={setBadgeValid}
                />
              </SettingsOwner>
            </>
          }
          submitDisabled={!badgeValid || info === "loading"}
          onCancel={() => navigate(returnTo)}
          onCreate={async (input) => {
            const agent =
              canInstall && !saveToLibrary
                ? await save.mutateAsync(input)
                : await createCustomAgent(await buildAgentBundle(input));
            if (badge) saveBadge(agent.id, badge);
            await client.invalidateQueries({ queryKey: CUSTOM_AGENTS_QUERY_KEY });
            navigate(customAgentSettingsPath(agent.id));
          }}
        />
      </SettingsItem>
    );
  }
  if (!detailId || !canReadDetail) {
    const loading =
      library.isLoading ||
      available.isLoading ||
      available.sessionDiscoveryLoading ||
      owned.isLoading ||
      catalog.isLoading ||
      info === "loading";
    if (fallbackFailed) {
      return (
        <SettingsItem entry={CUSTOM_AGENT_DETAIL_ENTRY}>
          {back}
          <p role="alert">
            Could not load this agent.{" "}
            <Button
              {...settingsControlProps(CUSTOM_AGENT_DETAIL_ENTRY, "retry")}
              variant="link"
              onClick={() => {
                if (catalog.isError) void catalog.refetch();
                if (owned.isError) void owned.refetch();
                if (available.isError) void available.refetch();
                if (available.sessionDiscoveryError) void available.retrySessionDiscovery?.();
                if (library.isError) void library.refetch();
              }}
            >
              Retry
            </Button>
          </p>
        </SettingsItem>
      );
    }
    return (
      <SettingsItem entry={CUSTOM_AGENT_DETAIL_ENTRY}>
        {back}
        <p role={loading ? "status" : "alert"}>{loading ? "Loading agent…" : "Agent not found."}</p>
      </SettingsItem>
    );
  }
  return (
    <SettingsItem entry={CUSTOM_AGENT_DETAIL_ENTRY} className="@container">
      {!detail.data && back}
      {detail.isError && detail.data && (
        <p role="alert" className="mb-4 text-ui">
          Could not refresh this agent.{" "}
          <Button
            {...settingsControlProps(CUSTOM_AGENT_DETAIL_ENTRY, "retry")}
            variant="link"
            onClick={() => void detail.refetch()}
          >
            Retry
          </Button>
        </p>
      )}
      {detail.isError && !detail.data ? (
        detail.error instanceof ApiError && [405, 501].includes(detail.error.status) ? (
          <UnsupportedServer />
        ) : (
          <p role="alert">
            Could not load this agent.{" "}
            <Button
              {...settingsControlProps(CUSTOM_AGENT_DETAIL_ENTRY, "retry")}
              variant="link"
              onClick={() => void detail.refetch()}
            >
              Retry
            </Button>
          </p>
        )
      ) : detail.data ? (
        <AgentDetail
          key={detail.data.id}
          agent={detail.data}
          owned={detail.data.user_owned}
          editable={info.agent_config_edit === true}
          returnLabel={returnLabel}
          returnTo={returnTo}
          onDeleted={() => navigate(returnTo)}
        />
      ) : (
        <>
          <h1 className="mb-6 text-2xl font-medium">Custom agent</h1>
          <p className="text-ui text-muted-foreground">
            {detail.isPending
              ? "Loading agent…"
              : "Agent not found. It may have been removed or belong to another user."}
          </p>
        </>
      )}
    </SettingsItem>
  );
}

function UnsupportedServer() {
  return (
    <div>
      <h1 className="mb-6 text-2xl font-medium">Custom agents</h1>
      <p role="alert" className="text-ui text-muted-foreground">
        Custom agents settings is unavailable on this server. Update the server and reload to enable
        it.
      </p>
    </div>
  );
}

function AgentDetail({
  agent,
  owned,
  editable,
  returnLabel,
  returnTo,
  onDeleted,
}: {
  agent: ManagedAgent;
  owned: boolean | undefined;
  editable: boolean;
  returnLabel: string;
  returnTo: string;
  onDeleted: () => void;
}) {
  const remove = useDeleteCustomAgent();
  const available = useAvailableAgents({ enabled: agent.builtin });
  const team = available.data?.find((candidate) => candidate.id === agent.id);
  const navigate = useNavigate();
  const [confirm, setConfirm] = useState(false);
  const [badgeEditing, setBadgeEditing] = useState(false);
  const [inUse, setInUse] = useState<string | null>(null);
  function confirmDelete() {
    remove.reset();
    setInUse(null);
    setConfirm(true);
  }
  const canEdit = owned === true && editable;
  const badgeAction = (
    <Button
      variant="outline"
      size="sm"
      aria-label={`Edit badge for ${agent.name}`}
      onClick={() => setBadgeEditing(true)}
    >
      Edit badge
    </Button>
  );
  const headerActions = (
    <div className="flex min-w-0 flex-wrap items-center gap-x-5 gap-y-2 text-ui">
      <div className="inline-flex min-w-0 flex-wrap items-center gap-2">
        <span className="text-muted-foreground">Badge</span>
        {badgeAction}
        <AgentDetailPin id={agent.id} name={agent.name} />
        {team && <AgentTeamActions agent={team} />}
      </div>
      <AgentPickerVisibility id={agent.id} name={agent.name} inline />
    </div>
  );
  const preferences = (
    <div className="space-y-4">
      <InstalledAgentPreferences
        owner={CUSTOM_AGENT_DETAIL_ENTRY}
        agentId={agent.id}
        name={agent.name}
        harness={agent.harness}
        omitPickerVisibility
      />
    </div>
  );
  const skillsSection = (
    <section className="space-y-2.5">
      <h2 className="text-xs font-medium uppercase tracking-wide text-muted-foreground">Skills</h2>
      {agent.skills?.length ? (
        <ul className="space-y-2">
          {agent.skills.map((skill) => (
            <li key={skill.name} className="rounded-xl border border-border p-3">
              <p className="text-ui font-medium">{skill.name}</p>
              <p className="text-xs text-muted-foreground">{skill.description}</p>
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-ui text-muted-foreground">No skills listed.</p>
      )}
    </section>
  );
  async function onRemove() {
    try {
      const count = await remove.mutateAsync({ id: agent.id, force: inUse !== null });
      if (count === null) onDeleted();
      else setInUse(count);
    } catch {
      /* The mutation error is displayed in the dialog. */
    }
  }
  return (
    <>
      {canEdit ? (
        <CustomAgentConfigForm
          id={agent.id}
          name={agent.name}
          harness={agent.harness}
          headerActions={headerActions}
          preferences={preferences}
          skillsSection={skillsSection}
          returnLabel={returnLabel}
          onBack={() => navigate(returnTo)}
          onDelete={confirmDelete}
        />
      ) : (
        <div className="space-y-4">
          <header className="space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <SettingsOwner entry={CUSTOM_AGENT_DETAIL_ENTRY} part="back">
                <BackButton
                  label={returnLabel}
                  to={returnTo}
                  componentId="settings.custom_agents.back"
                  className="mb-0"
                />
              </SettingsOwner>
              {owned === true && (
                <Button
                  variant="ghost"
                  size="icon"
                  {...settingsControlProps(CUSTOM_AGENT_DETAIL_ENTRY, "delete")}
                  onClick={confirmDelete}
                >
                  <TrashIcon className="size-4" />
                </Button>
              )}
            </div>
            <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
              <div className="flex min-w-0 items-center gap-3">
                <div className="flex size-10 shrink-0 items-center justify-center rounded-lg border border-border [&_img]:size-5 [&_svg]:size-5">
                  <ComposerAgentIcon
                    agent={{ name: agent.name, harness: agent.harness }}
                    showSdkMark={false}
                  />
                </div>
                <div className="min-w-0">
                  <h1 className="settings-page-title min-w-0 break-words text-xl font-medium leading-tight">
                    <AgentNameTag agentId={agent.id} name={agent.name} harness={agent.harness} />
                  </h1>
                  {agent.description && (
                    <p className="mt-1 text-sm text-muted-foreground">{agent.description}</p>
                  )}
                </div>
              </div>
              {headerActions}
            </div>
          </header>
          {preferences}
          <section className="space-y-2.5">
            <h2 className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
              MCP servers
            </h2>
            {agent.mcp_servers?.length ? (
              <ul className="space-y-2">
                {agent.mcp_servers.map((server) => (
                  <li key={server.name} className="rounded-xl border border-border p-3">
                    <p className="text-ui font-medium">{server.name}</p>
                    <p className="text-xs text-muted-foreground">
                      {server.transport}
                      {server.description ? ` · ${server.description}` : ""}
                    </p>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="text-ui text-muted-foreground">No MCP servers listed.</p>
            )}
          </section>
          {skillsSection}
          <p className="text-xs text-muted-foreground">
            {owned === true
              ? "Update the server to enable configuration editing."
              : owned === false
                ? "Server-provided agents are read-only."
                : "Update the server to enable agent deletion. Ownership information is unavailable."}
          </p>
        </div>
      )}
      {badgeEditing && (
        <AgentSettingsEditor
          agent={{ id: agent.id, name: agent.name, harness: agent.harness }}
          onClose={() => setBadgeEditing(false)}
        />
      )}
      <Dialog
        open={confirm}
        onOpenChange={(open) => {
          if (!remove.isPending) setConfirm(open);
        }}
      >
        <DialogContent
          showCloseButton={!remove.isPending}
          {...settingsOverlayProps(CUSTOM_AGENT_DETAIL_ENTRY, "delete")}
        >
          <DialogHeader>
            <DialogTitle>Delete {agent.name}?</DialogTitle>
            <DialogDescription>
              {inUse === null
                ? "This removes the agent from your collection. This cannot be undone."
                : `${inUse} session(s) still use this agent. Removing it can stop those sessions from continuing. Remove it anyway?`}
            </DialogDescription>
          </DialogHeader>
          {remove.error && (
            <p role="alert" className="text-ui text-destructive">
              {remove.error.message}
            </p>
          )}
          <DialogFooter>
            <Button
              data-settings-dialog-action="Cancel"
              variant="ghost"
              disabled={remove.isPending}
              onClick={() => setConfirm(false)}
            >
              Cancel
            </Button>
            <Button
              {...settingsControlProps(
                CUSTOM_AGENT_DETAIL_ENTRY,
                "confirmDelete",
                inUse === null ? undefined : { alternative: "inUse" },
              )}
              variant="destructive"
              loading={remove.isPending}
              disabled={remove.isPending}
              onClick={() => void onRemove()}
            >
              {inUse === null ? "Delete" : "Remove anyway"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
