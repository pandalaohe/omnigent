import { useEffect, useSyncExternalStore } from "react";
import { withBasePath } from "@/lib/basePath";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import {
  authenticatedFetch,
  getCurrentUserId,
  resolveIdentity,
  subscribeIdentity,
} from "@/lib/identity";
import { useRebasePath } from "@/lib/routing";

export function useBoardReadScope(): string {
  const viewer = useSyncExternalStore(subscribeIdentity, getCurrentUserId, () => null);
  const server = getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`;
  const mount = withBasePath(useRebasePath()("/"));
  useEffect(() => {
    if (viewer === null) void resolveIdentity();
  }, [mount, server, viewer]);
  // JSON null is the anonymous scope and cannot collide with a user ID.
  return JSON.stringify([server, mount, viewer]);
}

export async function readBoardJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = signal
    ? await authenticatedFetch(path, { signal })
    : await authenticatedFetch(path);
  if (!response.ok) throw new Error(`Task board read failed (${response.status})`);
  return response.json() as Promise<T>;
}
