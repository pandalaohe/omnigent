import { useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  errorHttpStatus,
  RECOVERABLE_POLL_BACKOFF_MS,
  useAuthPollingRecovery,
} from "@/hooks/useAuthPollingPaused";
import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import { isTempConvId } from "@/lib/tempConversationId";
import type { AgentTier, TerminalInfo } from "@/lib/terminals";

export interface LinkedTerminal {
  terminal_id: string;
  host_id: string;
  host_name: string;
  elevated: boolean;
  instance_id: string;
  agent_tier: AgentTier;
}

export const linkedTerminalsKey = (sessionId: string) => [
  "conversation",
  sessionId,
  "host-terminals",
];
export const linkedTerminalsPath = (sessionId: string) =>
  `/v1/sessions/${encodeURIComponent(sessionId)}/host-terminals`;

export function linkedTerminalInfo(t: LinkedTerminal): TerminalInfo {
  return {
    id: `host:${encodeURIComponent(t.host_id)}:${t.terminal_id}`,
    name: "shell",
    session: t.terminal_id.slice(0, 8),
    running: true,
    hostId: t.host_id,
    hostName: t.host_name,
    hostTerminalId: t.terminal_id,
    instanceId: t.instance_id,
    elevated: t.elevated,
    agentTier: t.agent_tier,
  };
}

export function linkedTerminalTarget(id: string): { hostId: string; terminalId: string } | null {
  const match = /^host:([^:]+):([a-f0-9]{32})$/.exec(id);
  return match ? { hostId: decodeURIComponent(match[1]), terminalId: match[2] } : null;
}

export function useLinkedTerminals(sessionId: string | null) {
  const client = useQueryClient();
  const serverId = isTempConvId(sessionId) ? null : sessionId;
  const enabled = Boolean(serverId);
  const queryKey = linkedTerminalsKey(serverId ?? "");
  const authPaused = useAuthPollingRecovery(queryKey, enabled);
  const lastHttpStatusRef = useRef<{ id: string | null; status: number | null }>({
    id: serverId,
    status: null,
  });
  if (lastHttpStatusRef.current.id !== serverId) {
    lastHttpStatusRef.current = { id: serverId, status: null };
  }
  return useQuery({
    queryKey,
    enabled,
    retry: false,
    queryFn: async ({ signal }) => {
      const res = await authenticatedFetch(linkedTerminalsPath(serverId!), { signal });
      lastHttpStatusRef.current = { id: serverId, status: res.status };
      if (res.status === 404) return [];
      if (!res.ok) throw await apiErrorFromResponse(res);
      const body = (await res.json()) as { terminals: LinkedTerminal[]; complete: boolean };
      const incoming = body.terminals.map(linkedTerminalInfo);
      if (body.complete) return incoming;
      const previous = client.getQueryData<TerminalInfo[]>(linkedTerminalsKey(serverId!)) ?? [];
      return [...new Map([...previous, ...incoming].map((t) => [t.id, t])).values()];
    },
    refetchInterval:
      enabled && !authPaused
        ? (query) => {
            const status = errorHttpStatus(query.state.error) ?? lastHttpStatusRef.current.status;
            return status === 404 || status === 409 ? RECOVERABLE_POLL_BACKOFF_MS : 15_000;
          }
        : false,
  });
}

export function useCreateLinkedTerminal(sessionId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationKey: ["linked-terminals", "create", sessionId],
    mutationFn: async (body: { host_id: string; elevated: boolean; agent_tier: AgentTier }) => {
      const res = await authenticatedFetch(linkedTerminalsPath(sessionId), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) throw await apiErrorFromResponse(res);
      return linkedTerminalInfo((await res.json()) as LinkedTerminal);
    },
    onSuccess: (terminal) =>
      client.setQueryData<TerminalInfo[]>(linkedTerminalsKey(sessionId), (current = []) => [
        ...current.filter((t) => t.id !== terminal.id),
        terminal,
      ]),
  });
}
