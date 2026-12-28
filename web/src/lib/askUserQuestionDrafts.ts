import type { ClaudeQuestion } from "./askUserQuestion";
import type { SessionMention } from "./composerMentions";
import {
  browserDraftScope,
  clearBrowserDraft,
  loadBrowserDraftAttachment,
  readBrowserDraft,
  readBrowserDraftConflict,
  removeBrowserDraftConflict,
  saveBrowserDraftAttachment,
  subscribeBrowserDraft,
  updateBrowserDraftValue,
  writeBrowserDraft,
  writeBrowserDraftConflict,
  type BrowserDraftAttachment,
  type BrowserDraftRecord,
  type BrowserDraftScope,
} from "./browserDrafts";
import { assignLabels, labelOf, restoreFileLabel } from "./composerTokens";

export interface StagedCommentBlock {
  text: string;
  files: File[];
  ids: string[];
}

/** Unsent answers on a pending AskUserQuestion card. */
export interface AskUserQuestionDraft {
  currentIndex: number;
  selections: Record<string, string | string[]>;
  customSelected: Record<string, boolean>;
  customInputs: Record<string, string>;
  /** Session tags per question id, for the custom answers whose tokens are still in the text. */
  sessionMentions?: Record<string, SessionMention[]>;
  attachments?: {
    sessionId: string;
    files: Record<string, File[]>;
    comments: Record<string, StagedCommentBlock[]>;
  };
}

type StoredAttachment = BrowserDraftAttachment & { label?: ReturnType<typeof labelOf> };

interface StoredQuestionDraft {
  signature: string;
  draft: Omit<AskUserQuestionDraft, "attachments">;
  attachments?: {
    sessionId: string;
    files: Record<string, StoredAttachment[]>;
    comments: Record<string, { text: string; ids: string[]; fileIndexes: number[] }[]>;
  };
}

interface LiveQuestionDraft {
  signature: string;
  draft: AskUserQuestionDraft;
  version: number;
  updatedAt?: number;
  tabId?: string;
}

const drafts = new Map<string, LiveQuestionDraft>();
const pendingSaves = new Map<string, number>();
const keyOf = (id: string) => `interaction:${id}` as const;
const memoryKey = (scope: BrowserDraftScope | undefined, id: string) =>
  JSON.stringify([scope?.accountId, scope?.workspaceId, id]);

export function subscribeAskUserQuestionDraft(
  scope: BrowserDraftScope,
  id: string,
  onChange: () => void,
): () => void {
  return subscribeBrowserDraft(scope, keyOf(id), onChange);
}

export function readAskUserQuestionDraft(
  id: string,
  scope = browserDraftScope(),
): { version: number; entry?: LiveQuestionDraft; stored?: StoredQuestionDraft } {
  const key = memoryKey(scope, id);
  const memory = drafts.get(key);
  const record = scope ? readBrowserDraft<StoredQuestionDraft>(scope, keyOf(id)) : undefined;
  const version = record?.version ?? (scope ? 0 : (memory?.version ?? 0));
  const stored = record?.value ?? undefined;
  if (
    memory?.version === version &&
    (!record || (memory.updatedAt === record.updated_at && memory.tabId === record.tab_id))
  )
    return { version, entry: memory, stored };
  if (memory) drafts.delete(key);
  return {
    version,
    stored,
    entry: stored ? { signature: stored.signature, draft: stored.draft, version } : undefined,
  };
}

export async function restoreQuestionDraftAttachments(
  scope: BrowserDraftScope,
  stored: StoredQuestionDraft["attachments"],
): Promise<{ attachments: AskUserQuestionDraft["attachments"]; missing: string[] }> {
  if (!stored) return { attachments: undefined, missing: [] };
  const missing: string[] = [];
  const files: Record<string, File[]> = {};
  const comments: Record<string, StagedCommentBlock[]> = {};
  await Promise.all(
    Object.entries(stored.files).map(async ([key, descriptors]) => {
      const loaded = await Promise.all(
        descriptors.map(async (descriptor) => {
          const file = await loadBrowserDraftAttachment(scope, descriptor);
          if (!file) missing.push(descriptor.name);
          else restoreFileLabel(file, descriptor.label);
          return file;
        }),
      );
      files[key] = loaded.filter((file): file is File => file !== undefined);
      assignLabels(files[key], []);
      comments[key] = (stored.comments[key] ?? []).flatMap(({ text, ids, fileIndexes }) => {
        const commentFiles = fileIndexes.map((index) => loaded[index]);
        return commentFiles.every((file): file is File => file !== undefined)
          ? [{ text, ids, files: commentFiles }]
          : [];
      });
    }),
  );
  for (const [key, entries] of Object.entries(stored.comments)) {
    if (!(key in stored.files))
      comments[key] = entries.map(({ text, ids }) => ({ text, ids, files: [] }));
  }
  return { attachments: { sessionId: stored.sessionId, files, comments }, missing };
}

function storedDraft(
  signature: string,
  { attachments, ...draft }: AskUserQuestionDraft,
  descriptorOf: (file: File) => BrowserDraftAttachment,
): StoredQuestionDraft {
  return {
    signature,
    draft,
    ...(attachments
      ? {
          attachments: {
            sessionId: attachments.sessionId,
            files: Object.fromEntries(
              Object.entries(attachments.files).map(([key, files]) => [
                key,
                files.map((file) => ({ ...descriptorOf(file), label: labelOf(file) })),
              ]),
            ),
            comments: Object.fromEntries(
              Object.entries(attachments.comments).map(([key, comments]) => [
                key,
                comments.map(({ text, ids, files }) => ({
                  text,
                  ids,
                  fileIndexes: files.map((file) => (attachments.files[key] ?? []).indexOf(file)),
                })),
              ]),
            ),
          },
        }
      : {}),
  };
}

const missingBlob = (file: File) => ({ name: file.name, size: file.size, blob_key: null });

/**
 * Identity of a question list for draft matching: only the fields a draft's
 * answers depend on, so the structured payload and the parsed content
 * preview of the same prompt match despite key order or optional fields.
 */
export function askUserQuestionSignature(questions: ClaudeQuestion[]): string {
  return JSON.stringify(
    questions.map((question) => [
      question.id ?? "",
      question.question,
      Boolean(question.multiSelect),
      Boolean(question.isSecret),
      question.isOther !== false,
      question.isSecret ? Boolean(question.textInput) : (question.textInput?.default ?? null),
      question.options.map((option) => option.label),
    ]),
  );
}

/** Saved draft for this card; only restored when the questions are unchanged. */
export function getAskUserQuestionDraft(
  elicitationId: string,
  signature: string,
): AskUserQuestionDraft | undefined {
  const { entry } = readAskUserQuestionDraft(elicitationId);
  if (entry?.signature !== signature) return undefined;
  const { attachments, ...answers } = entry.draft;
  // Reuse the immutable File objects so composer tokens keep their labels.
  const clone = structuredClone(answers);
  return attachments ? { ...clone, attachments } : clone;
}

/** Remember the sanitized unsent answers and compare the active draft revision. */
export async function saveAskUserQuestionDraft(
  elicitationId: string,
  signature: string,
  draft: AskUserQuestionDraft,
  expectedVersion?: number,
  scope = browserDraftScope(),
): Promise<{ version: number; status: "saved" | "unavailable" | "conflict" }> {
  const key = memoryKey(scope, elicitationId);
  const version = expectedVersion ?? readAskUserQuestionDraft(elicitationId, scope).version;
  if (!scope) {
    const next = version + 1;
    drafts.set(key, { signature, draft, version: next });
    return { version: next, status: "saved" };
  }
  const previous = readBrowserDraft<StoredQuestionDraft>(scope, keyOf(elicitationId));
  const previousFiles = drafts.get(key)?.draft.attachments?.files;
  const descriptors = new Map<File, BrowserDraftAttachment>();
  for (const [question, files] of Object.entries(previousFiles ?? {})) {
    files.forEach((file, index) => {
      const descriptor = previous?.value?.attachments?.files[question]?.[index];
      if (descriptor) descriptors.set(file, descriptor);
    });
  }
  const value = storedDraft(signature, draft, (file) => descriptors.get(file) ?? missingBlob(file));
  pendingSaves.set(key, (pendingSaves.get(key) ?? 0) + 1);
  let result;
  try {
    result = await writeBrowserDraft(scope, keyOf(elicitationId), value, version);
  } finally {
    const remaining = pendingSaves.get(key)! - 1;
    if (remaining) pendingSaves.set(key, remaining);
    else pendingSaves.delete(key);
  }
  if (result.status === "conflict") {
    return { version: result.record.version, status: result.status };
  }
  const savedVersion = result.status === "saved" ? result.record.version : version;
  const entry = {
    signature,
    draft,
    version: savedVersion,
    updatedAt: result.status === "saved" ? result.record.updated_at : previous?.updated_at,
    tabId: result.status === "saved" ? result.record.tab_id : previous?.tab_id,
  };
  drafts.set(key, entry);
  const files = Object.values(draft.attachments?.files ?? {}).flat();
  if (result.status === "saved" && files.some((file) => !descriptors.get(file)?.blob_key)) {
    void Promise.all(
      files.map(async (file) => {
        descriptors.set(file, await saveBrowserDraftAttachment(scope, file));
      }),
    ).then(() => {
      if (drafts.get(key) !== entry || !files.some((file) => descriptors.get(file)?.blob_key))
        return;
      const withBlobs = storedDraft(
        signature,
        draft,
        (file) => descriptors.get(file) ?? missingBlob(file),
      );
      void updateBrowserDraftValue(scope, keyOf(elicitationId), withBlobs, savedVersion);
    });
  }
  return { version: savedVersion, status: result.status };
}

/**
 * Forget a card's draft once its prompt has been answered. With a
 * ``signature``, only a draft saved for those questions is dropped.
 */
export async function clearAskUserQuestionDraft(
  elicitationId: string,
  signature?: string,
  revision?: number,
  scope = browserDraftScope(),
): Promise<boolean> {
  const key = memoryKey(scope, elicitationId);
  const { version, entry, stored } = readAskUserQuestionDraft(elicitationId, scope);
  if (
    (signature !== undefined && entry?.signature !== signature) ||
    (revision !== undefined && revision !== version)
  )
    return false;
  const memory = drafts.get(key);
  // A quota failure may install a newer in-memory edit at the same storage
  // version while this clear waits for the browser lock.
  const stillCurrent = () => !pendingSaves.has(key) && drafts.get(key) === memory;
  if (!stillCurrent()) return false;
  // A memory-only edit has no persisted revision to clear when storage is unavailable.
  if (
    stored &&
    scope &&
    !(await clearBrowserDraft(scope, keyOf(elicitationId), version, stillCurrent))
  )
    return false;
  if (drafts.get(key) === memory) drafts.delete(key);
  return true;
}

export function getQuestionDraftConflict(scope: BrowserDraftScope, id: string) {
  return readBrowserDraftConflict<StoredQuestionDraft>(scope, keyOf(id))?.value;
}

export function keepQuestionDraftConflict(
  scope: BrowserDraftScope,
  id: string,
  signature: string,
  draft: AskUserQuestionDraft,
): void {
  const record = readBrowserDraft<StoredQuestionDraft>(scope, keyOf(id));
  if (!record) return;
  const conflict: BrowserDraftRecord<StoredQuestionDraft> = {
    ...record,
    value: storedDraft(signature, draft, missingBlob),
  };
  void writeBrowserDraftConflict(scope, keyOf(id), conflict);
}

export function removeQuestionDraftConflict(scope: BrowserDraftScope, id: string): void {
  void removeBrowserDraftConflict(scope, keyOf(id));
}

/** Capture before sending. Memory-only edits can share a storage revision. */
export function captureQuestionDraftAck(
  interactionId: string,
  revision: number | undefined,
  scope = browserDraftScope(),
  editor?: { draft: AskUserQuestionDraft | undefined },
) {
  const key = memoryKey(scope, interactionId);
  const version = revision ?? readAskUserQuestionDraft(interactionId, scope).version;
  const submitted = drafts.get(key);
  const belongsToEditor = !editor || !submitted || submitted.draft === editor.draft;
  return async (ack?: { interactionId?: string; revision?: number }): Promise<void> => {
    if (JSON.stringify(scope) !== JSON.stringify(browserDraftScope())) return;
    if (!belongsToEditor || drafts.get(key) !== submitted) return;
    if (
      revision !== undefined &&
      (ack?.interactionId !== interactionId || ack.revision !== revision)
    )
      return;
    await clearAskUserQuestionDraft(interactionId, undefined, version, scope);
  };
}
