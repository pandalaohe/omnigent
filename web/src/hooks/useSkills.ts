import { skipToken, useQuery } from "@tanstack/react-query";
import { isPollingTerminalStatus, useAuthPollingPaused } from "@/hooks/useAuthPollingPaused";
import { useWorkspaceServeable } from "@/hooks/useWorkspaceChangedFiles";
import { authenticatedFetch } from "@/lib/identity";
import { withHostRequestTimeout } from "@/lib/hostRequestTimeout";
import { ApiError } from "@/lib/sessionsApi";
import { isTempConvId } from "@/lib/tempConversationId";
import type {
  AgentCommandSummary,
  Session,
  SkillsCatalog,
  SkillSummary,
  SkillsStatus,
} from "@/lib/types";

export type SkillsTarget =
  | {
      sessionId: string;
      hostId?: never;
      harness?: never;
      path?: never;
      agentId?: never;
      /** Cache dependencies for the scope derived by the server. */
      scope?: Pick<Session, "hostId" | "harness" | "workspace" | "agentId" | "subAgentName">;
    }
  | {
      sessionId?: never;
      hostId: string;
      harness: string;
      path: string;
      agentId?: string;
      scope?: never;
    };

/** Both composers receive catalogs directly from host-backed requests. */
export async function fetchSkills(
  target: SkillsTarget,
  signal: AbortSignal,
  allowPending = false,
): Promise<SkillsCatalog> {
  const params =
    target.sessionId !== undefined
      ? new URLSearchParams({ session_id: target.sessionId })
      : new URLSearchParams({ host_id: target.hostId, harness: target.harness, path: target.path });
  if (target.agentId !== undefined) params.set("agent_id", target.agentId);
  if (allowPending) params.set("allow_pending", "true");
  const request = async (requestSignal: AbortSignal) => {
    const response = await authenticatedFetch(`/v1/skills?${params}`, { signal: requestSignal });
    if (!response.ok) {
      throw new ApiError(`${response.status} ${response.statusText}`, response.status, null);
    }
    const body = (await response.json()) as {
      skills?: SkillSummary[];
      warnings?: unknown;
      agent_commands?: unknown;
    };
    if (!Array.isArray(body.skills)) throw new Error("Invalid host skills response");
    // Older servers omit warnings; their catalogs were always presented as complete.
    // Deduplicated so each warning is a unique row (and React key) in the menu.
    const warnings = Array.isArray(body.warnings)
      ? Array.from(
          new Set(
            body.warnings.filter((warning): warning is string => typeof warning === "string"),
          ),
        )
      : [];
    const agentCommands: AgentCommandSummary[] = Array.isArray(body.agent_commands)
      ? body.agent_commands
          .filter(
            (entry): entry is Record<string, unknown> =>
              typeof entry === "object" &&
              entry !== null &&
              typeof (entry as Record<string, unknown>).name === "string" &&
              Boolean(((entry as Record<string, unknown>).name as string).trim()),
          )
          .map((entry) => ({
            name: (entry.name as string).trim(),
            description: typeof entry.description === "string" ? entry.description : "",
          }))
      : [];
    return { skills: body.skills, warnings, agentCommands };
  };
  return allowPending ? withHostRequestTimeout(request, signal) : request(signal);
}

/** Pending errors must not poison consumers that wait for the completed catalog. */
export function skillsQueryKey(target: SkillsTarget | null, allowPending = false) {
  return ["skills", target?.sessionId, target, allowPending] as const;
}

interface SkillsOptions {
  /** Null until the composer has a complete discovery target. */
  target: SkillsTarget | null;
  enabled?: boolean;
  starting?: boolean;
  /** Use the short host wait and client deadline in the new-session composer. */
  allowPending?: boolean;
}

/** Discover composer skills, with optional session authorization and agent scope. */
export function useSkills({
  target,
  enabled = true,
  starting = false,
  allowPending = false,
}: SkillsOptions) {
  const isTempTarget = target?.sessionId !== undefined && isTempConvId(target.sessionId);
  const effectiveTarget = isTempTarget ? null : target;
  const serveable = useWorkspaceServeable(effectiveTarget?.sessionId);
  const authPaused = useAuthPollingPaused();
  const available = enabled && effectiveTarget !== null && serveable !== false;
  const query = useQuery({
    queryKey: skillsQueryKey(effectiveTarget, allowPending),
    queryFn: available
      ? ({ signal }) => fetchSkills(effectiveTarget, signal, allowPending)
      : skipToken,
    enabled: available,
    staleTime: 30_000,
    refetchInterval: (skillsQuery) => {
      if (!available || authPaused) return false;
      if (isPollingTerminalStatus(skillsQuery.state.error, [401, 404])) return false;
      return effectiveTarget.sessionId !== undefined || skillsQuery.state.status === "error"
        ? 60_000
        : false;
    },
    retry: false,
  });
  const skillsStatus: SkillsStatus = !available
    ? starting
      ? "loading"
      : "unavailable"
    : query.isPending || (query.isFetching && !query.data)
      ? "loading"
      : query.isError
        ? "error"
        : "ready";
  return {
    skills: available ? (query.data?.skills ?? []) : [],
    skillsWarnings: available ? (query.data?.warnings ?? []) : [],
    agentCommands: available ? (query.data?.agentCommands ?? []) : [],
    skillsStatus,
    refetch: query.refetch,
  };
}
