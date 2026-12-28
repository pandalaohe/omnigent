import { useMemo, useSyncExternalStore } from "react";
import { durableServerScope } from "./durableServerScope";
import { getCurrentUserId, subscribeIdentity } from "./identity";
import { randomUUID } from "./randomUUID";

export interface BrowserDraftScope {
  accountId: string;
  workspaceId: string;
}

export type BrowserDraftKey = `segment:${string}` | `interaction:${string}`;

export interface BrowserDraftRecord<T> {
  version: number;
  updated_at: number;
  tab_id: string;
  value: T | null;
  moved_to?: BrowserDraftKey;
  moved_version?: number;
  clear_generation?: number;
  settled_at?: number;
  carried_from?: Partial<Record<BrowserDraftKey, number>>;
}

export interface BrowserDraftAttachment {
  name: string;
  size: number;
  blob_key: string | null;
}

export interface BrowserDraftWrite<T> {
  status: "saved" | "conflict" | "unavailable";
  record: BrowserDraftRecord<T>;
}

const tabId = randomUUID();
const listeners = new Set<(storageKey: string | null) => void>();
const scopeListeners = new Set<() => void>();
let signedOutScope: string | undefined;
const signOutKey = "omnigent.browserDraftSignOut";
const sevenDays = 7 * 24 * 60 * 60 * 1000;
const fileLimit = 50 * 1024 * 1024;
const accountLimit = 500 * 1024 * 1024;

export function browserDraftScope(
  workspaceId = durableServerScope(),
): BrowserDraftScope | undefined {
  const accountId = draftAccount();
  return accountId && workspaceId ? { accountId, workspaceId } : undefined;
}

export function useBrowserDraftScope(
  workspaceId = durableServerScope(),
): BrowserDraftScope | undefined {
  const accountId = useSyncExternalStore(subscribeBrowserDraftScope, draftAccount, () => null);
  return useMemo(
    () => (accountId && workspaceId ? { accountId, workspaceId } : undefined),
    [accountId, workspaceId],
  );
}

export function subscribeBrowserDraftScope(listener: () => void): () => void {
  const unsubscribe = subscribeIdentity(listener);
  scopeListeners.add(listener);
  return () => {
    scopeListeners.delete(listener);
    unsubscribe();
  };
}

function draftAccount(): string | null {
  const account = getCurrentUserId();
  return signedOutScope === JSON.stringify([account, durableServerScope()]) ? null : account;
}

/** Freeze the signed-out account's UI and pending saves immediately on every open tab. */
export function hideBrowserDraftsOnSignOut(): void {
  const account = getCurrentUserId();
  if (!account) return;
  signedOutScope = JSON.stringify([account, durableServerScope()]);
  for (const listener of scopeListeners) listener();
  try {
    window.localStorage.setItem(
      signOutKey,
      JSON.stringify({ scope: signedOutScope, nonce: randomUUID() }),
    );
  } catch {
    // The current document has already stopped exposing the departing account's drafts.
  }
}

function scopePrefix(scope: BrowserDraftScope): string {
  return `drafts/${encodeURIComponent(scope.accountId)}/${encodeURIComponent(scope.workspaceId)}/`;
}

function notify(storageKey: string | null): void {
  queueMicrotask(() => {
    for (const listener of listeners) listener(storageKey);
  });
}

export function browserDraftFromThisTab(record: BrowserDraftRecord<unknown>): boolean {
  return record.tab_id === tabId;
}

if (typeof window !== "undefined") {
  window.addEventListener("storage", (event) => {
    if (event.key === signOutKey && event.newValue) {
      try {
        const { scope } = JSON.parse(event.newValue) as { scope?: string };
        if (scope === JSON.stringify([getCurrentUserId(), durableServerScope()])) {
          signedOutScope = scope;
          for (const listener of scopeListeners) listener();
        }
      } catch {
        // A malformed notice cannot change the signed-in scope.
      }
      return;
    }
    if (event.key === null || event.key.startsWith("drafts/")) notify(event.key);
  });
}

export function subscribeBrowserDraft(
  scope: BrowserDraftScope,
  key: BrowserDraftKey,
  onChange: () => void,
): () => void {
  const rawKey = scopePrefix(scope) + key;
  const listener = (changed: string | null) => {
    if (changed === rawKey || changed === scopePrefix(scope) + "clear" || changed === null)
      onChange();
  };
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function subscribeBrowserDrafts(
  scope: BrowserDraftScope,
  listener: (key: string | null) => void,
): () => void {
  const prefix = scopePrefix(scope);
  const scoped = (key: string | null) => {
    if (key === null || key === prefix + "clear") listener(null);
    else if (key.startsWith(prefix)) listener(key.slice(prefix.length));
  };
  listeners.add(scoped);
  return () => listeners.delete(scoped);
}

/** Execute the localStorage read and write while holding the same cross-tab lock. */
async function mutate<T>(scope: BrowserDraftScope, operation: () => T, unavailable: T): Promise<T> {
  const apply = () => (scope.accountId === draftAccount() ? operation() : unavailable);
  try {
    if (!window.indexedDB) {
      const locks = navigator.locks;
      return locks ? await locks.request(scopePrefix(scope), apply) : unavailable;
    }
    const db = await database();
    return await new Promise<T>((resolve) => {
      const transaction = db.transaction(lockStore, "readwrite");
      const request = transaction.objectStore(lockStore).count();
      let result = unavailable;
      request.onsuccess = () => {
        try {
          result = apply();
        } catch {
          // A refused browser-storage write leaves the editor's in-memory copy intact.
        }
      };
      transaction.oncomplete = () => resolve(result);
      transaction.onabort = () => resolve(unavailable);
    });
  } catch {
    return unavailable;
  }
}

function load<T>(rawKey: string): T | undefined {
  const raw = window.localStorage.getItem(rawKey);
  return raw === null ? undefined : (JSON.parse(raw) as T);
}

function generation(scope: BrowserDraftScope): number {
  return load<number>(scopePrefix(scope) + "clear") ?? 0;
}

function current<T>(
  scope: BrowserDraftScope,
  key: BrowserDraftKey,
): BrowserDraftRecord<T> | undefined {
  const version = generation(scope);
  const record = load<BrowserDraftRecord<T>>(scopePrefix(scope) + key);
  if (
    record &&
    Number.isSafeInteger(record.version) &&
    (record.clear_generation ?? 0) === version
  ) {
    return record;
  }
  return version ? { version, updated_at: 0, tab_id: "", value: null } : undefined;
}

export function readBrowserDraft<T>(
  scope: BrowserDraftScope,
  key: BrowserDraftKey,
): BrowserDraftRecord<T> | undefined {
  try {
    return current(scope, key);
  } catch {
    return undefined;
  }
}

export function writeBrowserDraft<T>(
  scope: BrowserDraftScope,
  key: BrowserDraftKey,
  value: T | null,
  expectedVersion: number,
  preserveOnly = false,
): Promise<BrowserDraftWrite<T>> {
  const record: BrowserDraftRecord<T> = {
    version: expectedVersion + 1,
    updated_at: Date.now(),
    tab_id: tabId,
    value,
  };
  return mutate<BrowserDraftWrite<T>>(
    scope,
    () => {
      const existing = current<T>(scope, key);
      if (
        preserveOnly ||
        (existing?.version ?? 0) !== expectedVersion ||
        existing?.moved_to ||
        existing?.settled_at
      ) {
        if (
          value !== null &&
          existing?.tab_id &&
          expectedVersion >= generation(scope) &&
          !existing.settled_at
        ) {
          try {
            saveConflict(scope, key, record);
          } catch {
            // The caller still receives the conflict and retains its in-memory copy.
          }
        }
        return {
          status: "conflict",
          record: existing ?? { ...record, version: 0, value: null },
        };
      }
      const rawKey = scopePrefix(scope) + key;
      const next = {
        ...record,
        clear_generation: generation(scope),
        carried_from: existing?.carried_from,
      };
      window.localStorage.setItem(rawKey, JSON.stringify(next));
      notify(rawKey);
      return { status: "saved", record: next };
    },
    { status: "unavailable", record },
  );
}

export function clearBrowserDraft(
  scope: BrowserDraftScope,
  key: BrowserDraftKey,
  expectedVersion: number,
  stillCurrent?: () => boolean,
): Promise<boolean> {
  return mutate(
    scope,
    () => {
      if (stillCurrent && !stillCurrent()) return false;
      let target = key;
      let version = expectedVersion;
      const seen = new Set<BrowserDraftKey>();
      for (;;) {
        const record = current(scope, target);
        if (!record || seen.has(target) || record.settled_at) return false;
        seen.add(target);
        if (
          record.moved_to &&
          record.moved_version !== undefined &&
          record.version === version + 1
        ) {
          target = record.moved_to;
          version = record.moved_version;
          continue;
        }
        if (record.value === null || record.version !== version) return false;
        const rawKey = scopePrefix(scope) + target;
        window.localStorage.setItem(
          rawKey,
          JSON.stringify({
            ...record,
            value: null,
            version: version + 1,
            updated_at: Date.now(),
            tab_id: tabId,
          }),
        );
        notify(rawKey);
        return true;
      }
    },
    false,
  );
}

export function settleBrowserDraft(scope: BrowserDraftScope, key: BrowserDraftKey): Promise<void> {
  return mutate(
    scope,
    () => {
      const existing = current(scope, key);
      if (existing?.settled_at || existing?.moved_to) return;
      const rawKey = scopePrefix(scope) + key;
      window.localStorage.setItem(
        rawKey,
        JSON.stringify({
          ...existing,
          value: existing?.value ?? null,
          version: (existing?.version ?? 0) + 1,
          clear_generation: generation(scope),
          updated_at: Date.now(),
          tab_id: tabId,
          settled_at: Date.now(),
        }),
      );
      notify(rawKey);
    },
    undefined,
  );
}

/** Metadata can finish asynchronously without invalidating a captured send revision. */
export function updateBrowserDraftValue<T>(
  scope: BrowserDraftScope,
  key: BrowserDraftKey,
  value: T,
  expectedVersion: number,
): Promise<boolean> {
  return mutate(
    scope,
    () => {
      const record = current<T>(scope, key);
      if (record?.version !== expectedVersion || record.value === null || record.settled_at)
        return false;
      const rawKey = scopePrefix(scope) + key;
      window.localStorage.setItem(
        rawKey,
        JSON.stringify({
          ...record,
          value,
        }),
      );
      notify(rawKey);
      return true;
    },
    false,
  );
}

function saveConflict<T>(
  scope: BrowserDraftScope,
  key: BrowserDraftKey,
  record: BrowserDraftRecord<T>,
): void {
  const rawKey = scopePrefix(scope) + `conflict/${key}`;
  window.localStorage.setItem(rawKey, JSON.stringify(record));
  notify(rawKey);
}

export function writeBrowserDraftConflict<T>(
  scope: BrowserDraftScope,
  key: BrowserDraftKey,
  record: BrowserDraftRecord<T>,
): Promise<boolean> {
  return mutate(
    scope,
    () => {
      if (record.version < generation(scope)) return false;
      saveConflict(scope, key, record);
      return true;
    },
    false,
  );
}

export function readBrowserDraftConflict<T>(
  scope: BrowserDraftScope,
  key: BrowserDraftKey,
): BrowserDraftRecord<T> | undefined {
  try {
    return load(scopePrefix(scope) + `conflict/${key}`);
  } catch {
    return undefined;
  }
}

export function removeBrowserDraftConflict(
  scope: BrowserDraftScope,
  key: BrowserDraftKey,
  expected?: BrowserDraftRecord<unknown>,
): Promise<void> {
  return mutate(
    scope,
    () => {
      const rawKey = scopePrefix(scope) + `conflict/${key}`;
      const conflict = load<BrowserDraftRecord<unknown>>(rawKey);
      if (
        expected &&
        (conflict?.version !== expected.version ||
          conflict.tab_id !== expected.tab_id ||
          conflict.updated_at !== expected.updated_at)
      )
        return;
      window.localStorage.removeItem(rawKey);
      notify(rawKey);
    },
    undefined,
  );
}

/** Keep the destination's draft when there is already unsent work there. */
export function moveBrowserDraft<T>(
  scope: BrowserDraftScope,
  from: BrowserDraftKey,
  to: BrowserDraftKey,
  merge?: (source: T, destination: T | null) => T,
): Promise<{ sourceVersion: number; destinationVersion: number } | undefined> {
  return mutate(
    scope,
    () => {
      if (from === to) return undefined;
      const source = current<T>(scope, from);
      if (!source || source.value === null || source.moved_to || source.settled_at)
        return undefined;
      const destination = current<T>(scope, to);
      if (destination?.moved_to || destination?.settled_at) return undefined;
      const prefix = scopePrefix(scope);
      const moveKey = prefix + from;
      const targetKey = prefix + to;
      const storage = window.localStorage;
      const previous = storage.getItem(targetKey);
      const alreadyCarried = destination?.carried_from?.[from] === source.version;
      const version = (destination?.version ?? 0) + (alreadyCarried ? 0 : 1);
      const clear_generation = generation(scope);
      if (!alreadyCarried) {
        const value =
          merge?.(source.value, destination?.value ?? null) ?? destination?.value ?? source.value;
        storage.setItem(
          targetKey,
          JSON.stringify({
            value,
            version,
            updated_at: Date.now(),
            tab_id: tabId,
            clear_generation,
            carried_from: { ...destination?.carried_from, [from]: source.version },
          }),
        );
      }
      try {
        storage.setItem(
          moveKey,
          JSON.stringify({
            version: source.version + 1,
            updated_at: Date.now(),
            tab_id: tabId,
            value: null,
            moved_to: to,
            moved_version: destination?.value == null && !alreadyCarried ? version : undefined,
            clear_generation,
          }),
        );
      } catch (error) {
        if (!alreadyCarried) {
          if (previous === null) storage.removeItem(targetKey);
          else storage.setItem(targetKey, previous);
        }
        throw error;
      }
      notify(moveKey);
      notify(targetKey);
      return alreadyCarried
        ? undefined
        : { sourceVersion: source.version, destinationVersion: version };
    },
    undefined,
  );
}

function keysWithPrefix(prefix: string): string[] {
  const storage = window.localStorage;
  return Array.from({ length: storage.length }, (_, index) => storage.key(index)).filter(
    (key): key is string => key?.startsWith(prefix) === true,
  );
}

export function listBrowserDraftKeys(
  scope: BrowserDraftScope,
  prefix: "segment:" | "interaction:",
): BrowserDraftKey[] {
  try {
    const root = scopePrefix(scope);
    return keysWithPrefix(root + prefix).map((key) => key.slice(root.length) as BrowserDraftKey);
  } catch {
    return [];
  }
}

/** Confirmed deletion or expiry retains a tombstone so an older tab cannot write back. */
export async function collectSettledBrowserDrafts(scope: BrowserDraftScope): Promise<void> {
  const olderThan = Date.now() - sevenDays;
  const collected = await mutate(
    scope,
    () => {
      for (const rawKey of keysWithPrefix(scopePrefix(scope))) {
        if (!/\/(segment|interaction):/.test(rawKey)) continue;
        const record = load<BrowserDraftRecord<unknown>>(rawKey);
        if (!record || (record.value !== null && !record.settled_at)) continue;
        const settledAt = record.settled_at ?? record.updated_at;
        if (settledAt <= 0 || settledAt >= olderThan) continue;
        // Compact settled entries to revision-only barriers.
        window.localStorage.setItem(
          rawKey,
          JSON.stringify({
            version: record.version,
            updated_at: 0,
            tab_id: "",
            value: null,
            clear_generation: record.clear_generation,
            moved_to: record.moved_to,
            settled_at: record.settled_at ? -1 : undefined,
          }),
        );
        if (record.settled_at) {
          window.localStorage.removeItem(
            scopePrefix(scope) + "conflict/" + rawKey.slice(scopePrefix(scope).length),
          );
        }
      }
      return true;
    },
    false,
  );
  if (collected) void collectOrphanedAttachments(scope.accountId);
}

export async function clearBrowserDraftScope(scope: BrowserDraftScope): Promise<boolean> {
  const cleared = await mutate(
    scope,
    () => {
      const prefix = scopePrefix(scope);
      const clearKey = prefix + "clear";
      const keys = keysWithPrefix(prefix);
      const nextGeneration =
        Math.max(
          Date.now(),
          generation(scope) + 1,
          ...keys.map((key) => load<BrowserDraftRecord<unknown>>(key)?.version ?? 0),
        ) + 1;
      window.localStorage.setItem(clearKey, JSON.stringify(nextGeneration));
      keys.filter((key) => key !== clearKey).forEach((key) => window.localStorage.removeItem(key));
      notify(clearKey);
      return nextGeneration;
    },
    undefined,
  );
  return cleared !== undefined && (await deleteScopedAttachments(scope, cleared));
}

interface AttachmentRow {
  key: string;
  accountId: string;
  workspaceId: string;
  size: number;
  savedAt: number;
  file: Blob;
  lastModified: number;
  generation?: number;
}

const attachmentStore = "attachments";
const usageStore = "usage";
const lockStore = "draft-lock";
const accountIndex = "account";
const fileWrites = new WeakMap<File, Map<string, Promise<BrowserDraftAttachment>>>();
let attachmentDatabase: Promise<IDBDatabase> | undefined;

function database(): Promise<IDBDatabase> {
  if (attachmentDatabase) return attachmentDatabase;
  attachmentDatabase = new Promise<IDBDatabase>((resolve, reject) => {
    const request = window.indexedDB.open("omnigent-browser-drafts", 2);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(attachmentStore)) {
        const store = db.createObjectStore(attachmentStore, { keyPath: "key" });
        store.createIndex(accountIndex, "accountId");
        db.createObjectStore(usageStore);
      }
      if (!db.objectStoreNames.contains(lockStore)) db.createObjectStore(lockStore);
    };
    request.onsuccess = () => {
      const db = request.result;
      db.onversionchange = () => {
        db.close();
        attachmentDatabase = undefined;
      };
      resolve(db);
    };
    request.onerror = () => reject(request.error);
    request.onblocked = () => reject(new Error("Draft attachment database unavailable"));
  }).catch((error: unknown) => {
    attachmentDatabase = undefined;
    throw error;
  });
  return attachmentDatabase;
}

async function writeAttachment(
  scope: BrowserDraftScope,
  file: File,
): Promise<BrowserDraftAttachment> {
  const descriptor = { name: file.name, size: file.size, blob_key: null };
  if (file.size > fileLimit) return descriptor;
  try {
    const scopedGeneration = generation(scope);
    const db = await database();
    const key = randomUUID();
    return await new Promise<BrowserDraftAttachment>((resolve) => {
      const tx = db.transaction([attachmentStore, usageStore], "readwrite");
      const store = tx.objectStore(attachmentStore);
      const usage = tx.objectStore(usageStore);
      const request = usage.get(scope.accountId);
      let saved = false;
      tx.onabort = () => resolve(descriptor);
      tx.oncomplete = () => resolve(saved ? { ...descriptor, blob_key: key } : descriptor);
      request.onsuccess = () => {
        const bytes = (Number(request.result) || 0) + file.size;
        try {
          if (bytes > accountLimit || generation(scope) !== scopedGeneration) return;
        } catch {
          return;
        }
        store.put({
          key,
          ...scope,
          size: file.size,
          savedAt: Date.now(),
          file,
          lastModified: file.lastModified,
          generation: scopedGeneration,
        } satisfies AttachmentRow);
        usage.put(bytes, scope.accountId);
        saved = true;
      };
    });
  } catch {
    return descriptor;
  }
}

export function saveBrowserDraftAttachment(
  scope: BrowserDraftScope,
  file: File,
): Promise<BrowserDraftAttachment> {
  const slots = fileWrites.get(file) ?? new Map<string, Promise<BrowserDraftAttachment>>();
  fileWrites.set(file, slots);
  let scopeKey = scopePrefix(scope);
  try {
    scopeKey += generation(scope);
  } catch {
    // Fall back to keeping metadata when the text store is unavailable.
  }
  const pending = slots.get(scopeKey) ?? writeAttachment(scope, file);
  slots.set(scopeKey, pending);
  return pending;
}

export async function loadBrowserDraftAttachment(
  scope: BrowserDraftScope,
  descriptor: BrowserDraftAttachment,
): Promise<File | undefined> {
  if (!descriptor.blob_key) return undefined;
  try {
    const db = await database();
    const row = await new Promise<AttachmentRow | undefined>((resolve, reject) => {
      const request = db
        .transaction(attachmentStore)
        .objectStore(attachmentStore)
        .get(descriptor.blob_key!);
      request.onsuccess = () => resolve(request.result as AttachmentRow | undefined);
      request.onerror = () => reject(request.error);
    });
    if (!row || row.accountId !== scope.accountId || row.workspaceId !== scope.workspaceId)
      return undefined;
    const file = new File([row.file], descriptor.name, {
      type: row.file.type,
      lastModified: row.lastModified,
    });
    fileWrites.set(
      file,
      new Map([[scopePrefix(scope) + generation(scope), Promise.resolve(descriptor)]]),
    );
    return file;
  } catch {
    return undefined;
  }
}

async function deleteAccountAttachments(
  accountId: string,
  shouldDelete: (row: AttachmentRow) => boolean,
): Promise<boolean> {
  if (!window.indexedDB) return true;
  try {
    const db = await database();
    return await new Promise<boolean>((resolve) => {
      const tx = db.transaction([attachmentStore, usageStore], "readwrite");
      tx.onabort = () => resolve(false);
      tx.oncomplete = () => resolve(true);
      const request = tx.objectStore(attachmentStore).index(accountIndex).openCursor(accountId);
      let removedBytes = 0;
      request.onsuccess = () => {
        const cursor = request.result;
        if (cursor) {
          const row = cursor.value as AttachmentRow;
          if (shouldDelete(row)) {
            removedBytes += row.size;
            cursor.delete();
          }
          cursor.continue();
        } else if (removedBytes > 0) {
          const usage = tx.objectStore(usageStore);
          const readUsage = usage.get(accountId);
          readUsage.onsuccess = () => {
            const bytes = Math.max(0, (Number(readUsage.result) || 0) - removedBytes);
            if (bytes === 0) usage.delete(accountId);
            else usage.put(bytes, accountId);
          };
        }
      };
    });
  } catch {
    return false;
  }
}

function deleteScopedAttachments(scope: BrowserDraftScope, cutoff: number): Promise<boolean> {
  return deleteAccountAttachments(
    scope.accountId,
    (attachment) =>
      attachment.workspaceId === scope.workspaceId && (attachment.generation ?? 0) < cutoff,
  );
}

async function collectOrphanedAttachments(accountId: string): Promise<boolean> {
  try {
    const prefixes = keysWithPrefix(`drafts/${encodeURIComponent(accountId)}/`);
    const referenced = new Set<string>();
    for (const key of prefixes) {
      const encoded = window.localStorage.getItem(key) ?? "";
      for (const match of encoded.matchAll(/"blob_key":"([^"]+)"/g)) referenced.add(match[1]);
    }
    const cutoff = Date.now() - sevenDays;
    return await deleteAccountAttachments(
      accountId,
      (row) => row.savedAt < cutoff && !referenced.has(row.key),
    );
  } catch {
    return false;
  }
}
