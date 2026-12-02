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
