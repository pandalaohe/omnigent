import { useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { readBoardJson } from "./taskBoardRead";
import { useBoardCadence } from "./taskBoardPreferences";

export type FollowScopeKind = "project" | "series";

export interface TaskBoardFollow {
  scope_kind: FollowScopeKind;
  scope_id: string;
  project_key: string;
  group_id: string | null;
  label: string | null;
  project_label?: string | null;
  created_at: string;
  keep_until_new: boolean;
}

export interface TaskBoardFollowNotice {
  id: string;
  time: string;
  scope_kind: FollowScopeKind;
  scope_id: string;
  project_key: string;
  group_id: string | null;
  label: string | null;
  project_label?: string | null;
}

export interface TaskBoardFollowsPayload {
  follows: TaskBoardFollow[];
  notices: TaskBoardFollowNotice[];
}

export function makeFollowScopeId(
  scopeKind: FollowScopeKind,
  projectKey: string,
  groupId?: string | null,
): string {
  return scopeKind === "project" ? projectKey : `${projectKey}|${groupId ?? ""}`;
}

export function useTaskBoardFollows(enabled = true) {
  const cadence = useBoardCadence();
  return useQuery({
    queryKey: ["taskBoard", "follows"],
    enabled,
    queryFn: () => readBoardJson<TaskBoardFollowsPayload>("/v1/me/tasks/follows"),
    placeholderData: (previous) => previous,
    refetchInterval: cadence,
    refetchOnWindowFocus: false,
    retry: false,
  });
}

export async function putTaskBoardFollow(payload: {
  scope_kind: FollowScopeKind;
  scope_id: string;
  keep_until_new?: boolean;
}): Promise<TaskBoardFollow> {
  const response = await authenticatedFetch("/v1/me/tasks/follows", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      scope_kind: payload.scope_kind,
      scope_id: payload.scope_id,
      keep_until_new: Boolean(payload.keep_until_new),
    }),
  });
  if (!response.ok) {
    throw new Error(`Follow update failed (${response.status})`);
  }
  return (await response.json()) as TaskBoardFollow;
}

export async function deleteTaskBoardFollow(
  scopeKind: FollowScopeKind,
  scopeId: string,
): Promise<void> {
  const params = new URLSearchParams({ scope_kind: scopeKind, scope_id: scopeId });
  const response = await authenticatedFetch(`/v1/me/tasks/follows?${params}`, {
    method: "DELETE",
  });
  if (!response.ok && response.status !== 204) {
    throw new Error(`Unfollow failed (${response.status})`);
  }
}

export async function dismissTaskBoardFollowNotice(noticeId: string): Promise<void> {
  const params = new URLSearchParams({ notice_id: noticeId });
  const response = await authenticatedFetch(`/v1/me/tasks/follows?${params}`, {
    method: "DELETE",
  });
  if (!response.ok && response.status !== 204) {
    throw new Error(`Dismiss follow notice failed (${response.status})`);
  }
}
