import { authenticatedFetch } from "@/lib/identity";

export interface FileCommit {
  commit: string;
  subject: string;
  /** Commit time, seconds since the epoch. */
  time: number;
}

interface FileContent {
  encoding?: "utf-8";
  content?: string;
  /** Too large to send; only its size is known. */
  truncated?: boolean;
  /** Not UTF-8 text; its bytes are not sent. */
  binary?: boolean;
}

/** A file's state on its host, from `GET /v1/hosts/{id}/file-state`. */
export type FileState = FileContent &
  (
    | { state: "present"; path: string; type: "file" | "directory" | "other"; bytes: number | null }
    | {
        state: "removed";
        path: string;
        version: { commit: string; bytes: number };
        /** Null when only the working copy lost the file. */
        removed_by: FileCommit | null;
      }
    | { state: "gone"; path: string; reason: "no_repository" | "no_history" }
  );

/** Why the host could not answer: offline, too old, or another failure. */
export class FileStateError extends Error {
  readonly kind: "offline" | "update" | "failed";

  constructor(kind: "offline" | "update" | "failed", message: string) {
    super(message);
    this.kind = kind;
  }
}

/** Ask the host once where a file stands; `content` also reads it (or its last Git version). */
export async function fetchFileState(
  hostId: string,
  path: string,
  { content = false, signal }: { content?: boolean; signal?: AbortSignal } = {},
): Promise<FileState> {
  const query = new URLSearchParams({ path, ...(content ? { content: "true" } : {}) });
  const response = await authenticatedFetch(
    `/v1/hosts/${encodeURIComponent(hostId)}/file-state?${query}`,
    { signal },
  );
  if (response.ok) return (await response.json()) as FileState;
  const body = (await response.json().catch(() => ({}))) as {
    detail?: unknown;
    error?: { message?: unknown };
  };
  const detail = typeof body.detail === "string" ? body.detail : "";
  if (response.status === 409 && detail.startsWith("host_update_required")) {
    throw new FileStateError("update", detail);
  }
  if (response.status === 409) throw new FileStateError("offline", detail);
  throw new FileStateError("failed", detail || `${response.status} ${response.statusText}`);
}
