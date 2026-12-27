import AntigravityColor from "@lobehub/icons/es/Antigravity/components/Color";
import DevinColor from "@lobehub/icons/es/Devin/components/Color";
import KiroColor from "@lobehub/icons/es/Kiro/components/Color";
import type { ComponentType } from "react";

import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { AGENT_TEMPLATE_LABEL } from "@/lib/customAgentsApi";
import type { Conversation } from "@/hooks/useConversations";
import type { Host } from "@/hooks/useHosts";
import { matchWorktree } from "@/hooks/useHostWorktrees";
import { useNow } from "@/hooks/useNow";
import { hostShortLabel } from "@/hooks/useHostAliases";
import { useSessionWorktrees } from "@/hooks/useSessionWorktrees";
import { sandboxOptionLabel } from "@/lib/capabilities";
import {
  nativeCodingAgentForWrapper,
  type NativeCodingAgentIconKind,
  WRAPPER_LABEL_KEY,
} from "@/lib/nativeCodingAgents";
import { relativeTime } from "@/lib/relativeTime";
import { isCurrentServerLocal } from "@/lib/serverOrigin";

import {
  deriveRepoName,
  localMachineLabel,
  resolveThisMachineHostId,
  SANDBOX_REPO_LABEL_KEY,
} from "./NewChatDialog";
import { useDesktopHostId } from "@/lib/desktopHostId";
import { getConversationAgentType } from "./sidebarNav";

/**
 * Where a session runs: local machine, a sandbox provider, or the host's short
 * name (id while unresolved). Callers showing the label pass the full name as
 * the element's `title`.
 */
export function sessionLocationLabel(
  conversation: Conversation,
  hostsById: ReadonlyMap<string, Host>,
  hostAlias = "",
): string {
  if (!conversation.host_id) return "Local machine";
  const host = hostsById.get(conversation.host_id);
  return host?.sandbox_provider
    ? sandboxOptionLabel(host.sandbox_provider)
    : hostShortLabel(host, hostAlias, conversation.host_id);
}

/**
 * The full host name a short label stands for, for the label's `title`; null
 * when it would repeat the label (local machine, unresolved id).
 */
export function sessionLocationTitle(
  conversation: Conversation,
  hostsById: ReadonlyMap<string, Host>,
  label: string,
): string | undefined {
  const host = conversation.host_id ? hostsById.get(conversation.host_id) : undefined;
  return host?.name && host.name !== label ? host.name : undefined;
}

/** A row's short environment: the sandbox type, this device, or "Remote"; `aliasHostNames` swaps the host's short name in. */
function sessionEnvironmentLabel(
  conversation: Conversation,
  hostsById: ReadonlyMap<string, Host>,
  desktopHostId: string | null,
  hostAlias: string,
  aliasHostNames: boolean,
): string {
  const hostId = conversation.host_id;
  const host = hostId ? hostsById.get(hostId) : undefined;
  if (!hostId || host?.sandbox_provider) {
    return sessionLocationLabel(conversation, hostsById, hostAlias);
  }
  const onlineHostIds = [...hostsById.values()]
    .filter((h) => h.status === "online" && !h.sandbox_provider)
    .map((h) => h.host_id);
  return hostId === resolveThisMachineHostId(desktopHostId, isCurrentServerLocal(), onlineHostIds)
    ? localMachineLabel(navigator.userAgent)
    : aliasHostNames
      ? hostShortLabel(host, hostAlias, "Remote")
      : "Remote";
}

/** A managed-sandbox session's repo name from its first `omnigent.sandbox.repo` label; null otherwise. */
export function sessionRepoName(conversation: Conversation): string | null {
  const labels = conversation.labels ?? {};
  const workspace = labels[`${SANDBOX_REPO_LABEL_KEY}.0`] ?? labels[SANDBOX_REPO_LABEL_KEY];
  // Label value is `<url>[#<branch>]`; the name is derived from the url part.
  return workspace ? deriveRepoName(workspace.split("#")[0]!) : null;
}

/**
 * The session's branch: its recorded `git_branch`, else its workspace worktree's.
 * Looks the worktree up only when `enabled`; null while detached or unknown.
 */
export function useSessionBranch(conversation: Conversation, enabled: boolean): string | null {
  const gitBranch = conversation.git_branch ?? null;
  const loadBranch = enabled && gitBranch === null;
  const { data: worktrees } = useSessionWorktrees(
    loadBranch ? conversation.id : null,
    loadBranch ? conversation.host_id : null,
    loadBranch ? conversation.workspace : null,
  );
  if (!enabled) return null;
  if (gitBranch !== null) return gitBranch;
  const workspaceWorktree =
    worktrees?.status === "ok" && conversation.workspace
      ? matchWorktree(worktrees.worktrees, conversation.workspace)
      : null;
  return workspaceWorktree?.detached ? null : (workspaceWorktree?.branch ?? null);
}

/**
 * A row's environment label plus the full host name it shortens, for the
 * label's `title`. `aliasHostNames` opts in to the board's host short names;
 * without it the label stays the pre-existing "Remote", which is what the
 * Kanban card keeps.
 */
export function useSessionEnvironment(
  conversation: Conversation,
  hostsById: ReadonlyMap<string, Host>,
  hostAlias: string,
  aliasHostNames = false,
): { label: string; title: string | undefined } {
  const label = sessionEnvironmentLabel(
    conversation,
    hostsById,
    useDesktopHostId(),
    hostAlias,
    aliasHostNames,
  );
  const host = conversation.host_id ? hostsById.get(conversation.host_id) : undefined;
  return { label, title: host?.name && host.name !== label ? host.name : undefined };
}

/** The environment label alone, for surfaces that take a node. */
export function SessionEnvironmentLabel({
  conversation,
  hostsById,
}: {
  conversation: Conversation;
  hostsById: ReadonlyMap<string, Host>;
}) {
  // This label never resolves through an alias, so it subscribes to none: the
  // project board keeps the generic pre-alias wording.
  return useSessionEnvironment(conversation, hostsById, "").label;
}

// Its own component so only rows showing the timestamp subscribe to the shared clock.
export function SessionUpdatedLabel({ updatedAt }: { updatedAt: number }) {
  const now = useNow();
  return relativeTime(updatedAt * 1000, now.getTime());
}

// Brand-color glyphs for harnesses ComposerAgentIcon draws in mono. Claude and Codex
// are already in color there; Kimi's color mark is white-on-dark, and Cursor,
// OpenCode, Pi and Goose have none.
const TOOLTIP_COLOR_ICONS: Partial<
  Record<NativeCodingAgentIconKind, ComponentType<{ size?: number; className?: string }>>
> = { antigravity: AntigravityColor, devin: DevinColor, kiro: KiroColor };

// The session's harness glyph. `withFallback` draws the agent's generic icon for
// sessions without a known harness, the way project rows fall back to a folder.
export function SessionHarnessIcon({
  conversation,
  testId,
  withFallback = false,
}: {
  conversation: Conversation;
  testId: string;
  withFallback?: boolean;
}) {
  const nativeAgent = nativeCodingAgentForWrapper(conversation.labels?.[WRAPPER_LABEL_KEY]);
  const ColorIcon = nativeAgent ? TOOLTIP_COLOR_ICONS[nativeAgent.iconKind] : undefined;
  const agentId =
    conversation.labels?.[AGENT_TEMPLATE_LABEL] ??
    conversation.agent_template_id ??
    conversation.agent_id ??
    undefined;
  const harnessAgent = nativeAgent
    ? { name: nativeAgent.agentName, harness: nativeAgent.harness, id: agentId }
    : conversation.agent_name === "nessie"
      ? { name: "nessie", harness: null, id: agentId }
      : withFallback
        ? {
            name: conversation.agent_name ?? "",
            harness: conversation.harness ?? null,
            id: agentId,
          }
        : null;
  if (!harnessAgent) return null;
  return (
    <span
      role="img"
      aria-label={`${getConversationAgentType(conversation)} harness`}
      data-testid={testId}
      className="inline-flex shrink-0 items-center"
    >
      {ColorIcon ? (
        <ColorIcon size={16} className="shrink-0" />
      ) : (
        <ComposerAgentIcon agent={harnessAgent} sdkMarkClassName="size-4" className="size-4" />
      )}
    </span>
  );
}
