import { useSyncExternalStore } from "react";
import { mergeTaggedDrafts, readTaggedMentions, type TaggedMentions } from "./composerMentions";
import {
  appendReplyDraft,
  readComposerDraft,
  restoreReplyDraft,
  serializeReplyDraft,
  snapshotReplyDraft,
  type ComposerDraft,
} from "./replyDraft";
import type { Comment } from "@/hooks/useComments";
import { isLocalReviewComment } from "./localReviewComments";
import {
  browserDraftFromThisTab,
  browserDraftScope,
  clearBrowserDraft,
  clearBrowserDraftScope,
  collectSettledBrowserDrafts,
  listBrowserDraftKeys,
  loadBrowserDraftAttachment,
  moveBrowserDraft,
  readBrowserDraft,
  readBrowserDraftConflict,
  removeBrowserDraftConflict,
  saveBrowserDraftAttachment,
  settleBrowserDraft,
  subscribeBrowserDraftScope,
  subscribeBrowserDrafts,
  updateBrowserDraftValue,
  writeBrowserDraft,
  writeBrowserDraftConflict,
  type BrowserDraftAttachment,
  type BrowserDraftKey,
  type BrowserDraftRecord,
  type BrowserDraftScope,
  type BrowserDraftWrite,
} from "./browserDrafts";
import { isTempConvId } from "./tempConversationId";

export interface SessionDraft extends ComposerDraft {
  files: File[];
  /** Files and sessions tagged with "@", so restored tokens still expand on send. */
  mentions?: TaggedMentions;
  reviewComments?: Comment[];
  queuedViewingDismissed?: boolean;
}

type StoredDraft = Omit<SessionDraft, "files" | "reviewComments"> & {
  attachments: BrowserDraftAttachment[];
  review_comments?: Comment[];
};

interface DraftState {
  draft: SessionDraft | undefined;
  version: number;
  missingFiles: string[];
  missingAttachments: BrowserDraftAttachment[];
  conflicted: boolean;
  unavailable: boolean;
  moved?: boolean;
}

export interface SessionDraftSubmission {
  scope: BrowserDraftScope | undefined;
  key: BrowserDraftKey;
  version: number;
  memoryRevision?: number;
  ready?: Promise<BrowserDraftWrite<StoredDraft> | undefined>;
}

const SESSION_DRAFTS_KEY = "omnigent.sessionDrafts";
const listeners = new Set<() => void>();
const retiredDraftIds = new Set<string>();
const sessionDrafts = new Map<string, DraftState>();
const conflicts = new Map<string, SessionDraft>();
const pendingSubmissions = new Map<string, SessionDraftSubmission>();
const localDraftVersions = new Map<string, number>();
const pendingWrites = new Map<
  string,
  {
    version: number;
    result: Promise<BrowserDraftWrite<StoredDraft> | undefined>;
  }
>();
const draftIds = new Set<string>();
let draftIdsSnapshot: string | undefined;
let draftIdsInitialized = false;
let stopWatchingScope: (() => void) | undefined;
let fileMetadata = new WeakMap<File, BrowserDraftAttachment>();
const emptyDraftState: DraftState = {
  draft: undefined,
  version: 0,
  missingFiles: [],
  missingAttachments: [],
  conflicted: false,
  unavailable: false,
};
let activeScope: BrowserDraftScope | undefined;
let scopedLegacy: Record<string, unknown> | undefined;
let collectedScope = "";
// How many times this tab has written each id's draft, emptied ones included.
const draftRevisions = new Map<string, number>();

function noteDraftWrite(conversationId: string): void {
  draftRevisions.set(conversationId, (draftRevisions.get(conversationId) ?? 0) + 1);
}

function legacyEntries(): Record<string, unknown> {
  if (typeof window === "undefined") return {};
  try {
    const raw: unknown = JSON.parse(window.sessionStorage.getItem(SESSION_DRAFTS_KEY) ?? "{}");
    return typeof raw === "object" && raw !== null && !Array.isArray(raw)
      ? (raw as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function sameScope(
  first: BrowserDraftScope | undefined,
  second: BrowserDraftScope | undefined,
): boolean {
  return first?.accountId === second?.accountId && first?.workspaceId === second?.workspaceId;
}

function currentScope(): BrowserDraftScope | undefined {
  const scope = browserDraftScope();
  if (!sameScope(scope, activeScope)) {
    // Nothing left in an old editor or temporary session may become a new user's draft.
    sessionDrafts.clear();
    conflicts.clear();
    pendingSubmissions.clear();
    retiredDraftIds.clear();
    draftRevisions.clear();
    localDraftVersions.clear();
    pendingWrites.clear();
    resetDraftIds();
    scopedLegacy = undefined;
    fileMetadata = new WeakMap();
    activeScope = scope;
    stopWatchingScope?.();
    stopWatchingScope = scope && subscribeBrowserDrafts(scope, receiveStorageChange);
  }
  return scope;
}

function draftKey(id: string): BrowserDraftKey {
  return `segment:${id}`;
}

function readDraft(id: string, entry: unknown): SessionDraft | undefined {
  const draft = readComposerDraft(entry);
  const mentions =
    typeof entry === "object" && entry !== null
      ? readTaggedMentions((entry as { mentions?: unknown }).mentions)
      : undefined;
  const rawComments =
    entry && typeof entry === "object"
      ? "review_comments" in entry
        ? entry.review_comments
        : "reviewComments" in entry
          ? entry.reviewComments
          : undefined
      : undefined;
  const reviewComments = Array.isArray(rawComments)
    ? rawComments.filter(
        (comment) => isLocalReviewComment(comment) && comment.conversation_id === id,
      )
    : [];
  const queuedViewingDismissed =
    entry && typeof entry === "object" && "queuedViewingDismissed" in entry
      ? entry.queuedViewingDismissed
      : undefined;
  if (draft)
    return {
      ...draft,
      files: [],
      ...(mentions ? { mentions } : {}),
      ...(reviewComments.length ? { reviewComments } : {}),
      ...(typeof queuedViewingDismissed === "boolean" ? { queuedViewingDismissed } : {}),
    };
  return undefined;
}

function singleUserLegacyEntries(scope: BrowserDraftScope): Record<string, unknown> {
  // The pre-upgrade key never recorded an owner. The server reserves "local"
  // for single-user mode, so a named account can never claim that content.
  return scope.accountId === "local" ? (scopedLegacy ??= legacyEntries()) : {};
}

function takeLegacyDraft(id: string, scope: BrowserDraftScope): SessionDraft | undefined {
  const entries = singleUserLegacyEntries(scope);
  if (!(id in entries)) return undefined;
  const draft = readDraft(id, entries[id]);
  return draft && (draft.text !== "" || draft.reviewComments?.length) ? draft : undefined;
}

function removeLegacyEntry(id: string, scope: BrowserDraftScope): void {
  if (!sameScope(scope, currentScope())) return;
  const entries = singleUserLegacyEntries(scope);
  try {
    Reflect.deleteProperty(entries, id);
    if (Object.keys(entries).length === 0) {
      window.sessionStorage.removeItem(SESSION_DRAFTS_KEY);
    } else window.sessionStorage.setItem(SESSION_DRAFTS_KEY, JSON.stringify(entries));
  } catch {
    // The new scoped record is already durable.
  }
}

function serializeDraft(draft: SessionDraft, attachments: BrowserDraftAttachment[]): StoredDraft {
  const { files: _files, reviewComments, ...stored } = draft;
  return { ...stored, review_comments: reviewComments, attachments };
}

function adoptDraft(
  id: string,
  scope: BrowserDraftScope,
  record: BrowserDraftRecord<StoredDraft>,
): DraftState {
  const draft =
    record.value === null || record.settled_at ? undefined : readDraft(id, record.value);
  const attachments = draft ? (record.value?.attachments ?? []) : [];
  const state: DraftState = {
    ...emptyDraftState,
    draft,
    version: record.version,
    missingFiles: attachments.map((file) => file.name),
    missingAttachments: attachments,
    conflicted: conflicts.has(id) || !!readBrowserDraftConflict(scope, draftKey(id)),
    moved: !!record.moved_to || !!record.settled_at,
  };
  cacheDraft(id, state);
  if (draft && attachments.length) {
    void Promise.all(
      attachments.map((attachment) => loadBrowserDraftAttachment(scope, attachment)),
    ).then((files) => {
      if (!sameScope(scope, currentScope()) || sessionDrafts.get(id) !== state) return;
      const restored = files.flatMap((file, index) => {
        if (!file) return [];
        fileMetadata.set(file, attachments[index]);
        return [file];
      });
      const missingAttachments = attachments.filter((_, index) => !files[index]);
      cacheDraft(id, {
        ...state,
        draft: { ...draft, files: restored },
        missingFiles: missingAttachments.map((attachment) => attachment.name),
        missingAttachments,
      });
      notifyListeners();
    });
  }
  return state;
}

function draftState(id: string): DraftState {
  const scope = currentScope();
  const cached = sessionDrafts.get(id);
  if (cached || !scope || isTempConvId(id) || retiredDraftIds.has(id))
    return cached ?? emptyDraftState;
  const record = readBrowserDraft<StoredDraft>(scope, draftKey(id));
  if (record) return adoptDraft(id, scope, record);
  const legacy = takeLegacyDraft(id, scope);
  if (legacy) {
    const state = { ...emptyDraftState, draft: legacy, version: 1 };
    cacheDraft(id, state);
    const write = writeDraft(id, scope, state, 0, []);
    void write.then((result) => {
      if (result?.status === "saved") removeLegacyEntry(id, scope);
    });
    return state;
  }
  cacheDraft(id, emptyDraftState);
  return emptyDraftState;
}

function rememberConflict(
  id: string,
  scope: BrowserDraftScope,
  draft: SessionDraft,
  version: number,
): void {
  if (!draft.text && draft.files.length === 0 && !draft.reviewComments?.length) return;
  conflicts.set(id, draft);
  void writeBrowserDraftConflict(scope, draftKey(id), {
    version,
    updated_at: Date.now(),
    tab_id: "",
    value: serializeDraft(draft, draft.files.map(attachmentMetadata)),
  });
}

function attachmentMetadata(file: File): BrowserDraftAttachment {
  return fileMetadata.get(file) ?? { name: file.name, size: file.size, blob_key: null };
}

subscribeBrowserDraftScope(() => {
  currentScope();
  notifyListeners();
});

function resetDraftIds(): void {
  draftIds.clear();
  draftIdsInitialized = false;
  draftIdsSnapshot = undefined;
}

function hasDraftContent(state: DraftState): boolean {
  const draft = state.draft;
  return (
    !!draft &&
    (draft.text.trim() !== "" ||
      draft.files.length > 0 ||
      state.missingFiles.length > 0 ||
      !!draft.reviewComments?.length)
  );
}

function cacheDraft(id: string, state: DraftState): void {
  sessionDrafts.set(id, state);
  indexDraft(id, hasDraftContent(state));
}

function indexDraft(id: string, hasDraft: boolean): void {
  if (draftIds.has(id) === hasDraft) return;
  if (hasDraft) draftIds.add(id);
  else draftIds.delete(id);
  draftIdsSnapshot = undefined;
}

function receiveStorageChange(key: string | null): void {
  const scope = currentScope();
  if (!scope) return;
  if (key === null) {
    sessionDrafts.clear();
    scopedLegacy = undefined;
    conflicts.clear();
    localDraftVersions.clear();
    resetDraftIds();
  } else if (key.startsWith("segment:")) {
    const id = key.slice("segment:".length);
    if (pendingWrites.has(id)) return;
    const cached = sessionDrafts.get(id);
    const record = readBrowserDraft<StoredDraft>(scope, draftKey(id));
    if (!cached) indexDraft(id, hasStoredDraft(record));
    else if (!record) cacheDraft(id, emptyDraftState);
    else if (cached.version !== record.version) {
      if (
        cached?.draft &&
        cached.version === localDraftVersions.get(id) &&
        record.tab_id &&
        !browserDraftFromThisTab(record)
      ) {
        rememberConflict(id, scope, cached.draft, cached.version);
      }
      adoptDraft(id, scope, record);
    } else if (
      !browserDraftFromThisTab(record) &&
      cached.missingAttachments.some((missing) =>
        record.value?.attachments?.some(
          (attachment) =>
            attachment.name === missing.name &&
            attachment.size === missing.size &&
            attachment.blob_key &&
            attachment.blob_key !== missing.blob_key,
        ),
      )
    ) {
      adoptDraft(id, scope, record);
    }
  } else if (key.startsWith("conflict/segment:")) {
    const id = key.slice("conflict/segment:".length);
    const cached = sessionDrafts.get(id);
    if (!cached) return;
    const conflicted = conflicts.has(id) || !!readBrowserDraftConflict(scope, draftKey(id));
    if (conflicted === cached.conflicted) return;
    cacheDraft(id, { ...cached, conflicted });
  } else return;
  notifyListeners();
}

function hasStoredDraft(record: BrowserDraftRecord<StoredDraft> | undefined): boolean {
  if (!record?.value || record.settled_at) return false;
  const value = record.value;
  return value.text.trim() !== "" || !!value.attachments?.length || !!value.review_comments?.length;
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Call `listener` after any session draft is written, so it can compare the draft it holds. */
export function subscribeSessionDrafts(listener: () => void): () => void {
  return subscribe(listener);
}

function notifyListeners(): void {
  for (const listener of listeners) listener();
}

export function getSessionDraft(conversationId: string): SessionDraft | undefined {
  return draftState(conversationId).draft;
}

export function setSessionDraft(
  conversationId: string,
  draft: SessionDraft,
  expectedVersion?: number,
): void {
  const scope = currentScope();
  if (retiredDraftIds.has(conversationId)) return;
  noteDraftWrite(conversationId);
  const previous = draftState(conversationId);
  if (previous.moved) return;
  const reviewComments = draft.reviewComments ?? previous.draft?.reviewComments;
  const value =
    draft.text === "" && draft.files.length === 0 && !reviewComments?.length
      ? undefined
      : { ...draft, ...(reviewComments ? { reviewComments } : {}) };
  if (!scope || isTempConvId(conversationId)) {
    cacheDraft(conversationId, { ...emptyDraftState, draft: value });
    notifyListeners();
    return;
  }
  const key = draftKey(conversationId);
  const version = expectedVersion ?? previous.version;
  const currentFiles = draft.files.map(attachmentMetadata);
  const missingAttachments = value
    ? previous.missingAttachments.filter(
        (missing) =>
          !currentFiles.some((file) => file.name === missing.name && file.size === missing.size),
      )
    : [];
  const attachments = [...currentFiles, ...missingAttachments];
  const state: DraftState = {
    draft: value,
    version: version + 1,
    missingFiles: missingAttachments.map((file) => file.name),
    missingAttachments,
    conflicted: previous.conflicted,
    unavailable: false,
  };
  cacheDraft(conversationId, state);
  const write = writeDraft(conversationId, scope, state, version, attachments);
  if (value && currentFiles.some((file) => file.blob_key === null)) {
    void Promise.all(
      value.files.map(async (file) => {
        const info = fileMetadata.get(file) ?? (await saveBrowserDraftAttachment(scope, file));
        fileMetadata.set(file, info);
        return info;
      }),
    ).then(async (stored) => {
      if ((await write)?.status !== "saved") return;
      if (!sameScope(scope, currentScope()) || sessionDrafts.get(conversationId) !== state) return;
      const missingFiles = [
        ...stored.filter((file) => file.blob_key === null),
        ...missingAttachments,
      ].map((file) => file.name);
      // Keep the submitted revision valid when only its blob metadata is completed.
      const updated = await updateBrowserDraftValue(
        scope,
        key,
        serializeDraft(value, [...stored, ...missingAttachments]),
        state.version,
      );
      if (!sameScope(scope, currentScope()) || sessionDrafts.get(conversationId) !== state) return;
      cacheDraft(conversationId, { ...state, missingFiles, unavailable: !updated });
      notifyListeners();
    });
  }
  notifyListeners();
}

function writeDraft(
  id: string,
  scope: BrowserDraftScope,
  state: DraftState,
  expectedVersion: number,
  attachments: BrowserDraftAttachment[],
): Promise<BrowserDraftWrite<StoredDraft> | undefined> {
  const earlier = pendingWrites.get(id);
  const result = (async () => {
    const prior = await earlier?.result;
    if (!sameScope(scope, currentScope())) return undefined;
    if (earlier?.version === expectedVersion && prior?.status === "unavailable") return prior;
    // A predicted version belongs to this editor only if its prior write won.
    const preserveOnly = earlier?.version === expectedVersion && prior?.status !== "saved";
    return writeBrowserDraft(
      scope,
      draftKey(id),
      state.draft ? serializeDraft(state.draft, attachments) : null,
      expectedVersion,
      preserveOnly,
    );
  })();
  const pending = { version: state.version, result };
  pendingWrites.set(id, pending);
  void result.then((written) => {
    if (!sameScope(scope, currentScope()) || pendingWrites.get(id) !== pending) return;
    pendingWrites.delete(id);
    if (!written) return;
    if (written.status === "saved") {
      localDraftVersions.set(id, state.version);
      // A later tab may already have written while this transaction settled.
      const current = readBrowserDraft<StoredDraft>(scope, draftKey(id));
      if (current && current.version !== state.version) {
        if (state.draft && current.tab_id) rememberConflict(id, scope, state.draft, state.version);
        adoptDraft(id, scope, current);
      }
    } else if (written.status === "conflict") {
      const winner = readBrowserDraft<StoredDraft>(scope, draftKey(id)) ?? written.record;
      if (state.draft && winner.tab_id && expectedVersion >= (winner.clear_generation ?? 0)) {
        conflicts.set(id, state.draft);
      }
      adoptDraft(id, scope, winner);
    } else {
      cacheDraft(id, { ...state, version: written.record.version - 1, unavailable: true });
    }
    notifyListeners();
  });
  return result;
}

/** Replace a session draft's tags, keeping its text, attachments and review comments. */
export function setSessionMentions(
  conversationId: string,
  mentions: TaggedMentions | undefined,
): void {
  const tagged = mentions && (mentions.files.length > 0 || mentions.sessions.length > 0);
  const draft = getSessionDraft(conversationId) ?? { text: "", files: [] };
  setSessionDraft(conversationId, { ...draft, mentions: tagged ? mentions : undefined });
}

/** Remove a draft and ignore any late cleanup write for the retired id. */
export function retireSessionDraft(conversationId: string): SessionDraft | undefined {
  const scope = currentScope();
  const state = draftState(conversationId);
  retiredDraftIds.add(conversationId);
  if (state.draft === undefined) return undefined;
  if (scope && !isTempConvId(conversationId)) {
    const pending = pendingWrites.get(conversationId);
    if (pending) {
      void pending.result.then((result) => {
        if (result?.status === "saved")
          return clearBrowserDraft(scope, draftKey(conversationId), result.record.version);
        return undefined;
      });
    } else void clearBrowserDraft(scope, draftKey(conversationId), state.version);
  }
  cacheDraft(conversationId, emptyDraftState);
  notifyListeners();
  return state.draft;
}

/** Merge a failed temporary session's unsent input back into its source draft. */
export function recoverFailedSessionDraft<
  T extends { message: string; files: File[]; mentions?: TaggedMentions },
>(originalDraft: T, temporaryConversationId?: string): T {
  if (temporaryConversationId === undefined) return originalDraft;
  const temporaryDraft = retireSessionDraft(temporaryConversationId);
  if (temporaryDraft === undefined) return originalDraft;
  // The two composers allocate tokens independently; reconcile them so a shared
  // token can't make one draft's tag expand to the other's target.
  const merged = mergeTaggedDrafts(originalDraft.mentions, temporaryDraft);
  const message = [originalDraft.message, merged.text]
    .filter((part) => part.trim() !== "")
    .join("\n\n");
  return {
    ...originalDraft,
    message,
    files: [...originalDraft.files, ...temporaryDraft.files],
    ...(merged.mentions ? { mentions: merged.mentions } : {}),
  };
}

/** Move an unsent draft when a temporary conversation receives its real id. */
export function promoteSessionDraft(
  temporaryConversationId: string,
  conversationId: string,
): SessionDraft | undefined {
  const draft = retireSessionDraft(temporaryConversationId);
  if (draft === undefined) return undefined;
  setSessionDraft(conversationId, draft);
  return draft;
}

/** Move draft A to B only after the caller has a committed succession edge. */
export async function carrySessionDraft(from: string, to: string): Promise<void> {
  const scope = currentScope();
  if (!scope) return;
  await Promise.all([pendingWrites.get(from)?.result, pendingWrites.get(to)?.result]);
  if (!sameScope(scope, currentScope())) return;
  const source = draftState(from);
  const destination = draftState(to);
  const moved = await moveBrowserDraft<StoredDraft>(
    scope,
    draftKey(from),
    draftKey(to),
    (incoming, current) => {
      const incomingComments = incoming.review_comments?.map((comment) => ({
        ...comment,
        conversation_id: to,
      }));
      if (!current) return { ...incoming, review_comments: incomingComments };
      const merged = mergeTaggedDrafts(current.mentions, incoming);
      const combined = appendReplyDraft(
        restoreReplyDraft(current.text, current.replyDraft),
        restoreReplyDraft(merged.text, incoming.replyDraft),
      );
      return {
        ...current,
        text: serializeReplyDraft(combined),
        replyDraft: snapshotReplyDraft(combined),
        mentions: merged.mentions,
        attachments: [...current.attachments, ...incoming.attachments],
        review_comments: [...(current.review_comments ?? []), ...(incomingComments ?? [])],
      };
    },
  );
  if (!moved || !source.draft || !sameScope(scope, currentScope())) return;
  const toKey = draftKey(to);
  const persisted = readBrowserDraft<StoredDraft>(scope, toKey);
  if (
    persisted?.value &&
    !pendingWrites.has(to) &&
    persisted.version === moved.destinationVersion
  ) {
    const persistedDraft = readDraft(to, persisted.value);
    const files = [...(destination.draft?.files ?? []), ...source.draft.files];
    cacheDraft(to, {
      ...emptyDraftState,
      draft: {
        text: persisted.value.text,
        ...persistedDraft,
        files,
      },
      version: persisted.version,
      missingFiles: [...destination.missingFiles, ...source.missingFiles],
      missingAttachments: [...destination.missingAttachments, ...source.missingAttachments],
    });
    if (files.length > 0) {
      void Promise.all(files.map((file) => saveBrowserDraftAttachment(scope, file))).then(
        async (attachments) => {
          attachments.forEach((info, index) => fileMetadata.set(files[index], info));
          const state = sessionDrafts.get(to);
          if (!sameScope(scope, currentScope()) || state?.version !== persisted.version) return;
          const pending = persisted.value?.attachments ?? [];
          const saved =
            attachments.length === pending.length
              ? await updateBrowserDraftValue(
                  scope,
                  toKey,
                  { ...persisted.value!, attachments },
                  state.version,
                )
              : true;
          if (!sameScope(scope, currentScope()) || sessionDrafts.get(to) !== state) return;
          cacheDraft(to, {
            ...state,
            missingFiles: attachments.flatMap((item) =>
              item.blob_key === null ? [item.name] : [],
            ),
            unavailable: !saved,
          });
          notifyListeners();
        },
      );
    }
  }
  notifyListeners();
}

export async function carryConfirmedSessionDrafts(
  scope: BrowserDraftScope,
  segments: readonly { id: string; edge_committed_at: number | null }[],
): Promise<void> {
  if (!sameScope(scope, currentScope())) return;
  // Each successor becomes the next source, so copy oldest to newest in order.
  await segments.reduceRight(async (previous, source, index) => {
    await previous;
    if (index && source.edge_committed_at != null && sameScope(scope, currentScope()))
      await carrySessionDraft(source.id, segments[index - 1].id);
  }, Promise.resolve());
}

export function sessionDraftSubmission(id: string): SessionDraftSubmission | undefined {
  const scope = currentScope();
  const state = draftState(id);
  return state.draft
    ? {
        scope,
        key: draftKey(id),
        version: state.version,
        memoryRevision: sessionDraftRevision(id),
        ready: pendingWrites.get(id)?.result,
      }
    : undefined;
}

export function trackSessionDraftSubmission(
  stableId: string,
  submission: SessionDraftSubmission | undefined,
): void {
  if (submission) pendingSubmissions.set(stableId, submission);
}

export async function acknowledgeSessionDraftSubmission(stableId: string): Promise<void> {
  const submission = pendingSubmissions.get(stableId);
  if (!submission) return;
  pendingSubmissions.delete(stableId);
  const written = submission.ready ? await submission.ready : undefined;
  if (!sameScope(submission.scope, currentScope())) return;
  if (written?.status === "conflict") return;
  const id = submission.key.slice("segment:".length);
  const cached = sessionDrafts.get(id);
  if (
    submission.scope &&
    !isTempConvId(id) &&
    written?.status !== "unavailable" &&
    !cached?.unavailable
  ) {
    await clearBrowserDraft(submission.scope, submission.key, submission.version);
  } else {
    if (!cached || sessionDraftRevision(id) !== submission.memoryRevision) return;
    if (submission.scope) void clearBrowserDraft(submission.scope, submission.key, cached.version);
    cacheDraft(id, { ...cached, draft: undefined, missingFiles: [], missingAttachments: [] });
    notifyListeners();
  }
}

export function forgetSessionDraftSubmission(stableId: string): void {
  pendingSubmissions.delete(stableId);
}

export function useSessionDraftState(conversationId: string | null): DraftState {
  return useSyncExternalStore(
    subscribe,
    () => (conversationId ? draftState(conversationId) : emptyDraftState),
    () => emptyDraftState,
  );
}

export function getSessionDraftState(conversationId: string): DraftState {
  return draftState(conversationId);
}

export function restoreSessionDraftConflict(conversationId: string): SessionDraft | undefined {
  const scope = currentScope();
  if (!scope) return undefined;
  const key = draftKey(conversationId);
  const stored = readBrowserDraftConflict<StoredDraft>(scope, key);
  const draft = conflicts.get(conversationId) ?? readDraft(conversationId, stored?.value);
  if (!draft) return undefined;
  setSessionDraft(conversationId, draft);
  void pendingWrites.get(conversationId)?.result.then(async (result) => {
    if (result?.status !== "saved" || !sameScope(scope, currentScope())) return;
    if (conflicts.get(conversationId) === draft) conflicts.delete(conversationId);
    if (stored) await removeBrowserDraftConflict(scope, key, stored);
    if (!sameScope(scope, currentScope())) return;
    const state = draftState(conversationId);
    const conflicted = conflicts.has(conversationId) || !!readBrowserDraftConflict(scope, key);
    cacheDraft(conversationId, { ...state, conflicted });
    notifyListeners();
  });
  return draft;
}

export function compactSessionDrafts(): void {
  const scope = currentScope();
  if (!scope || collectedScope === JSON.stringify(scope)) return;
  collectedScope = JSON.stringify(scope);
  void collectSettledBrowserDrafts(scope);
}

export function markSessionDraftDeleted(conversationId: string): void {
  const scope = currentScope();
  if (scope) void settleBrowserDraft(scope, draftKey(conversationId));
}

export async function clearCurrentBrowserDrafts(scope: BrowserDraftScope): Promise<boolean> {
  if (!sameScope(scope, currentScope())) return false;
  if (scope.accountId === "local") {
    try {
      window.sessionStorage.removeItem(SESSION_DRAFTS_KEY);
      scopedLegacy = undefined;
    } catch {
      return false;
    }
  }
  const cleared = await clearBrowserDraftScope(scope);
  notifyListeners();
  return cleared;
}

/**
 * Whether this tab has written *conversationId*'s draft, even one the user
 * then emptied, as opposed to never having touched it.
 */
export function sessionDraftWasWritten(conversationId: string): boolean {
  return draftRevisions.has(conversationId);
}

/**
 * How many times this tab has written *conversationId*'s draft; an unchanged
 * count means nothing has written it since.
 */
export function sessionDraftRevision(conversationId: string): number {
  return draftRevisions.get(conversationId) ?? 0;
}

export function hasSessionDraft(conversationId: string): boolean {
  return hasDraftContent(draftState(conversationId));
}

const NO_REVIEW_COMMENTS: Comment[] = [];

export function useSessionReviewComments(conversationId: string | null): Comment[] {
  return useSyncExternalStore(
    subscribe,
    () =>
      (conversationId ? getSessionDraft(conversationId)?.reviewComments : undefined) ??
      NO_REVIEW_COMMENTS,
    () => NO_REVIEW_COMMENTS,
  );
}

/** The session draft's tags, re-rendering the caller when they change. */
export function useSessionMentions(conversationId: string | null): TaggedMentions | undefined {
  return useSyncExternalStore(
    subscribe,
    () => (conversationId ? getSessionDraft(conversationId)?.mentions : undefined),
    () => undefined,
  );
}

export function useHasSessionDraft(conversationId: string): boolean {
  return useSyncExternalStore(
    subscribe,
    () => hasSessionDraft(conversationId),
    () => false,
  );
}

const ignoreDrafts = () => () => {};

function draftIdsKey(): string {
  const scope = currentScope();
  if (!draftIdsInitialized) {
    draftIdsInitialized = true;
    if (scope) {
      const legacy = singleUserLegacyEntries(scope);
      const ids = new Set(Object.keys(legacy));
      for (const key of listBrowserDraftKeys(scope, "segment:"))
        ids.add(key.slice("segment:".length));
      for (const id of ids) {
        if (sessionDrafts.has(id)) continue;
        const record = readBrowserDraft<StoredDraft>(scope, draftKey(id));
        indexDraft(id, record ? hasStoredDraft(record) : !!takeLegacyDraft(id, scope));
      }
    }
  }
  return (draftIdsSnapshot ??= [...draftIds].sort().join("\n"));
}

/**
 * The ids holding a draft, as one string that changes only when a draft appears
 * or clears — so typing doesn't re-render a subscriber. Disabled: "" and no
 * subscription.
 */
export function useSessionDraftIds(enabled = true): string {
  return useSyncExternalStore(
    enabled ? subscribe : ignoreDrafts,
    enabled ? draftIdsKey : () => "",
    () => "",
  );
}

/** Clear all drafts, primarily for logout/reset flows and isolated tests. */
export async function clearSessionDrafts(): Promise<void> {
  const scope = currentScope();
  if (scope) {
    await Promise.all([...pendingWrites.values()].map(({ result }) => result));
    await Promise.all(
      listBrowserDraftKeys(scope, "segment:").map(async (key) => {
        const existing = readBrowserDraft(scope, key);
        if (existing?.value != null) await clearBrowserDraft(scope, key, existing.version);
      }),
    );
  }
  sessionDrafts.clear();
  scopedLegacy = undefined;
  resetDraftIds();
  retiredDraftIds.clear();
  draftRevisions.clear();
  if (scope?.accountId === "local") window.sessionStorage.removeItem(SESSION_DRAFTS_KEY);
  notifyListeners();
}
