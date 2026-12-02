import { describe, expect, it } from "vitest";
import type { Comment } from "@/hooks/useComments";
import { SESSION_MENTION_HINT } from "@/lib/composerMentions";
import { composerPartsToText } from "@/lib/composerContent";
import { assignLabels } from "@/lib/composerTokens";
import { formatLocalReviewComments } from "@/lib/localReviewComments";
import { serializeReplyDraft } from "@/lib/replyDraft";
import {
  applyViewingMarkerToOutgoing,
  buildOutgoingMessage,
  carriesMessageContext,
  isViewingMarkerEligiblePayload,
  recallDraftRecord,
} from "./outgoingComposerMessage";

const file = { token: "@a.ts", marker: "[Attached: a.ts]" };
const session = { token: "@auth", marker: '[Session: "auth" id=s1 subagent=no]' };
const comment = { id: "c1", body: "Rename this" } as unknown as Comment;
const none = { mentions: [], reviewComments: [] };

describe("buildOutgoingMessage", () => {
  it("sends plain text unchanged", () => {
    expect(buildOutgoingMessage({ text: "hi", quotes: [] }, "hi", none, []).text).toBe("hi");
  });

  it("expands tags, appends review comments and one session hint", () => {
    const { text } = buildOutgoingMessage(
      { text: "Ask @auth about @a.ts", quotes: [] },
      "Ask @auth about @a.ts",
      {
        mentions: [file, session],
        reviewComments: [comment],
      },
      [],
    );
    expect(text).toBe(
      `Ask ${session.marker} about ${file.marker}\n\n` +
        `${formatLocalReviewComments([comment], { includeInstruction: false })}\n\n${SESSION_MENTION_HINT}`,
    );
  });

  it("asks to address review comments when nothing is authored", () => {
    const { text } = buildOutgoingMessage(
      { text: "", quotes: [] },
      "",
      { mentions: [], reviewComments: [comment] },
      [],
    );
    expect(text).toBe(formatLocalReviewComments([comment]));
  });

  it("expands tags in quote preambles and keeps the quote structure", () => {
    const photo = new File([new Uint8Array(1)], "sample.png", { type: "image/png" });
    assignLabels([photo], []);
    const draft = {
      text: "then @a.ts",
      quotes: [{ id: "q", before: "per @auth [image 1]", text: "quoted" }],
    };
    const outgoing = buildOutgoingMessage(
      draft,
      "ignored with quotes",
      { mentions: [file, session], reviewComments: [comment] },
      [photo],
    );
    expect(outgoing.replyDraft).toEqual({
      version: 1,
      quotes: [{ before: `per ${session.marker} `, text: "quoted" }],
      text:
        `then ${file.marker}\n\n${formatLocalReviewComments([comment], { includeInstruction: false })}\n\n` +
        SESSION_MENTION_HINT,
    });
    expect(outgoing.parts?.[0]).toEqual({ type: "text", text: `per ${session.marker} ` });
    expect(outgoing.parts?.[1]).toEqual({ type: "attachment", file: photo });
    expect(composerPartsToText(outgoing.parts!)).toBe(outgoing.text);
    expect(serializeReplyDraft(outgoing.replyDraft!)).toBe(outgoing.text);
    expect(outgoing.text).toContain("> quoted");
  });

  it("snapshots the active viewing file at send time and preserves quote/part/session invariants", () => {
    const first = buildOutgoingMessage(
      { text: "explain this", quotes: [] },
      "explain this",
      { ...none, viewingTarget: { kind: "workspace", path: "src/old.ts" } },
      [],
    );
    expect(first.text).toBe("explain this\n\n[Viewing: src/old.ts]");

    const switched = buildOutgoingMessage(
      { text: "explain this", quotes: [] },
      "explain this",
      { ...none, viewingTarget: { kind: "workspace", path: "src/new.ts" } },
      [],
    );
    expect(switched.text).toBe("explain this\n\n[Viewing: src/new.ts]");

    const dismissed = buildOutgoingMessage(
      { text: "explain this", quotes: [] },
      "explain this",
      { ...none, viewingTarget: null },
      [],
    );
    expect(dismissed.text).toBe("explain this");

    const photo = new File([new Uint8Array(1)], "sample.png", { type: "image/png" });
    assignLabels([photo], []);
    const quotedAndTagged = buildOutgoingMessage(
      {
        text: "check @auth on [image 1]",
        quotes: [{ id: "q", before: "", text: "quoted" }],
      },
      "ignored",
      {
        mentions: [session],
        reviewComments: [comment],
        viewingTarget: { kind: "workspace", path: "docs/design.md" },
      },
      [photo],
    );
    expect(quotedAndTagged.text).toBe(
      `> quoted\n\ncheck ${session.marker} on \n\n` +
        `${formatLocalReviewComments([comment], { includeInstruction: false })}\n\n` +
        `[Viewing: docs/design.md]\n\n${SESSION_MENTION_HINT}`,
    );
    expect(composerPartsToText(quotedAndTagged.parts!)).toBe(quotedAndTagged.text);
    expect(serializeReplyDraft(quotedAndTagged.replyDraft!)).toBe(quotedAndTagged.text);
  });

  it("formats shared-folder viewing targets cleanly when supplied", () => {
    const outgoing = buildOutgoingMessage(
      { text: "summarize", quotes: [] },
      "summarize",
      { ...none, viewingTarget: { kind: "shared", folderId: "sharebox", path: "outbox/note.md" } },
      [],
    );
    expect(outgoing.text).toBe("summarize\n\n[Viewing: shared:sharebox/outbox/note.md]");
  });

  it("tracks viewingBaseDraft separately and recalls authored [Viewing: ...] text, quotes and attachments", () => {
    const photo = new File([new Uint8Array(1)], "shot.png", { type: "image/png" });
    assignLabels([photo], []);
    const baseDraft = {
      quotes: [{ id: "q", before: `per ${session.token}`, text: "quoted" }],
      text: `look at [image 1] and keep\n\n[Viewing: example.md]`,
    };
    const base = buildOutgoingMessage(
      baseDraft,
      "ignored",
      { mentions: [file, session], reviewComments: [], viewingTarget: null },
      [photo],
    );
    const { outgoing, viewingBaseDraft } = applyViewingMarkerToOutgoing(
      base,
      { kind: "workspace", path: "src/live.ts" },
      { tagsSessions: true },
    );

    expect(outgoing.text).toContain("[Viewing: example.md]\n\n[Viewing: src/live.ts]\n\n");
    expect(outgoing.text.endsWith(SESSION_MENTION_HINT)).toBe(true);
    expect(composerPartsToText(outgoing.parts!)).toBe(outgoing.text);
    expect(viewingBaseDraft).toEqual({
      text: base.text,
      replyDraft: base.replyDraft,
      composerParts: base.parts,
      generatedMarker: "[Viewing: src/live.ts]",
    });

    const recalled = recallDraftRecord(
      {
        text: viewingBaseDraft!.text,
        replyDraft: viewingBaseDraft!.replyDraft,
        composerParts: viewingBaseDraft!.composerParts,
        files: [photo],
      },
      { recallFileMentions: true },
    );
    expect(recalled.replyDraft?.quotes[0]?.before).toBe("per @auth");
    expect(recalled.text).toContain("look at [image 1] and keep\n\n[Viewing: example.md]");
    expect(recalled.text).not.toContain("[Viewing: src/live.ts]");
    expect(recalled.text).not.toContain(SESSION_MENTION_HINT);
  });
});

describe("carriesMessageContext", () => {
  const bare = { text: "/review", quotes: [] };
  it.each([
    ["nothing extra", bare, [], none, false],
    ["a viewing target alone", bare, [], { ...none, viewingTarget: "src/app.ts" }, false],
    ["a quote", { ...bare, quotes: [{ id: "q", before: "", text: "x" }] }, [], none, true],
    ["a file", bare, [new File(["x"], "x.txt")], none, true],
    ["a tag", bare, [], { mentions: [file], reviewComments: [] }, true],
    ["a review comment", bare, [], { mentions: [], reviewComments: [comment] }, true],
  ])("with %s: %s", (_label, draft, files, context, expected) => {
    expect(carriesMessageContext(draft, files, context)).toBe(expected);
  });
});

describe("spliceViewingMarkerBeforeHintInParts & mixed inline/tray attachments", () => {
  it("splices [Viewing: ...] before @session hint when a tray attachment trails the parts list", () => {
    const inlineFile = new File([new Uint8Array(1)], "inline.png", { type: "image/png" });
    const trayFile = new File([new Uint8Array(1)], "tray.png", { type: "image/png" });
    assignLabels([inlineFile, trayFile], []);

    const prompt = "check [image 1] with @auth";
    const base = buildOutgoingMessage(
      { quotes: [], text: prompt },
      prompt,
      { mentions: [session], reviewComments: [], viewingTarget: null },
      [inlineFile, trayFile],
    );
    expect(base.parts?.at(-1)).toEqual({ type: "attachment", file: trayFile });

    const { outgoing } = applyViewingMarkerToOutgoing(
      base,
      { kind: "workspace", path: "src/app.ts" },
      { tagsSessions: true },
    );

    expect(outgoing.text).toBe(
      `check  with ${session.marker}\n\n[Viewing: src/app.ts]\n\n${SESSION_MENTION_HINT}`,
    );
    expect(outgoing.parts).toEqual([
      { type: "text", text: "check " },
      { type: "attachment", file: inlineFile },
      {
        type: "text",
        text: ` with ${session.marker}\n\n[Viewing: src/app.ts]\n\n${SESSION_MENTION_HINT}`,
      },
      { type: "attachment", file: trayFile },
    ]);
    expect(composerPartsToText(outgoing.parts!)).toBe(outgoing.text);
  });

  it("keeps inline attachment at the end of user text ahead of spliced [Viewing: ...] and tray file", () => {
    const inlineFile = new File([new Uint8Array(1)], "end-inline.png", { type: "image/png" });
    const trayFile = new File([new Uint8Array(1)], "end-tray.png", { type: "image/png" });
    assignLabels([inlineFile, trayFile], []);

    const prompt = "ask @auth about [image 1]";
    const base = buildOutgoingMessage(
      { quotes: [], text: prompt },
      prompt,
      { mentions: [session], reviewComments: [], viewingTarget: null },
      [inlineFile, trayFile],
    );

    const { outgoing } = applyViewingMarkerToOutgoing(
      base,
      { kind: "workspace", path: "src/end.ts" },
      { tagsSessions: true },
    );

    expect(outgoing.parts).toEqual([
      { type: "text", text: `ask ${session.marker} about` },
      { type: "attachment", file: inlineFile },
      { type: "text", text: `\n\n[Viewing: src/end.ts]\n\n${SESSION_MENTION_HINT}` },
      { type: "attachment", file: trayFile },
    ]);
    expect(composerPartsToText(outgoing.parts!)).toBe(outgoing.text);
  });
});

describe("isViewingMarkerEligiblePayload", () => {
  const known = ["/clear", "/compact", "/new", "/side", "/goal", "/btw", "/login"];

  it.each([
    ["bare ! on codex-native", { text: "!" }, "codex-native", false, false],
    ["whitespace ! on codex-native", { text: "!\n  " }, "codex-native", false, false],
    ["!cmd on codex-native", { text: "!git status" }, "codex-native", false, false],
    ["escaped !! on codex-native", { text: "!!git status" }, "codex-native", false, true],
    ["quoted ! on codex-native", { text: "> q\n\n!git status" }, "codex-native", true, true],
    ["bare ! on claude-native", { text: "!" }, "claude-native", false, false],
    [
      "/side with @file on codex-native",
      { text: "/side [Attached: a.ts] why?" },
      "codex-native",
      true,
      false,
    ],
    ["bare /side on codex-native", { text: "/side" }, "codex-native", false, false],
    ["quoted /side on codex-native", { text: "> q\n\n/side why?" }, "codex-native", true, true],
    [
      "/goal with @file on codex-native",
      { text: "/goal [Attached: a.ts] fix" },
      "codex-native",
      true,
      false,
    ],
    ["bare /goal on codex-native", { text: "/goal" }, "codex-native", false, false],
    [
      "/btw with @file on claude-native",
      { text: "/btw [Attached: a.ts]" },
      "claude-native",
      true,
      false,
    ],
    ["/clear on pi-native", { text: "/clear" }, "pi-native", false, false],
    ["/login on claude-native", { text: "/login" }, "claude-native", false, false],
    ["normal message with @file", { text: "explain [Attached: a.ts]" }, "codex-native", true, true],
  ])("%s -> %s", (_label, partial, harness, hasContext, expected) => {
    const base = {
      sendFiles: undefined,
      parts: undefined,
      replyDraft: undefined,
      ...partial,
    };
    expect(
      isViewingMarkerEligiblePayload(base, {
        harness,
        hasContext,
        isCompact: base.text.trim() === "/compact",
        knownCommands: known,
      }),
    ).toBe(expected);
  });
});
