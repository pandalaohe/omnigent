import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { parseAskUserQuestionPreview, type ClaudeQuestion } from "./askUserQuestion";
import {
  type AskUserQuestionDraft,
  askUserQuestionSignature,
  captureQuestionDraftAck,
  clearAskUserQuestionDraft,
  getAskUserQuestionDraft,
  saveAskUserQuestionDraft,
} from "./askUserQuestionDrafts";
import { browserDraftScope } from "./browserDrafts";

const viewer = vi.hoisted(() => ({ id: "account-a" }));
vi.mock("./identity", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  getCurrentUserId: () => viewer.id,
}));

const questions: ClaudeQuestion[] = [
  { question: "Pick a region", options: [], multiSelect: false },
];
const signature = askUserQuestionSignature(questions);
const draft: AskUserQuestionDraft = {
  currentIndex: 0,
  selections: { "Pick a region": "" },
  customSelected: { "Pick a region": true },
  customInputs: { "Pick a region": "eu-west" },
};

describe("askUserQuestionDrafts", () => {
  beforeEach(() => {
    localStorage.clear();
    viewer.id = "account-a";
    let tail = Promise.resolve();
    Object.defineProperty(navigator, "locks", {
      configurable: true,
      value: {
        request: (_name: string, write: () => unknown) => {
          const run = tail.then(write);
          tail = run.then(
            () => undefined,
            () => undefined,
          );
          return run;
        },
      },
    });
  });
  afterEach(() => {
    Reflect.deleteProperty(navigator, "locks");
    localStorage.clear();
  });

  it("matches the structured payload and the parsed preview of the same questions", () => {
    const structured = [
      {
        multiSelect: false,
        options: [{ label: "eu-west", preview: "Ireland" }],
        question: "Pick a region",
      },
    ] as ClaudeQuestion[];
    const parsed = parseAskUserQuestionPreview(
      'AskUserQuestion({"questions": [{"question": "Pick a region", ' +
        '"options": [{"label": "eu-west"}], "multiSelect": false}]})',
    )!.questions;

    expect(askUserQuestionSignature(structured)).toBe(askUserQuestionSignature(parsed));
    expect(askUserQuestionSignature(structured)).not.toBe(
      askUserQuestionSignature([{ ...structured[0]!, multiSelect: true }]),
    );
  });

  it("restores a copy, and only for the questions it was saved with", async () => {
    await saveAskUserQuestionDraft("elic_0", signature, draft);

    getAskUserQuestionDraft("elic_0", signature)!.customInputs["Pick a region"] = "changed";
    expect(getAskUserQuestionDraft("elic_0", signature)).toEqual(draft);
    const otherSignature = askUserQuestionSignature([
      { ...questions[0]!, question: "Pick a zone" },
    ]);
    expect(getAskUserQuestionDraft("elic_0", otherSignature)).toBeUndefined();

    await clearAskUserQuestionDraft("elic_0", otherSignature);
    expect(getAskUserQuestionDraft("elic_0", signature)).toEqual(draft);
    await clearAskUserQuestionDraft("elic_0", signature);
    expect(getAskUserQuestionDraft("elic_0", signature)).toBeUndefined();
  });

  it("recovers open unsent answers after restart without evicting an older card", async () => {
    await Promise.all(
      Array.from({ length: 21 }, (_, index) =>
        saveAskUserQuestionDraft(`elic_${index}`, signature, draft),
      ),
    );

    vi.resetModules();
    const reloaded = await import("./askUserQuestionDrafts");
    expect(reloaded.getAskUserQuestionDraft("elic_0", signature)).toEqual(draft);
    expect(reloaded.getAskUserQuestionDraft("elic_20", signature)).toEqual(draft);
  });

  it("clears only the acknowledged revision in the submitting account", async () => {
    const id = "elic_0";
    const scope = browserDraftScope();
    const first = await saveAskUserQuestionDraft(id, signature, draft);
    const acknowledgeFirst = captureQuestionDraftAck(id, first.version, scope);
    const second = await saveAskUserQuestionDraft(id, signature, { ...draft, currentIndex: 1 });
    const acknowledgeSecond = captureQuestionDraftAck(id, second.version, scope);
    await acknowledgeFirst({ interactionId: id, revision: first.version });
    await acknowledgeSecond({ interactionId: id, revision: first.version });
    expect(getAskUserQuestionDraft(id, signature)?.currentIndex).toBe(1);
    viewer.id = "account-b";
    expect(getAskUserQuestionDraft(id, signature)).toBeUndefined();
    await acknowledgeSecond({ interactionId: id, revision: second.version });
    viewer.id = "account-a";
    expect(getAskUserQuestionDraft(id, signature)?.currentIndex).toBe(1);
    await acknowledgeSecond({ interactionId: id, revision: second.version });
    expect(getAskUserQuestionDraft(id, signature)).toBeUndefined();
    expect((await saveAskUserQuestionDraft(id, signature, draft, second.version)).status).toBe(
      "conflict",
    );
  });

  it.each([true, false])(
    "clears only the submitted memory-only edit (versioned acknowledgement: %s)",
    async (versioned) => {
      Reflect.deleteProperty(navigator, "locks");
      const id = "elic_memory";
      const first = await saveAskUserQuestionDraft(id, signature, draft);
      expect(first.status).toBe("unavailable");
      const acknowledgeFirst = captureQuestionDraftAck(id, versioned ? first.version : undefined);
      const newer = { ...draft, currentIndex: 1 };
      const second = await saveAskUserQuestionDraft(id, signature, newer);
      await acknowledgeFirst(
        versioned ? { interactionId: id, revision: first.version } : undefined,
      );
      expect(getAskUserQuestionDraft(id, signature)).toEqual(newer);
      const acknowledgeSecond = captureQuestionDraftAck(id, versioned ? second.version : undefined);
      await acknowledgeSecond(
        versioned ? { interactionId: id, revision: second.version } : undefined,
      );
      expect(getAskUserQuestionDraft(id, signature)).toBeUndefined();
    },
  );

  it("keeps a newer fallback edit when its write overlaps an acknowledged clear", async () => {
    const id = "elic_quota";
    const first = await saveAskUserQuestionDraft(id, signature, draft);
    const finish = captureQuestionDraftAck(id, first.version);
    const newer = { ...draft, currentIndex: 1 };
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementationOnce(() => {
      throw new DOMException("Storage full", "QuotaExceededError");
    });
    try {
      const saving = saveAskUserQuestionDraft(id, signature, newer);
      await finish({ interactionId: id, revision: first.version });
      expect((await saving).status).toBe("unavailable");
      expect(getAskUserQuestionDraft(id, signature)).toEqual(newer);
    } finally {
      write.mockRestore();
    }
  });

  it("keeps the winner when two mounted editors save the same revision", async () => {
    const id = "elic_shared";
    const [first, second] = await Promise.all([
      saveAskUserQuestionDraft(id, signature, draft, 0),
      saveAskUserQuestionDraft(id, signature, { ...draft, currentIndex: 1 }, 0),
    ]);
    expect([first.status, second.status]).toEqual(["saved", "conflict"]);
    expect(getAskUserQuestionDraft(id, signature)).toEqual(draft);
  });
});
