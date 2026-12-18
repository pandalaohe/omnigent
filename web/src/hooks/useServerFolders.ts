import {
  QueryClient,
  QueryClientContext,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useContext } from "react";

import { authenticatedFetch } from "@/lib/identity";
import { serverFolderSettingsUrl, serverFoldersListUrl } from "@/lib/serverFolderPaths";
import { apiErrorFromResponse } from "@/lib/sessionsApi";

export type ServerFolderAccess = "none" | "read" | "write";

export interface ServerFolderAbilities {
  read: boolean;
  write: boolean;
  delete: boolean;
  manage: boolean;
}

export interface ServerFolderSummary {
  id: string;
  object: "server_folder";
  alias: string;
  abilities: ServerFolderAbilities;
  host_access: ServerFolderAccess | null;
  other_hosts: ServerFolderAccess;
  revision: number;
}

export interface ServerFolderSettings {
  object: "server_folder.settings";
  id: string;
  alias: string;
  hosts: Record<string, ServerFolderAccess>;
  other_hosts: ServerFolderAccess;
  revision: number;
  updated_at: number | null;
  updated_by: string | null;
}

export interface UpdateServerFolderSettingsInput {
  alias: string | null;
  hosts: Record<string, ServerFolderAccess>;
  other_hosts: ServerFolderAccess;
  revision: number;
}

export class ServerFolderRevisionConflictError extends Error {
  readonly currentRevision: number | null;

  constructor(message: string, currentRevision: number | null = null) {
    super(message);
    this.name = "ServerFolderRevisionConflictError";
    this.currentRevision = currentRevision;
  }
}

export async function fetchServerFolders(
  hostId?: string | null,
  signal?: AbortSignal,
): Promise<ServerFolderSummary[]> {
  const res = await authenticatedFetch(
    serverFoldersListUrl(hostId),
    signal ? { signal } : undefined,
  );
  if (res.status === 404) return [];
  if (!res.ok) throw await apiErrorFromResponse(res);
  const json = (await res.json()) as { data?: unknown };
  return Array.isArray(json.data) ? (json.data as ServerFolderSummary[]) : [];
}

const NO_QUERY_CLIENT = new QueryClient();

export function useServerFolders(hostId?: string | null, enabled = true) {
  const client = useContext(QueryClientContext);
  return useQuery(
    {
      queryKey: ["server-folders", hostId ?? "all"],
      queryFn: ({ signal }) => fetchServerFolders(hostId, signal),
      enabled: Boolean(client) && enabled,
      retry: false,
      staleTime: 30_000,
    },
    client ?? NO_QUERY_CLIENT,
  );
}

export async function fetchServerFolderSettings(
  folderId: string,
  signal?: AbortSignal,
): Promise<ServerFolderSettings> {
  const res = await authenticatedFetch(
    serverFolderSettingsUrl(folderId),
    signal ? { signal } : undefined,
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ServerFolderSettings;
}

export function useServerFolderSettings(folderId: string | null | undefined, enabled = true) {
  return useQuery({
    queryKey: ["server-folder-settings", folderId ?? ""],
    queryFn: ({ signal }) => {
      if (!folderId) throw new Error("Missing folder id");
      return fetchServerFolderSettings(folderId, signal);
    },
    enabled: Boolean(folderId) && enabled,
    retry: false,
  });
}

export async function updateServerFolderSettings(
  folderId: string,
  input: UpdateServerFolderSettingsInput,
): Promise<ServerFolderSettings> {
  const res = await authenticatedFetch(serverFolderSettingsUrl(folderId), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (res.status === 409) {
    const body = (await res.json().catch(() => null)) as {
      detail?: { message?: string; revision?: number; current_revision?: number } | string;
    } | null;
    const detail = body?.detail;
    const message =
      typeof detail === "string"
        ? detail
        : (detail?.message ?? "Shared folder settings changed concurrently.");
    const revision =
      typeof detail === "object" && detail !== null
        ? (detail.current_revision ?? detail.revision ?? null)
        : null;
    throw new ServerFolderRevisionConflictError(message, revision);
  }
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ServerFolderSettings;
}

export function useUpdateServerFolderSettings(folderId: string | null | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: UpdateServerFolderSettingsInput) => {
      if (!folderId) throw new Error("Missing folder id");
      return updateServerFolderSettings(folderId, input);
    },
    onSuccess: (updated) => {
      queryClient.setQueryData(["server-folder-settings", updated.id], updated);
      void queryClient.invalidateQueries({ queryKey: ["server-folders"] });
    },
  });
}
