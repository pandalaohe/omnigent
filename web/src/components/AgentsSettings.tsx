import { interfaceText } from "@/lib/interfaceText";
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { PinIcon, PinOffIcon } from "lucide-react";

import { AgentEditor, BuiltinAgentView } from "@/components/AgentEditor";
import { useAvailableAgents, type AvailableAgent } from "@/hooks/useAvailableAgents";
import { useAgentBadgePreferences } from "@/hooks/useAgentBadgePreferences";
import {
  readAgentBadgePreferences,
  writeAgentBadgePreferences,
  type AgentBadgeValue,
} from "@/lib/agentBadgePreferences";
import { isSdkAgent, selectableSessionAgents } from "@/lib/agentGrouping";
import {
  MAX_PINNED_AGENTS,
  resolvePinnedAgentIds,
  unpinAgent,
  useAgentPins,
} from "@/lib/agentPins";
import {
  CUSTOM_AGENTS_QUERY_KEY,
  customAgentForPicker,
  deleteCustomAgent,
  duplicateBuiltinAgent,
  importCustomAgent,
  useCustomAgents,
  type CustomAgent,
} from "@/lib/customAgentsApi";
import { AgentNameTag } from "./AgentNameTag";
import { AgentBadgeEditor } from "./AgentBadgeEditor";
import { ComposerAgentIcon } from "@/shell/NewChatDialog";
import { Button } from "./ui/button";
import { Switch } from "./ui/switch";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
  DialogDescription,
} from "./ui/dialog";
import { Tooltip, TooltipContent, TooltipTrigger } from "./ui/tooltip";

import { useLocation, useNavigate } from "@/lib/routing";
import { AGENT_SETTINGS_TABLE_PATH, customAgentSettingsPath } from "@/lib/agentSettings";
import { BackButton } from "@/pages/settings/HarnessCatalog";
import {
  AgentPickerVisibility,
  InstalledAgentPreferences,
} from "@/pages/settings/AgentDetailPreferences";
import { SettingsFormRow } from "@/components/SettingsFields";

const PIN_LIMIT_HINT = `Up to ${MAX_PINNED_AGENTS} Agents can be pinned`;

// Pin toggle for one Agent row: toggles wait for both Agent lists, and
// unpinned rows past the cap show a hint. A disabled button swallows pointer
// events, so the tooltip hangs off a wrapper span.
function PinToggle({
  agentId,
  name,
  pinned,
  canPin,
  ready,
  onToggle,
}: {
  agentId: string;
  name: string;
  pinned: boolean;
  canPin: boolean;
  ready: boolean;
  onToggle: (agentId: string) => void;
}) {
  const capBlocked = !pinned && !canPin;
  const disabled = capBlocked || !ready;
  const button = (
    <Button
      variant="ghost"
      size="sm"
      aria-label={`${pinned ? "Unpin" : "Pin"} ${name}`}
      aria-pressed={pinned}
      disabled={disabled}
      onClick={() => onToggle(agentId)}
    >
      {pinned ? <PinOffIcon className="size-3.5" /> : <PinIcon className="size-3.5" />}
    </Button>
  );
  if (!capBlocked || !ready) return button;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="inline-flex">{button}</span>
      </TooltipTrigger>
      <TooltipContent>{PIN_LIMIT_HINT}</TooltipContent>
    </Tooltip>
  );
}

export function saveBadge(agentId: string, value: AgentBadgeValue | null) {
  const preferences = readAgentBadgePreferences();
  const entries = value
    ? { ...preferences.entries, [agentId]: value }
    : Object.fromEntries(Object.entries(preferences.entries).filter(([id]) => id !== agentId));
  writeAgentBadgePreferences({ ...preferences, entries });
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : "The Agent could not be saved.";
}

/** One-line roster summary for a saved Agent; `members` arrives lead-first. */
/** Pin only entries that can be pinned in New Chat, using its existing defaults. */
export function AgentDetailPin({ id, name }: { id: string; name: string }) {
  const available = useAvailableAgents();
  const library = useCustomAgents();
  const { storedIds, setPinnedIds } = useAgentPins();
  const candidates = [
    ...selectableSessionAgents(available.data ?? []).filter(
      (agent) => agent.mine || ((agent.members?.length ?? 0) > 0 && !isSdkAgent(agent)),
    ),
    ...(library.data ?? []).map(customAgentForPicker),
  ];
  if (
    !available.data ||
    available.isPlaceholderData ||
    available.error ||
    !library.data ||
    library.error ||
    !candidates.some((agent) => agent.id === id)
  )
    return null;
  const ids = resolvePinnedAgentIds(storedIds, candidates);
  const pinned = ids.includes(id);
  return (
    <PinToggle
      agentId={id}
      name={name}
      pinned={pinned}
      canPin={ids.length < MAX_PINNED_AGENTS}
      ready
      onToggle={() => setPinnedIds(pinned ? ids.filter((key) => key !== id) : [...ids, id])}
    />
  );
}

export function AgentTeamActions({ agent }: { agent: AvailableAgent }) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const [view, setView] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!agent.members?.length || isSdkAgent(agent)) return null;
  async function openCopy(copy: CustomAgent) {
    await client.invalidateQueries({ queryKey: CUSTOM_AGENTS_QUERY_KEY });
    navigate(customAgentSettingsPath(copy.id), { state: { editSavedAgent: true } });
  }
  async function duplicate() {
    setBusy(true);
    setError(null);
    try {
      await openCopy(await duplicateBuiltinAgent(agent.id));
    } catch (cause) {
      setError(errorText(cause));
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <Button variant="outline" onClick={() => setView(true)}>
        View
      </Button>
      <Button variant="outline" loading={busy} onClick={() => void duplicate()}>
        Duplicate
      </Button>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      {view && (
        <BuiltinAgentView agent={agent} onClose={() => setView(false)} onDuplicated={openCopy} />
      )}
    </>
  );
}

export function LegacyAgentDetail({
  available,
  saved,
}: {
  available?: AvailableAgent;
  saved?: CustomAgent;
}) {
  const navigate = useNavigate();
  const { state } = useLocation();
  const client = useQueryClient();
  const id = saved?.id ?? available?.id ?? "";
  const name = saved?.name ?? available?.display_name ?? "";
  const harness = saved?.harness ?? available?.harness ?? null;
  const [dialog, setDialog] = useState<"badge" | "edit" | "delete" | null>(
    saved && state?.editSavedAgent ? "edit" : null,
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function refresh() {
    await Promise.all([
      client.invalidateQueries({ queryKey: CUSTOM_AGENTS_QUERY_KEY }),
      client.invalidateQueries({ queryKey: ["available-agents"] }),
    ]);
  }
  async function run(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (cause) {
      setError(errorText(cause));
    } finally {
      setBusy(false);
    }
  }
  async function openCopy(copy: CustomAgent) {
    await refresh();
    navigate(customAgentSettingsPath(copy.id));
  }
  return (
    <section className="space-y-4">
      <header className="space-y-2.5">
        <BackButton label="Agents" to={AGENT_SETTINGS_TABLE_PATH} className="mb-0" />
        <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
          <div className="flex min-w-0 items-center gap-3">
            <div className="flex size-10 shrink-0 items-center justify-center rounded-lg border border-border [&_img]:size-5 [&_svg]:size-5">
              <ComposerAgentIcon agent={{ name, harness }} showSdkMark={false} />
            </div>
            <div className="min-w-0">
              <h1 className="settings-page-title text-xl font-medium leading-tight">
                <AgentNameTag agentId={id} name={name} harness={harness} />
              </h1>
              {(saved?.description || available?.description) && (
                <p className="mt-1 text-sm text-muted-foreground">
                  {saved?.description ?? available?.description}
                </p>
              )}
            </div>
          </div>
          <div className="flex min-w-0 flex-wrap items-center gap-x-5 gap-y-2 text-ui">
            <div className="inline-flex min-w-0 flex-wrap items-center gap-2">
              <span className="text-muted-foreground">Badge</span>
              <Button variant="outline" size="sm" onClick={() => setDialog("badge")}>
                Edit badge
              </Button>
              <AgentDetailPin id={id} name={name} />
              {available?.sessionId && (
                <Button
                  variant="outline"
                  size="sm"
                  loading={busy}
                  onClick={() =>
                    void run(async () => openCopy(await importCustomAgent(available.sessionId!)))
                  }
                >
                  {interfaceText("agentDetailImportFromSession")}
                </Button>
              )}
              {available && !saved && <AgentTeamActions agent={available} />}
              {saved && (
                <>
                  <Button variant="outline" size="sm" onClick={() => setDialog("edit")}>
                    {interfaceText("agentDetailEdit")}
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    className="text-destructive"
                    onClick={() => setDialog("delete")}
                  >
                    Delete Agent
                  </Button>
                </>
              )}
            </div>
            {(available?.name ?? saved?.name) && (
              <AgentPickerVisibility id={id} name={(available?.name ?? saved?.name)!} inline />
            )}
          </div>
        </div>
      </header>
      <div className="space-y-4">
        <InstalledAgentPreferences
          agentId={id}
          name={available?.name ?? saved?.name}
          harness={harness}
          omitPickerVisibility
        />
      </div>
      {error && dialog !== "delete" && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      {dialog === "badge" && (
        <AgentSettingsEditor agent={{ id, name, harness }} onClose={() => setDialog(null)} />
      )}
      {dialog === "edit" && saved && (
        <SavedAgentEditor agent={saved} onClose={() => setDialog(null)} onSaved={refresh} />
      )}
      {dialog === "delete" && saved && (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open && !busy) {
              setDialog(null);
              setError(null);
            }
          }}
        >
          <DialogContent>
            <DialogHeader>
              <DialogTitle>Delete {name}?</DialogTitle>
              <DialogDescription>
                Remove this Agent from your catalog. Existing sessions and their configuration are
                preserved.
              </DialogDescription>
            </DialogHeader>
            {error && (
              <p role="alert" className="text-sm text-destructive">
                {error}
              </p>
            )}
            <DialogFooter>
              <Button
                variant="ghost"
                disabled={busy}
                onClick={() => {
                  setDialog(null);
                  setError(null);
                }}
              >
                Cancel
              </Button>
              <Button
                variant="destructive"
                loading={busy}
                onClick={() =>
                  void run(async () => {
                    await deleteCustomAgent(id);
                    unpinAgent(id);
                    await refresh();
                    navigate(AGENT_SETTINGS_TABLE_PATH);
                  })
                }
              >
                Delete Agent
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}
    </section>
  );
}

export function AgentBadgeDisplaySetting({
  control,
  inline = false,
}: {
  control?: React.ComponentProps<typeof Switch>;
  inline?: boolean;
}) {
  const preferences = useAgentBadgePreferences();
  const switchControl = (
    <Switch
      {...control}
      id="show-agent-badges"
      aria-describedby="show-agent-badges-description"
      checked={preferences.enabled}
      onCheckedChange={(enabled) =>
        writeAgentBadgePreferences({ ...readAgentBadgePreferences(), enabled })
      }
    />
  );
  if (inline) {
    return (
      <div className="inline-flex min-w-0 items-center gap-2 text-ui">
        <label htmlFor="show-agent-badges" className="cursor-pointer font-medium">
          Show Agent badges
        </label>
        <span id="show-agent-badges-description" className="sr-only">
          Show configured badges next to agent names.
        </span>
        {switchControl}
      </div>
    );
  }
  return (
    <SettingsFormRow
      label="Show Agent badges"
      htmlFor="show-agent-badges"
      description="Show configured badges next to agent names."
      descriptionId="show-agent-badges-description"
      kind="inline"
    >
      {switchControl}
    </SettingsFormRow>
  );
}

export function AgentSettingsEditor({
  agent,
  onClose,
}: {
  agent: { id: string; name: string; harness?: string | null };
  onClose: () => void;
}) {
  const [badge, setBadge] = useState<AgentBadgeValue | null>(
    () => readAgentBadgePreferences().entries[agent.id] ?? null,
  );
  const [badgeValid, setBadgeValid] = useState(true);
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="flex max-h-[85vh] flex-col sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>
            <AgentNameTag agentId={agent.id} name={agent.name} harness={agent.harness ?? null} /> ·
            Badge
          </DialogTitle>
        </DialogHeader>
        <div className="-mx-3 -my-2 min-h-0 space-y-4 overflow-x-hidden overflow-y-auto px-3 py-2">
          <AgentBadgeEditor value={badge} onChange={setBadge} onValidityChange={setBadgeValid} />
        </div>
        <DialogFooter>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button
            disabled={!badgeValid}
            onClick={() => {
              saveBadge(agent.id, badge);
              onClose();
            }}
          >
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** Edit a saved Agent's roster plus its optional badge. */
function SavedAgentEditor({
  agent,
  onClose,
  onSaved,
}: {
  agent: CustomAgent;
  onClose: () => void;
  onSaved: () => Promise<void>;
}) {
  const [badge, setBadge] = useState<AgentBadgeValue | null>(
    () => readAgentBadgePreferences().entries[agent.id] ?? null,
  );
  const [badgeValid, setBadgeValid] = useState(true);
  return (
    <AgentEditor
      agent={agent}
      onClose={onClose}
      onSaved={async () => {
        saveBadge(agent.id, badge);
        await onSaved();
      }}
      extraFields={
        <AgentBadgeEditor value={badge} onChange={setBadge} onValidityChange={setBadgeValid} />
      }
      submitDisabled={!badgeValid}
    />
  );
}
