import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { serializeReplyDraft, type StoredReplyDraft } from "./replyDraft";

const key = "omnigent.sessionDrafts";
const account = vi.hoisted(() => ({ id: "local" as string | null }));
vi.mock("./identity", () => ({
  getCurrentUserId: () => account.id,
  subscribeIdentity: () => () => {},
}));

async function storedComposerRecord(id: string) {
  const { browserDraftScope, readBrowserDraft } = await import("./browserDrafts");
  return readBrowserDraft(browserDraftScope()!, `segment:${id}`);
}

async function storedComposerDraft(id: string) {
  return (await storedComposerRecord(id))?.value;
}

function waitForStoredText(text: string, id = "conversation") {
  return waitFor(async () => expect(await storedComposerDraft(id)).toMatchObject({ text }));
}

describe("session drafts", () => {
  beforeEach(() => {
    vi.resetModules();
    account.id = "local";
    sessionStorage.clear();
    localStorage.clear();
    let queue = Promise.resolve();
    Object.defineProperty(navigator, "locks", {
      configurable: true,
      value: {
        request<T>(_name: string, operation: () => T) {
          const pending = queue.then(operation);
          queue = pending.then(
            () => {},
            () => {},
          );
          return pending;
        },
      },
    });
  });
  afterEach(() => sessionStorage.clear());
  afterEach(() => localStorage.clear());
  afterEach(cleanup);
  afterEach(() => {
    Reflect.deleteProperty(navigator, "locks");
    vi.restoreAllMocks();
  });

  it("loads legacy string drafts as plain text without inferring cards", async () => {
    const text = "\nintro\n> quote\nlazy continuation\n\n";
    sessionStorage.setItem(key, JSON.stringify({ conversation: text }));
    const { getSessionDraft } = await import("./sessionDrafts");
    expect(getSessionDraft("conversation")).toEqual({ text, files: [] });
    await waitForStoredText(text);
  });

  it("keeps a legacy composer draft after opening a new browser session", async () => {
    const text = "Unsent notes from before the upgrade";
    sessionStorage.setItem(key, JSON.stringify({ conversation: text }));
    const { getSessionDraft } = await import("./sessionDrafts");
    expect(getSessionDraft("conversation")?.text).toBe(text);
    await waitForStoredText(text);

    sessionStorage.clear();
    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    expect(reloaded.getSessionDraft("conversation")?.text).toBe(text);
  });

  it("keeps an unowned legacy draft hidden when a different account first loads the page", async () => {
    account.id = "viewer-b";
    const legacy = JSON.stringify({ conversation: "previous browser viewer's draft" });
    sessionStorage.setItem(key, legacy);
    const { getSessionDraft } = await import("./sessionDrafts");
    expect(getSessionDraft("conversation")).toBeUndefined();
    expect(await storedComposerDraft("conversation")).toBeUndefined();
    expect(sessionStorage.getItem(key)).toBe(legacy);
  });

  it("keeps a new composer draft after opening a new browser session", async () => {
    const text = "Unsent notes from the active session";
    const { setSessionDraft } = await import("./sessionDrafts");
    setSessionDraft("conversation", { text, files: [] });
    await waitForStoredText(text);

    sessionStorage.clear();
    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    expect(reloaded.getSessionDraft("conversation")?.text).toBe(text);
  });

  it.each([false, true])("restores the recalled queue choice %s with its draft", async (choice) => {
    const { setSessionDraft } = await import("./sessionDrafts");
    setSessionDraft("conversation", {
      text: "recalled",
      files: [],
      queuedViewingDismissed: choice,
    });
    await waitForStoredText("recalled");

    vi.resetModules();
    const { getSessionDraft } = await import("./sessionDrafts");
    expect(getSessionDraft("conversation")?.queuedViewingDismissed).toBe(choice);
  });

  it("persists explicit cards and authored Markdown across a reload", async () => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Notes:\n> authored\ncontinued\n\n\n", text: "Reply selection" }],
      text: "~~~markdown\n> example\n",
    };
    const text = serializeReplyDraft(replyDraft);
    const file = new File(["data"], "notes.txt", { type: "text/plain" });
    const { getSessionDraft, setSessionDraft } = await import("./sessionDrafts");
    setSessionDraft("conversation", { text, replyDraft, files: [file] });
    expect(getSessionDraft("conversation")?.files).toEqual([file]);
    await waitForStoredText(text);
    expect(await storedComposerDraft("conversation")).toEqual({
      text,
      replyDraft,
      attachments: [{ name: "notes.txt", size: 4, blob_key: null }],
    });

    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    expect(reloaded.getSessionDraft("conversation")).toEqual({ text, replyDraft, files: [] });
    expect(reloaded.hasSessionDraft("conversation")).toBe(true);
    expect(reloaded.getSessionDraft("another")).toBeUndefined();
  });

  it("persists @-tagged files and sessions across a reload, dropping invalid entries", async () => {
    const text = "Ask @Alpha planning about @src/a.ts";
    const mentions = {
      files: [{ path: "src/a.ts", isDir: false, token: "@src/a.ts" }],
      sessions: [
        { id: "s_alpha", title: "Alpha planning", isSubagent: false, token: "@Alpha planning" },
      ],
    };
    const invalidMentions = { ...mentions, sessions: [...mentions.sessions, { id: 7 }] };
    sessionStorage.setItem(
      key,
      JSON.stringify({ conversation: { text, mentions: invalidMentions } }),
    );
    const { getSessionDraft } = await import("./sessionDrafts");
    expect(getSessionDraft("conversation")).toEqual({ text, files: [], mentions });
    await waitForStoredText(text);
    expect(await storedComposerDraft("conversation")).toEqual({ text, mentions, attachments: [] });
    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    expect(reloaded.getSessionDraft("conversation")).toEqual({ text, files: [], mentions });
  });

  it("restores comment-only drafts after reload and discards invalid or cross-session context", async () => {
    const comment = {
      id: "review",
      conversation_id: "conversation",
      path: "file.ts",
      body: "Check this",
      status: "draft",
      start_index: 0,
      end_index: 0,
      created_at: 1,
      updated_at: 1,
      created_by: null,
      anchor_content: null,
      anchor_metadata: {
        pr_url: "https://github.com/acme/app/pull/1",
        side: "LEFT",
        line: 12,
        start_line: null,
        head_sha: "a".repeat(40),
        base_sha: "b".repeat(40),
      },
    };
    sessionStorage.setItem(
      key,
      JSON.stringify({
        conversation: {
          text: "",
          reviewComments: [
            comment,
            null,
            { ...comment, conversation_id: "other" },
            { ...comment, anchor_metadata: {} },
          ],
        },
      }),
    );
    const drafts = await import("./sessionDrafts");
    expect(drafts.hasSessionDraft("conversation")).toBe(true);
    expect(drafts.getSessionDraft("conversation")?.reviewComments).toEqual([comment]);
    drafts.setSessionDraft("conversation", { text: "", files: [] });
    await waitFor(async () =>
      expect(await storedComposerRecord("conversation")).toMatchObject({ version: 2 }),
    );
    vi.resetModules();
    const reloaded = await import("./sessionDrafts");
    expect(reloaded.getSessionDraft("conversation")?.reviewComments).toEqual([comment]);
    const mentions = {
      files: [{ path: "file.ts", isDir: false, token: "@file.ts" }],
      sessions: [],
    };
    reloaded.setSessionDraft("conversation", { text: "Check @file.ts", files: [], mentions });
    await waitForStoredText("Check @file.ts");
    vi.resetModules();
    const withMentions = await import("./sessionDrafts");
    expect(withMentions.getSessionDraft("conversation")).toEqual({
      text: "Check @file.ts",
      files: [],
      mentions,
      reviewComments: [comment],
    });
    await withMentions.clearSessionDrafts();
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it("preserves fallback text when stored metadata is invalid or unsupported", async () => {
    const text = "> authored\ncontinued\n";
    sessionStorage.setItem(
      key,
      JSON.stringify({
        invalid: { text, replyDraft: { version: 1, quotes: [null], text: "" } },
        newer: { text, replyDraft: { version: 2, quotes: [], text: "" } },
        notText: { text: 42 },
        nullEntry: null,
      }),
    );
    const { getSessionDraft } = await import("./sessionDrafts");
    expect(getSessionDraft("invalid")).toEqual({ text, files: [] });
    expect(getSessionDraft("newer")).toEqual({ text, files: [] });
    expect(getSessionDraft("notText")).toBeUndefined();
    expect(getSessionDraft("nullEntry")).toBeUndefined();
    await waitForStoredText(text, "invalid");
    await waitForStoredText(text, "newer");
  });

  it.each(["not json", "null", "[]", "42"])("ignores an invalid storage root: %s", async (raw) => {
    sessionStorage.setItem(key, raw);
    const { getSessionDraft } = await import("./sessionDrafts");
    expect(getSessionDraft("conversation")).toBeUndefined();
  });

  it("keeps plain drafts backwards-compatible and removes empty drafts", async () => {
    const { setSessionDraft, hasSessionDraft } = await import("./sessionDrafts");
    setSessionDraft("conversation", { text: "> typed\ncontinued\n", files: [] });
    await waitForStoredText("> typed\ncontinued\n");
    expect(await storedComposerDraft("conversation")).toEqual({
      text: "> typed\ncontinued\n",
      attachments: [],
    });
    setSessionDraft("conversation", { text: "", files: [] });
    expect(hasSessionDraft("conversation")).toBe(false);
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it("isolates account records on the same browser profile", async () => {
    const { getSessionDraft, setSessionDraft } = await import("./sessionDrafts");
    setSessionDraft("conversation", { text: "first account", files: [] });
    await waitForStoredText("first account");
    account.id = null;
    expect(getSessionDraft("conversation")).toBeUndefined();
    account.id = "other-viewer";
    expect(getSessionDraft("conversation")).toBeUndefined();
    setSessionDraft("conversation", { text: "second account", files: [] });
    await waitForStoredText("second account");
    account.id = "local";
    expect(getSessionDraft("conversation")?.text).toBe("first account");
  });

  it("keeps an unacknowledged send and only clears the submitted revision", async () => {
    const {
      acknowledgeSessionDraftSubmission,
      getSessionDraft,
      sessionDraftSubmission,
      setSessionDraft,
      trackSessionDraftSubmission,
    } = await import("./sessionDrafts");
    setSessionDraft("conversation", { text: "submitted", files: [] });
    trackSessionDraftSubmission("message-one", sessionDraftSubmission("conversation"));
    expect(getSessionDraft("conversation")?.text).toBe("submitted");
    setSessionDraft("conversation", { text: "next message", files: [] });
    await acknowledgeSessionDraftSubmission("message-one");
    expect(getSessionDraft("conversation")?.text).toBe("next message");

    trackSessionDraftSubmission("message-two", sessionDraftSubmission("conversation"));
    await acknowledgeSessionDraftSubmission("message-two");
    expect(getSessionDraft("conversation")).toBeUndefined();
  });

  it("moves a confirmed edge once and prevents a stale write to its source", async () => {
    const { carrySessionDraft, getSessionDraft, setSessionDraft } = await import("./sessionDrafts");
    setSessionDraft("old", { text: "carry", files: [] });
    await Promise.all([carrySessionDraft("old", "new"), carrySessionDraft("old", "new")]);
    setSessionDraft("old", { text: "stale", files: [] }, 1);
    expect(getSessionDraft("old")).toBeUndefined();
    expect(getSessionDraft("new")?.text).toBe("carry");
  });

  it("remembers a draft was written even after it is emptied", async () => {
    const { clearSessionDrafts, sessionDraftRevision, sessionDraftWasWritten, setSessionDraft } =
      await import("./sessionDrafts");
    expect(sessionDraftWasWritten("conversation")).toBe(false);
    setSessionDraft("conversation", { text: "typed", files: [] });
    setSessionDraft("conversation", { text: "", files: [] });
    expect(sessionDraftWasWritten("conversation")).toBe(true);
    expect(sessionDraftRevision("conversation")).toBe(2);
    expect(sessionDraftWasWritten("other")).toBe(false);
    await clearSessionDrafts();
    expect(sessionDraftWasWritten("conversation")).toBe(false);
    expect(sessionDraftRevision("conversation")).toBe(0);
  });

  it("recovers a failed temporary draft and ignores its late cleanup write", async () => {
    const { getSessionDraft, recoverFailedSessionDraft, setSessionDraft } =
      await import("./sessionDrafts");
    const originalFile = new File(["initial"], "initial.txt");
    const followUpFile = new File(["follow-up"], "follow-up.txt");
    const temporaryDraft = {
      text: "follow-up typed during startup",
      files: [followUpFile],
    };
    setSessionDraft("temp:failed", temporaryDraft);

    expect(
      recoverFailedSessionDraft(
        { message: "original create prompt", files: [originalFile], project: "docs" },
        "temp:failed",
      ),
    ).toEqual({
      message: "original create prompt\n\nfollow-up typed during startup",
      files: [originalFile, followUpFile],
      project: "docs",
    });
    expect(getSessionDraft("temp:failed")).toBeUndefined();

    setSessionDraft("temp:failed", temporaryDraft);
    expect(getSessionDraft("temp:failed")).toBeUndefined();
    expect(sessionStorage.getItem(key)).toBeNull();

    // A file name both drafts use is kept once per file, in order, as each draft gave it.
    setSessionDraft("temp:repeat", { text: "look", files: [new File(["b"], "a.png")] });
    const repeated = recoverFailedSessionDraft(
      { message: "use", files: [new File(["a"], "a.png")] },
      "temp:repeat",
    );
    expect(repeated.files.map((file) => file.name)).toEqual(["a.png", "a.png"]);
    expect(repeated.message).toBe("use\n\nlook");
  });

  it("keeps each recovered tag on its own target when both drafts used the same token", async () => {
    const { recoverFailedSessionDraft, setSessionDraft } = await import("./sessionDrafts");
    const { composerInlineMentions, expandMentionTokens } = await import("./composerMentions");
    // Two different sessions titled "Plan", tagged in the launcher and in the
    // temporary session; each composer gave its tag the plain "@Plan" token.
    const planA = { id: "s_aaaaaaaa", title: "Plan", isSubagent: false, token: "@Plan" };
    const planB = { id: "s_bbbbbbbb", title: "Plan", isSubagent: false, token: "@Plan" };
    setSessionDraft("temp:clash", {
      text: "and also @Plan",
      files: [],
      mentions: { files: [], sessions: [planB] },
    });

    const recovered = recoverFailedSessionDraft(
      { message: "read @Plan", files: [], mentions: { files: [], sessions: [planA] } },
      "temp:clash",
    );

    const inline = composerInlineMentions(recovered.mentions!, "claude-native");
    const sent = expandMentionTokens(recovered.message, inline);
    expect(sent).toBe(
      'read [Session: "Plan" id=s_aaaaaaaa subagent=no]\n\n' +
        'and also [Session: "Plan" id=s_bbbbbbbb subagent=no]',
    );
    // A workspace tag keeps its own marker beside a tray file that repeats its name.
    setSessionDraft("temp:file", {
      text: "Open @README.md",
      files: [new File(["b"], "README.md")],
      mentions: { files: [{ token: "@README.md", path: "README.md", isDir: false }], sessions: [] },
    });
    const withFile = recoverFailedSessionDraft(
      { message: "", files: [new File(["a"], "README.md")], mentions: { files: [], sessions: [] } },
      "temp:file",
    );
    const fileExpanded = expandMentionTokens(
      withFile.message,
      composerInlineMentions(withFile.mentions!, null),
    );
    expect(fileExpanded).toBe("Open [Attached: README.md]");
  });

  it("re-renders useSessionDraftIds only when the set of draft ids changes", async () => {
    const { setSessionDraft, useSessionDraftIds } = await import("./sessionDrafts");
    let renders = 0;
    const { result } = renderHook(() => {
      renders += 1;
      return useSessionDraftIds();
    });
    expect(result.current).toBe("");
    const enumerate = vi.spyOn(Storage.prototype, "key");

    act(() => setSessionDraft("a", { text: "hi", files: [] }));
    expect(result.current).toBe("a");
    const afterAdd = renders;

    // Editing an existing draft's text leaves the id set unchanged, so no re-render.
    act(() => setSessionDraft("a", { text: "hello again", files: [] }));
    expect(renders).toBe(afterAdd);

    act(() => setSessionDraft("a", { text: "", files: [] }));
    expect(result.current).toBe("");
    expect(enumerate).not.toHaveBeenCalled();
  });

  it("returns an empty snapshot without subscribing when disabled", async () => {
    const { setSessionDraft, useSessionDraftIds } = await import("./sessionDrafts");
    let renders = 0;
    const { result } = renderHook(() => {
      renders += 1;
      return useSessionDraftIds(false);
    });
    const before = renders;

    act(() => setSessionDraft("a", { text: "hi", files: [] }));
    expect(result.current).toBe("");
    expect(renders).toBe(before);
  });
});
