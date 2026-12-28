import "fake-indexeddb/auto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  browserDraftScope,
  clearBrowserDraft,
  clearBrowserDraftScope,
  loadBrowserDraftAttachment,
  moveBrowserDraft,
  readBrowserDraft,
  readBrowserDraftConflict,
  saveBrowserDraftAttachment,
  updateBrowserDraftValue,
  writeBrowserDraft,
} from "./browserDrafts";

vi.mock("./identity", () => ({
  getCurrentUserId: () => "viewer",
  subscribeIdentity: () => () => {},
}));

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  localStorage.clear();
});

describe("browser draft transactions", () => {
  const key = "segment:chat";

  it("accounts for file limits across workspaces without allocating the payloads", async () => {
    const scope = browserDraftScope()!;
    const other = { ...scope, workspaceId: "other" };
    const limit = 50 * 1024 * 1024;
    const sized = (size: number) =>
      Object.defineProperty(new File(["sample"], "notes.txt"), "size", { value: size });
    const tooLarge = await saveBrowserDraftAttachment(scope, sized(limit + 1));
    expect(tooLarge).toEqual({ name: "notes.txt", size: limit + 1, blob_key: null });
    const files = await Promise.all(
      Array.from({ length: 10 }, () => saveBrowserDraftAttachment(scope, sized(limit))),
    );
    expect(files.every((file) => file.blob_key !== null)).toBe(true);
    expect(await loadBrowserDraftAttachment(other, files[0]!)).toBeUndefined();
    expect((await saveBrowserDraftAttachment(other, sized(1))).blob_key).toBeNull();
    expect(await clearBrowserDraftScope(scope)).toBe(true);
    expect(await loadBrowserDraftAttachment(scope, files[0]!)).toBeUndefined();
    expect((await saveBrowserDraftAttachment(other, sized(1))).blob_key).not.toBeNull();
  });

  it("keeps the losing edit when two writers submit the same base revision", async () => {
    const scope = browserDraftScope()!;
    const [first, second] = await Promise.all([
      writeBrowserDraft(scope, key, { text: "first edit" }, 0),
      writeBrowserDraft(scope, key, { text: "independent edit" }, 0),
    ]);

    expect(first.status).toBe("saved");
    expect(second.status).toBe("conflict");
    expect(readBrowserDraft(scope, key)?.value).toEqual({ text: "first edit" });
    expect(readBrowserDraftConflict(scope, key)?.value).toEqual({ text: "independent edit" });
  });

  it("fences attachment metadata and stale writes after a cleared revision", async () => {
    const scope = browserDraftScope()!;
    const { record } = await writeBrowserDraft(scope, key, { text: "submitted" }, 0);
    const [cleared, updated, stale] = await Promise.all([
      clearBrowserDraft(scope, key, record.version),
      updateBrowserDraftValue(
        scope,
        key,
        { text: "submitted", attachments: ["file"] },
        record.version,
      ),
      writeBrowserDraft(scope, key, { text: "another edit" }, record.version),
    ]);

    expect(cleared).toBe(true);
    expect(updated).toBe(false);
    expect(stale.status).toBe("conflict");
    expect(readBrowserDraft(scope, key)?.value).toBeNull();
    expect(readBrowserDraftConflict(scope, key)?.value).toEqual({ text: "another edit" });
  });

  it("follows a submitted revision across a move but retains a different destination draft", async () => {
    const scope = browserDraftScope()!;
    const { record } = await writeBrowserDraft(scope, key, { text: "submitted" }, 0);
    const otherKey = "segment:successor";
    await moveBrowserDraft(scope, key, otherKey);
    expect(await clearBrowserDraft(scope, key, record.version)).toBe(true);
    expect(readBrowserDraft(scope, otherKey)?.value).toBeNull();

    const anotherKey = "segment:another";
    const otherVersion = readBrowserDraft(scope, otherKey)?.version ?? 0;
    const previous = await writeBrowserDraft(
      scope,
      otherKey,
      { text: "second submission" },
      otherVersion,
    );
    await writeBrowserDraft(scope, anotherKey, { text: "unsent destination" }, 0);
    await moveBrowserDraft(scope, otherKey, anotherKey);
    expect(await clearBrowserDraft(scope, otherKey, previous.record.version)).toBe(false);
    expect(readBrowserDraft(scope, anotherKey)?.value).toEqual({ text: "unsent destination" });
  });

  it("rejects a stale first write and its conflict copy after clearing the scope", async () => {
    const scope = browserDraftScope()!;
    const [cleared, stale] = await Promise.all([
      clearBrowserDraftScope(scope),
      writeBrowserDraft(scope, key, { text: "a pre-clear edit" }, 0),
    ]);

    expect(cleared).toBe(true);
    expect(stale.status).toBe("conflict");
    expect(readBrowserDraft(scope, key)?.value).toBeNull();
    expect(readBrowserDraftConflict(scope, key)).toBeUndefined();
  });
});
