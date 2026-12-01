import { useId, useState } from "react";

import { Switch } from "@/components/ui/switch";
import {
  agentAllowTerminals,
  cleanAgentControlsDocument,
  fetchAgentControls,
  useAgentControls,
  useAgentControlsMutations,
  type AgentControlsDocument,
} from "@/lib/agentControlsApi";
import { interfaceText } from "@/lib/interfaceText";
import { canonicalNativeHarness } from "@/lib/nativeHarnessModes";
import { SettingsItem } from "./search/SettingsItem";
import { useSettingsOwnership } from "./search/settingsOwnership";

interface AgentTerminalAccessCardProps {
  harness: string;
}

/**
 * Per-agent switch controlling whether sessions for this agent (across all hosts)
 * receive Omnigent's terminal tools. Stored in the account-level `agent_controls`
 * preference namespace; defaults to on.
 */
export function AgentTerminalAccessCard({ harness }: AgentTerminalAccessCardProps) {
  const controlsQuery = useAgentControls();
  const { save } = useAgentControlsMutations();
  const [saving, setSaving] = useState(false);
  const [optimisticValue, setOptimisticValue] = useState<boolean | null>(null);
  const [statusNotice, setStatusNotice] = useState<{
    kind: "saved" | "error";
    text: string;
  } | null>(null);
  const switchId = useId();
  const fallbackLabelId = useId();
  const fallbackDescriptionId = useId();
  const owned = useSettingsOwnership();
  const { labelId, descriptionId } = owned.labelIds({
    labelId: fallbackLabelId,
    descriptionId: fallbackDescriptionId,
  });

  // Omit when the server does not expose /v1/agent-controls so no dead control appears.
  if (!controlsQuery.isPending && controlsQuery.data === null) {
    return null;
  }

  const snapshot = controlsQuery.data;
  const canonicalKey = harness.startsWith("acp:") ? harness : canonicalNativeHarness(harness);
  const effectiveValue =
    optimisticValue !== null ? optimisticValue : agentAllowTerminals(canonicalKey, snapshot);
  const unreadable = snapshot?.unreadable === true;
  const disabled = saving || controlsQuery.isPending || unreadable || !snapshot;

  const handleToggle = async (next: boolean) => {
    if (!snapshot || unreadable) return;
    setOptimisticValue(next);
    setSaving(true);
    setStatusNotice(null);
    try {
      // Require a fresh server snapshot so concurrent edits in another tab
      // are preserved and a failed refresh never overwrites newer state.
      const latest = await fetchAgentControls();
      if (!latest) {
        throw new Error(interfaceText("agentControlsRefreshFailed"));
      }
      if (latest.unreadable) {
        throw new Error(interfaceText("agentControlsUnreadableBanner"));
      }
      const baseDoc: AgentControlsDocument = structuredClone(
        latest.document && latest.document.version === 1 ? latest.document : { version: 1 },
      );
      baseDoc.agents = { ...(baseDoc.agents ?? {}) };
      const existing = { ...(baseDoc.agents[canonicalKey] ?? {}) };
      if (next) {
        delete existing.allow_terminals;
      } else {
        existing.allow_terminals = false;
      }
      baseDoc.agents[canonicalKey] = existing;
      const cleaned = cleanAgentControlsDocument(baseDoc);
      await save(cleaned);
      setOptimisticValue(null);
      setStatusNotice({
        kind: "saved",
        text: interfaceText(
          next
            ? "agentControlsAllowTerminalsEnabledStatus"
            : "agentControlsAllowTerminalsDisabledStatus",
        ),
      });
    } catch (error) {
      setOptimisticValue(null);
      setStatusNotice({
        kind: "error",
        text: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsItem
      entry={owned.entry}
      className="rounded-xl border border-border bg-card p-4"
      data-testid="agent-terminal-access-card"
    >
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0 flex-1 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <label
              id={labelId}
              htmlFor={switchId}
              className="cursor-pointer text-ui font-medium text-foreground"
            >
              {interfaceText("agentControlsAllowTerminals")}
            </label>
            <span
              data-testid="agent-terminal-access-scope"
              className="inline-flex items-center rounded-md border border-border bg-muted/50 px-1.5 py-0.5 text-xs text-muted-foreground"
            >
              {interfaceText("agentControlsAllowTerminalsScope")}
            </span>
          </div>
          <p id={descriptionId} className="text-sm text-muted-foreground">
            {interfaceText("agentControlsAllowTerminalsDescription")}
          </p>
        </div>
        <Switch
          id={switchId}
          aria-label={interfaceText("agentControlsAllowTerminals")}
          aria-describedby={descriptionId}
          {...owned.control({ outside: {} })}
          checked={effectiveValue}
          disabled={disabled}
          onCheckedChange={(checked) => {
            void handleToggle(checked);
          }}
          data-testid={`agent-allow-terminals-${harness}`}
          componentId="settings.harnesses.allow_terminals"
          className="mt-0.5 shrink-0"
        />
      </div>
      {unreadable && (
        <p role="alert" className="mt-2 text-xs text-amber-600 dark:text-amber-500">
          {interfaceText("agentControlsUnreadableBanner")}
        </p>
      )}
      {statusNotice && !unreadable && statusNotice.kind === "error" && (
        <p
          role="alert"
          data-testid="agent-terminal-access-status"
          className="mt-2 text-xs text-destructive"
        >
          {statusNotice.text}
        </p>
      )}
      {statusNotice && !unreadable && statusNotice.kind === "saved" && (
        <p
          role="status"
          data-testid="agent-terminal-access-status"
          className="mt-2 text-xs text-muted-foreground"
        >
          {statusNotice.text}
        </p>
      )}
    </SettingsItem>
  );
}
