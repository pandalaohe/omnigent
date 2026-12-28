import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { castAskUserQuestionPayload } from "@/lib/askUserQuestion";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { AttachmentLimits } from "@/lib/attachments";
import {
  FALLBACK_SERVER_INFO,
  type FilesystemAttachmentsInfo,
  type ServerInfo,
} from "@/lib/capabilities";
import { useFileDropTarget } from "@/hooks/useFileDropTarget";
import { useState } from "react";
import * as filesApi from "@/lib/filesApi";
import * as identity from "@/lib/identity";
import { readAskUserQuestionDraft, saveAskUserQuestionDraft } from "@/lib/askUserQuestionDrafts";
import {
  captureQuestionCardInputTarget,
  clearQuestionCardInputTarget,
  insertIntoQuestionCard,
} from "@/lib/questionCardInput";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { AskUserQuestionForm } from "./AskUserQuestionForm";
import { ApprovalCard } from "./ApprovalCard";

vi.mock("@/lib/filesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof filesApi>()),
  uploadFile: vi.fn(),
  isSessionUploadAvailable: vi.fn(),
}));

const fileViewer = {
  openFile: vi.fn(),
  openGithubTab: vi.fn(),
  isChangedPath: () => false,
  conversationId: undefined,
  workspaceRoot: "/opt/work/omnigent/fork/example",
  workspaceHome: "/opt/work/omnigent/fork/example",
};

beforeEach(() => {
  vi.mocked(filesApi.uploadFile).mockReset();
  vi.mocked(filesApi.isSessionUploadAvailable).mockReset();
});
afterEach(() => {
  cleanup();
  clearQuestionCardInputTarget("session-a");
});

function renderAsyncForm(
  specs: { id: string; question: string; options?: { label: string }[] }[],
  onReject = vi.fn(),
  limits?: AttachmentLimits,
  policy?: FilesystemAttachmentsInfo,
  elicitationId?: string,
) {
  const payload = castAskUserQuestionPayload({ questions: specs });
  if (!payload) throw new Error("Expected valid question payload");
  const onSubmit = vi.fn().mockResolvedValue(true);
  const info =
    limits || policy
      ? ({
          ...(limits ? { attachment_limits: limits } : {}),
          ...(policy ? { filesystem_attachments: policy } : {}),
        } as ServerInfo)
      : "loading";
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CapabilitiesProvider info={info}>
        <FileViewerContext.Provider value={fileViewer}>
          <AskUserQuestionForm
            elicitationId={elicitationId}
            questions={payload.questions}
            asyncTarget={{ sessionId: "session-a", cardId: "card-a" }}
            onSubmit={onSubmit}
            onReject={onReject}
          />
        </FileViewerContext.Provider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return onSubmit;
}

describe("async question answer attachments", () => {
  it("opens the file picker from the named icon button and explains it on focus", async () => {
    renderAsyncForm([{ id: "q1", question: "Show the problem" }]);
    const button = screen.getByRole("button", { name: "Add file" });
    expect(button.textContent).toBe("");
    const picker = screen.getByLabelText("Choose answer files");
    expect(picker).not.toHaveAttribute("accept");
    const click = vi.spyOn(picker, "click");
    fireEvent.click(button);
    expect(click).toHaveBeenCalledOnce();
    fireEvent.focus(button);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Add file");
  });

  it("accepts a GIF with blank browser MIME as an answer image", () => {
    renderAsyncForm([{ id: "q1", question: "Show the animation" }], vi.fn(), {
      image_bytes: 1,
      upload_bytes: 100,
    });
    const gif = new File(["GIF89a"], "moving.gif");
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [gif] },
    });
    expect(screen.getByRole("button", { name: "Remove moving.gif" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("rejects an image over the server's configured cap", () => {
    renderAsyncForm([{ id: "q1", question: "Show the problem" }], vi.fn(), {
      image_bytes: 10,
    });
    const image = new File(["sixteen bytes!!!"], "large.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [image] } });
    expect(screen.getByRole("alert")).toHaveTextContent("large.png");
    expect(screen.queryByRole("button", { name: "Remove large.png" })).not.toBeInTheDocument();
  });

  it("accepts a configured image cap beyond the older client fallback", () => {
    renderAsyncForm([{ id: "q1", question: "Show the problem" }], vi.fn(), {
      image_bytes: 64 * 1024 * 1024,
    });
    const image = new File(["png"], "large.png", { type: "image/png" });
    Object.defineProperty(image, "size", { value: 51 * 1024 * 1024 });
    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [image] } });
    expect(screen.getByRole("button", { name: "Remove large.png" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("uploads an image-only answer, preserving its question key", async () => {
    vi.mocked(filesApi.uploadFile).mockResolvedValue({ id: "image-a" } as Awaited<
      ReturnType<typeof filesApi.uploadFile>
    >);
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Show the problem" }]);
    const image = new File(["png"], "problem.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [image] } });
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue("[image 1] ");
    expect(screen.getByRole("button", { name: "Remove problem.png" })).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));

    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "[image 1]" },
        { omnigent_question_images: { q1: ["image-a"] } },
      ),
    );
    expect(filesApi.uploadFile).toHaveBeenCalledWith("session-a", image);
  });

  it("submits all pasted images after the same pending card remounts", async () => {
    vi.mocked(filesApi.uploadFile).mockImplementation(
      async (_session, file) =>
        ({
          id: file.name,
        }) as Awaited<ReturnType<typeof filesApi.uploadFile>>,
    );
    const mount = () =>
      renderAsyncForm(
        [{ id: "q1", question: "Show the problem" }],
        undefined,
        undefined,
        undefined,
        "elicit-remounted-images",
      );
    mount();
    const names = ["one.png", "two.png", "three.png", "four.png"];
    fireEvent.paste(screen.getByTestId("ask-user-question-custom-input"), {
      clipboardData: {
        items: names.map((name) => ({
          kind: "file",
          getAsFile: () => new File([name], name, { type: "image/png" }),
        })),
      },
    });
    cleanup();
    const onSubmit = mount();
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue(
      "[image 1] [image 2] [image 3] [image 4] ",
    );
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "[image 1] [image 2] [image 3] [image 4]" },
        { omnigent_question_images: { q1: names } },
      ),
    );
  });

  it("re-uploads just the missing file when the saved IDs are rejected", async () => {
    vi.mocked(filesApi.uploadFile).mockImplementation(async (_session, file) => {
      const count = vi.mocked(filesApi.uploadFile).mock.calls.filter(([, f]) => f === file).length;
      return { id: `${file.name}-${count}` } as Awaited<ReturnType<typeof filesApi.uploadFile>>;
    });
    vi.mocked(filesApi.isSessionUploadAvailable).mockImplementation(async (_session, id) => {
      return id !== "missing.png-1";
    });
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Show the problem" }]);
    onSubmit.mockResolvedValueOnce(false);
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: {
        files: ["keep.png", "missing.png"].map(
          (name) => new File(["png"], name, { type: "image/png" }),
        ),
      },
    });
    const submit = screen.getByTestId("ask-user-question-submit");
    fireEvent.click(submit);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not submit the answer");
    fireEvent.click(submit);
    await waitFor(() =>
      expect(onSubmit).toHaveBeenLastCalledWith(
        { q1: "[image 1] [image 2]" },
        { omnigent_question_images: { q1: ["keep.png-1", "missing.png-2"] } },
      ),
    );
    expect(filesApi.uploadFile).toHaveBeenCalledTimes(3);
  });

  it("lets the user remove a pasted image before sending", async () => {
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Explain" }]);
    const input = screen.getByTestId("ask-user-question-custom-input");
    const image = new File(["png"], "paste.png", { type: "image/png" });
    fireEvent.paste(input, {
      clipboardData: { items: [{ kind: "file", getAsFile: () => image }] },
    });
    expect(input).toHaveValue("[image 1] ");
    expect(screen.getByRole("button", { name: "Remove paste.png" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Remove paste.png" }));
    expect(screen.queryByRole("button", { name: "Remove paste.png" })).not.toBeInTheDocument();
    expect(input).toHaveValue("");
    fireEvent.change(input, { target: { value: "Text instead" } });
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith({ q1: "Text instead" }, undefined));
    expect(filesApi.uploadFile).not.toHaveBeenCalled();
  });

  it("inserts pasted and picked image tokens at the saved selection", async () => {
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Explain" }]);
    const input = screen.getByTestId("ask-user-question-custom-input") as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: "before after" } });
    act(() => input.setSelectionRange(7, 7));
    fireEvent.select(input);
    const pasted = new File(["a"], "pasted.png", { type: "image/png" });
    fireEvent.paste(input, {
      clipboardData: { items: [{ kind: "file", getAsFile: () => pasted }] },
    });
    expect(input).toHaveValue("before [image 1] after");
    expect(input.selectionStart).toBe("before [image 1] ".length);

    act(() => input.setSelectionRange(0, 7));
    fireEvent.select(input);
    const picked = new File(["b"], "picked.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [picked] },
    });
    expect(input).toHaveValue("[image 2] [image 1] after");
    vi.mocked(filesApi.uploadFile).mockImplementation(
      async (_session, file) =>
        ({
          id: file === pasted ? "pasted-id" : "picked-id",
        }) as Awaited<ReturnType<typeof filesApi.uploadFile>>,
    );
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "[image 2] [image 1] after" },
        { omnigent_question_images: { q1: ["pasted-id", "picked-id"] } },
      ),
    );
  });

  it("removes a live token as a unit while keeping its image attached", async () => {
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Explain" }]);
    const input = screen.getByTestId("ask-user-question-custom-input") as HTMLTextAreaElement;
    const image = new File(["a"], "kept.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [image] } });
    input.setSelectionRange(input.value.length, input.value.length);
    expect(fireEvent.keyDown(input, { key: "Backspace" })).toBe(false);
    expect(input).toHaveValue("");
    expect(screen.getByRole("button", { name: "Remove kept.png" })).toBeInTheDocument();
    vi.mocked(filesApi.uploadFile).mockResolvedValue({ id: "kept-id" } as Awaited<
      ReturnType<typeof filesApi.uploadFile>
    >);
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "" },
        { omnigent_question_images: { q1: ["kept-id"] } },
      ),
    );
  });

  it("compacts numbers after removing a thumbnail and keeps later additions distinct", async () => {
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Explain" }]);
    const input = screen.getByTestId("ask-user-question-custom-input") as HTMLTextAreaElement;
    const first = new File(["a"], "first.png", { type: "image/png" });
    const second = new File(["b"], "second.png", { type: "image/png" });
    const third = new File(["c"], "third.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [first, second] },
    });
    expect(input).toHaveValue("[image 1] [image 2] ");
    fireEvent.click(screen.getByRole("button", { name: "Remove first.png" }));
    expect(input).toHaveValue("[image 1] ");
    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [third] } });
    expect(input).toHaveValue("[image 1] [image 2] ");
    vi.mocked(filesApi.uploadFile).mockImplementation(
      async (_session, file) =>
        ({
          id: file === second ? "second-id" : "third-id",
        }) as Awaited<ReturnType<typeof filesApi.uploadFile>>,
    );
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "[image 1] [image 2]" },
        { omnigent_question_images: { q1: ["second-id", "third-id"] } },
      ),
    );
  });

  it("leaves unknown literal markers alone and sends duplicate live markers with one image", async () => {
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Explain" }]);
    const input = screen.getByTestId("ask-user-question-custom-input");
    fireEvent.change(input, { target: { value: "literal [image 9]" } });
    const image = new File(["a"], "one.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [image] } });
    fireEvent.change(input, { target: { value: "literal [image 9] [image 1] [image 1]" } });
    vi.mocked(filesApi.uploadFile).mockResolvedValue({ id: "one-id" } as Awaited<
      ReturnType<typeof filesApi.uploadFile>
    >);
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "literal [image 9] [image 1] [image 1]" },
        { omnigent_question_images: { q1: ["one-id"] } },
      ),
    );
  });

  it("targets only a selected custom answer and follows the shown question", () => {
    renderAsyncForm([
      { id: "q1", question: "First", options: [{ label: "Skip" }] },
      { id: "q2", question: "Second", options: [{ label: "Skip" }] },
    ]);
    expect(insertIntoQuestionCard("session-a", "before selection")).toBe("absent");
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    act(() => expect(insertIntoQuestionCard("session-a", "first answer")).toBe("inserted"));
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue("first answer");
    fireEvent.click(screen.getByRole("radio", { name: "Skip" }));
    expect(insertIntoQuestionCard("session-a", "after switch")).toBe("absent");
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    expect(insertIntoQuestionCard("session-a", "second not selected")).toBe("absent");
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    act(() => expect(insertIntoQuestionCard("session-a", "second answer")).toBe("inserted"));
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue("second answer");
  });

  it("keeps the caret after repeated routed insertions", () => {
    renderAsyncForm([{ id: "q1", question: "Explain" }]);
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    act(() => expect(insertIntoQuestionCard("session-a", "first")).toBe("inserted"));
    act(() => expect(insertIntoQuestionCard("session-a", "second")).toBe("inserted"));
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue("first\n\nsecond");
  });

  it("detaches a multi-select custom target when the custom option is unchecked", () => {
    const payload = castAskUserQuestionPayload({
      questions: [{ id: "q1", question: "Pick", options: [{ label: "A" }], multiSelect: true }],
    });
    if (!payload) throw new Error("Expected valid question payload");
    render(
      <QueryClientProvider client={new QueryClient()}>
        <FileViewerContext.Provider value={fileViewer}>
          <AskUserQuestionForm
            questions={payload.questions}
            asyncTarget={{ sessionId: "session-a", cardId: "card-a" }}
            onSubmit={vi.fn()}
            onReject={vi.fn()}
          />
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    act(() => expect(insertIntoQuestionCard("session-a", "selected")).toBe("inserted"));
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    expect(insertIntoQuestionCard("session-a", "unselected")).toBe("absent");
  });

  it("sends to the lower selected card even after the upper card receives focus", () => {
    const payload = castAskUserQuestionPayload({
      questions: [{ id: "q1", question: "Explain", options: [{ label: "Skip" }] }],
    });
    if (!payload) throw new Error("Expected valid question payload");
    render(
      <QueryClientProvider client={new QueryClient()}>
        <FileViewerContext.Provider value={fileViewer}>
          <AskUserQuestionForm
            questions={payload.questions}
            asyncTarget={{ sessionId: "session-a", cardId: "upper" }}
            onSubmit={vi.fn()}
            onReject={vi.fn()}
          />
          <AskUserQuestionForm
            questions={payload.questions}
            asyncTarget={{ sessionId: "session-a", cardId: "lower" }}
            onSubmit={vi.fn()}
            onReject={vi.fn()}
          />
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    const toggles = screen.getAllByTestId("ask-user-question-custom-toggle");
    fireEvent.click(toggles[1]);
    fireEvent.click(toggles[0]);
    const fields = screen.getAllByTestId("ask-user-question-custom-input");
    fireEvent.focus(fields[0]);
    act(() => expect(insertIntoQuestionCard("session-a", "targeted")).toBe("inserted"));
    expect(fields[0]).toHaveValue("");
    expect(fields[1]).toHaveValue("targeted");
  });

  it("clears a selected card target on cancellation without waiting for unmount", async () => {
    renderAsyncForm([{ id: "q1", question: "Explain" }]);
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    expect(insertIntoQuestionCard("session-a", "selected")).toBe("inserted");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(insertIntoQuestionCard("session-a", "resolved")).toBe("absent"));
  });

  it("rejects insertion while cancelling and restores the selected target when cancellation fails", async () => {
    let finishCancel!: (accepted: boolean) => void;
    const onReject = vi.fn(
      () =>
        new Promise<boolean>((resolve) => {
          finishCancel = resolve;
        }),
    );
    renderAsyncForm([{ id: "q1", question: "Explain" }], onReject);
    fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
      target: { value: "draft" },
    });
    const captured = captureQuestionCardInputTarget("session-a");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(insertIntoQuestionCard("session-a", "late", [], [], captured)).toBe("rejected");
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    await act(async () => finishCancel(false));
    act(() =>
      expect(insertIntoQuestionCard("session-a", "after failed cancellation")).toBe("inserted"),
    );
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue(
      "draft\n\nafter failed cancellation",
    );
  });

  it("preserves the selected target when the approval consumer reports a failed decline", async () => {
    const submit = vi.fn().mockResolvedValue(false);
    render(
      <QueryClientProvider client={new QueryClient()}>
        <FileViewerContext.Provider value={fileViewer}>
          <ApprovalCard
            elicitationId="card-a"
            cardSessionId="session-a"
            asyncKind="question"
            message="Question"
            phase=""
            policyName=""
            contentPreview=""
            requestedSchema={{}}
            status="pending"
            response={null}
            askUserQuestion={{ questions: [{ id: "q1", question: "Explain" }] }}
            onSubmit={submit}
          />
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.getByText("Could not cancel the question. Try again.")).toBeInTheDocument(),
    );
    act(() => expect(insertIntoQuestionCard("session-a", "retry answer")).toBe("inserted"));
    expect(submit).toHaveBeenCalledWith("card-a", "decline");
  });

  it("keeps each question's text and image separate and retains drafts after a failed upload", async () => {
    vi.mocked(filesApi.uploadFile)
      .mockRejectedValueOnce(new Error("Upload failed"))
      .mockResolvedValueOnce({ id: "image-b" } as Awaited<ReturnType<typeof filesApi.uploadFile>>);
    const onSubmit = renderAsyncForm([
      { id: "q1", question: "First" },
      { id: "q2", question: "Second" },
    ]);
    const first = screen.getByTestId("ask-user-question-custom-input");
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    act(() => expect(insertIntoQuestionCard("session-a", "> first quote")).toBe("inserted"));
    expect(first).toHaveValue("> first quote");
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    expect(insertIntoQuestionCard("session-a", "stale question")).toBe("absent");
    const second = screen.getByTestId("ask-user-question-custom-input");
    const image = new File(["png"], "second.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [image] } });
    expect(second).toHaveValue("[image 1] ");
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Upload failed");
    expect(second).toHaveValue("[image 1] ");
    expect(screen.getByRole("button", { name: "Remove second.png" })).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "> first quote", q2: "[image 1]" },
        { omnigent_question_images: { q2: ["image-b"] } },
      ),
    );
  });

  it("numbers delivered images across questions and preserves question order when uploads finish out of order", async () => {
    let finishFirst: ((value: Awaited<ReturnType<typeof filesApi.uploadFile>>) => void) | null =
      null;
    vi.mocked(filesApi.uploadFile).mockImplementation((_session, file) =>
      file?.name === "first.png"
        ? new Promise((resolve) => {
            finishFirst = resolve;
          })
        : Promise.resolve({ id: "second-id" } as Awaited<ReturnType<typeof filesApi.uploadFile>>),
    );
    const onSubmit = renderAsyncForm([
      { id: "q1", question: "First" },
      { id: "q2", question: "Second" },
    ]);
    const first = new File(["a"], "first.png", { type: "image/png" });
    const second = new File(["b"], "second.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [first] } });
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue("[image 1] ");
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [second] },
    });
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue("[image 1] ");
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() => expect(finishFirst).not.toBeNull());
    await act(async () => {
      finishFirst!({ id: "first-id" } as Awaited<ReturnType<typeof filesApi.uploadFile>>);
    });
    expect(onSubmit).toHaveBeenCalledWith(
      { q1: "[image 1]", q2: "[image 2]" },
      { omnigent_question_images: { q1: ["first-id"], q2: ["second-id"] } },
    );
    expect(filesApi.uploadFile).toHaveBeenCalledWith("session-a", first);
    expect(filesApi.uploadFile).toHaveBeenCalledWith("session-a", second);
    expect(vi.mocked(filesApi.uploadFile).mock.calls).toHaveLength(2);
    const meta = onSubmit.mock.calls[0][1] as {
      omnigent_question_images: Record<string, string[]>;
    };
    expect(Object.keys(meta.omnigent_question_images)).toEqual(["q1", "q2"]);
  });

  it("matches the serialized image order when question ids are numeric strings", async () => {
    vi.mocked(filesApi.uploadFile)
      .mockResolvedValueOnce({ id: "first-id" } as Awaited<ReturnType<typeof filesApi.uploadFile>>)
      .mockResolvedValueOnce({ id: "second-id" } as Awaited<
        ReturnType<typeof filesApi.uploadFile>
      >);
    const onSubmit = renderAsyncForm([
      { id: "2", question: "First" },
      { id: "1", question: "Second" },
    ]);
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [new File(["a"], "first.png", { type: "image/png" })] },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [new File(["b"], "second.png", { type: "image/png" })] },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { "2": "[image 2]", "1": "[image 1]" },
        { omnigent_question_images: { "2": ["first-id"], "1": ["second-id"] } },
      ),
    );
    const meta = onSubmit.mock.calls[0][1] as {
      omnigent_question_images: Record<string, string[]>;
    };
    expect(Object.values(JSON.parse(JSON.stringify(meta.omnigent_question_images))).flat()).toEqual(
      ["second-id", "first-id"],
    );
  });

  it("renumbers delivery after an earlier question's images change following a failed upload", async () => {
    vi.mocked(filesApi.uploadFile).mockRejectedValueOnce(new Error("Upload failed"));
    vi.mocked(filesApi.uploadFile).mockImplementationOnce(
      async () => ({ id: "second-id" }) as Awaited<ReturnType<typeof filesApi.uploadFile>>,
    );
    const onSubmit = renderAsyncForm([
      { id: "q1", question: "First" },
      { id: "q2", question: "Second" },
    ]);
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [new File(["a"], "old.png", { type: "image/png" })] },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [new File(["b"], "second.png", { type: "image/png" })] },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Upload failed");
    expect(onSubmit).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("ask-user-question-prev"));
    fireEvent.click(screen.getByRole("button", { name: "Remove old.png" }));
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: {
        files: [
          new File(["c"], "new.png", { type: "image/png" }),
          new File(["d"], "extra.png", { type: "image/png" }),
        ],
      },
    });
    vi.mocked(filesApi.uploadFile).mockImplementation(
      async (_session, file) =>
        ({ id: file!.name.replace(".png", "-id") }) as Awaited<
          ReturnType<typeof filesApi.uploadFile>
        >,
    );
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue("[image 1] ");
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "[image 1] [image 2]", q2: "[image 3]" },
        { omnigent_question_images: { q1: ["new-id", "extra-id"], q2: ["second-id"] } },
      ),
    );
  });

  it("gives a reused File its own label in each question", () => {
    renderAsyncForm([
      { id: "q1", question: "First" },
      { id: "q2", question: "Second" },
    ]);
    const first = new File(["a"], "first.png", { type: "image/png" });
    const shared = new File(["b"], "shared.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [first, shared] },
    });
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue(
      "[image 1] [image 2] ",
    );
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [shared] },
    });
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue("[image 1] ");
    fireEvent.click(screen.getByTestId("ask-user-question-prev"));
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue(
      "[image 1] [image 2] ",
    );
  });

  it("preserves another editor's memory-only draft during the first upload", async () => {
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("viewer");
    const id = "elicit_upload";
    let finishUpload!: (value: Awaited<ReturnType<typeof filesApi.uploadFile>>) => void;
    vi.mocked(filesApi.uploadFile).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishUpload = resolve;
        }),
    );
    try {
      const submit = renderAsyncForm(
        [{ id: "q1", question: "Show the problem" }],
        undefined,
        undefined,
        undefined,
        id,
      );
      const image = new File(["png"], "photo.png", { type: "image/png" });
      fireEvent.change(screen.getByLabelText("Choose answer files"), {
        target: { files: [image] },
      });
      fireEvent.click(screen.getByTestId("ask-user-question-submit"));
      await waitFor(() => expect(filesApi.uploadFile).toHaveBeenCalledOnce());
      const first = readAskUserQuestionDraft(id).entry!;
      const newer = { ...first.draft, customInputs: { q1: "new edit" } };
      const saved = await saveAskUserQuestionDraft(id, first.signature, newer);
      expect(saved.status).toBe("unavailable");
      finishUpload({ id: "photo" } as Awaited<ReturnType<typeof filesApi.uploadFile>>);
      await waitFor(() => expect(submit).toHaveBeenCalledOnce());
      const submission = submit.mock.calls[0]![2];
      await submission.acknowledgeDraft({ interactionId: id, revision: submission.revision });
      expect(readAskUserQuestionDraft(id).entry?.draft).toEqual(newer);
    } finally {
      viewer.mockRestore();
    }
  });

  it("freezes edits, deletion, navigation, cancellation and injection during upload", async () => {
    let finishUpload: ((value: Awaited<ReturnType<typeof filesApi.uploadFile>>) => void) | null =
      null;
    vi.mocked(filesApi.uploadFile).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishUpload = resolve;
        }),
    );
    const onReject = vi.fn();
    const onSubmit = renderAsyncForm(
      [
        { id: "q1", question: "First" },
        { id: "q2", question: "Second" },
      ],
      onReject,
    );
    fireEvent.change(screen.getByTestId("ask-user-question-custom-input"), {
      target: { value: "original answer" },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    fireEvent.focus(screen.getByTestId("ask-user-question-custom-input"));
    const image = new File(["png"], "pending.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [image] } });
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() => expect(finishUpload).not.toBeNull());

    const second = screen.getByTestId("ask-user-question-custom-input");
    expect(second).toBeDisabled();
    expect(screen.getByRole("button", { name: "Remove pending.png" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(screen.getByTestId("ask-user-question-prev")).toBeDisabled();
    fireEvent.change(second, { target: { value: "changed after submit" } });
    fireEvent.click(screen.getByRole("button", { name: "Remove pending.png" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(insertIntoQuestionCard("session-a", "late quote")).toBe("rejected");
    expect(onReject).not.toHaveBeenCalled();
    expect(onSubmit).not.toHaveBeenCalled();

    await act(async () => {
      finishUpload!({ id: "image-pending" } as Awaited<ReturnType<typeof filesApi.uploadFile>>);
    });
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "original answer", q2: "[image 1]" },
        { omnigent_question_images: { q2: ["image-pending"] } },
      ),
    );
  });

  it("omits comment ids after its staged screenshot is removed", async () => {
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Review" }]);
    const field = screen.getByTestId("ask-user-question-custom-input");
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    const screenshot = new File(["png"], "comment.png", { type: "image/png" });
    act(() =>
      expect(
        insertIntoQuestionCard(
          "session-a",
          "Please fix the marked line.",
          [screenshot],
          ["comment-a"],
        ),
      ).toBe("inserted"),
    );
    expect(field).toHaveValue("Please fix the marked line. [image 1] ");
    fireEvent.click(screen.getByRole("button", { name: "Remove comment.png" }));
    expect(field).toHaveValue("Please fix the marked line. ");
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith({ q1: "Please fix the marked line." }, undefined),
    );
  });

  it("keeps a staged comment image marker and its comment association on submit", async () => {
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Review" }]);
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    const screenshot = new File(["png"], "marked.png", { type: "image/png" });
    act(() =>
      expect(
        insertIntoQuestionCard("session-a", "Review this line.", [screenshot], ["comment-a"]),
      ).toBe("inserted"),
    );
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue(
      "Review this line. [image 1] ",
    );
    vi.mocked(filesApi.uploadFile).mockResolvedValue({ id: "marked-id" } as Awaited<
      ReturnType<typeof filesApi.uploadFile>
    >);
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "Review this line. [image 1]" },
        { omnigent_question_images: { q1: ["marked-id"] }, omnigent_comment_ids: ["comment-a"] },
      ),
    );
  });

  it("omits comment ids when the staged text is replaced or its custom answer is deselected", async () => {
    const onSubmit = renderAsyncForm([
      { id: "q1", question: "Review", options: [{ label: "Skip" }] },
    ]);
    const field = screen.getByTestId("ask-user-question-custom-input");
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    act(() =>
      expect(
        insertIntoQuestionCard("session-a", "Please fix the marked line.", [], ["comment-a"]),
      ).toBe("inserted"),
    );
    fireEvent.change(field, { target: { value: "Different request" } });
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith({ q1: "Different request" }, undefined),
    );

    onSubmit.mockClear();
    fireEvent.change(field, { target: { value: "Please fix the marked line." } });
    fireEvent.click(screen.getByRole("radio", { name: "Skip" }));
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith({ q1: "Skip" }, undefined));
  });

  it("attaches image, video, and PDF files by picker, paste, and drag, showing composer chips", async () => {
    vi.mocked(filesApi.uploadFile).mockImplementation(
      async (_session, file) =>
        ({
          id: `${file.name}-id`,
          filename: file.name,
          bytes: file.size,
          created_at: 0,
        }) as Awaited<ReturnType<typeof filesApi.uploadFile>>,
    );
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Share repro artifacts" }]);
    const image = new File(["png"], "shot.png", { type: "image/png" });
    const video = new File(["mp4data"], "repro.mp4", { type: "video/mp4" });
    const pdf = new File(["%PDF-1.7"], "spec.pdf", { type: "application/pdf" });

    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [image] } });
    const input = screen.getByTestId("ask-user-question-custom-input");
    fireEvent.paste(input, {
      clipboardData: { items: [{ kind: "file", getAsFile: () => video }] },
    });
    fireEvent.drop(screen.getByTestId("ask-user-question-form"), {
      dataTransfer: { types: ["Files"], files: [pdf] },
    });

    expect(input).toHaveValue("[image 1] [file 1] [file 2] ");
    expect(screen.getByRole("button", { name: "Remove shot.png" })).toBeInTheDocument();
    expect(screen.getByText("repro.mp4")).toBeInTheDocument();
    expect(screen.getByText("MP4 · 7 B")).toBeInTheDocument();
    expect(screen.getByText("spec.pdf")).toBeInTheDocument();
    expect(screen.getByText("PDF · 8 B")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "[image 1] [file 1] [file 2]" },
        { omnigent_question_images: { q1: ["shot.png-id", "repro.mp4-id", "spec.pdf-id"] } },
      ),
    );
  });

  it("renumbers image and non-image file tokens independently across questions", async () => {
    vi.mocked(filesApi.uploadFile).mockImplementation(
      async (_session, file) =>
        ({
          id: `${file.name}-id`,
          filename: file.name,
          bytes: file.size,
          created_at: 0,
        }) as Awaited<ReturnType<typeof filesApi.uploadFile>>,
    );
    const onSubmit = renderAsyncForm([
      { id: "q1", question: "First" },
      { id: "q2", question: "Second" },
    ]);
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: {
        files: [
          new File(["a"], "one.png", { type: "image/png" }),
          new File(["v"], "clip.mp4", { type: "video/mp4" }),
        ],
      },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-next"));
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: {
        files: [
          new File(["b"], "two.png", { type: "image/png" }),
          new File(["p"], "notes.pdf", { type: "application/pdf" }),
        ],
      },
    });
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "[image 1] [file 1]", q2: "[image 2] [file 2]" },
        {
          omnigent_question_images: {
            q1: ["one.png-id", "clip.mp4-id"],
            q2: ["two.png-id", "notes.pdf-id"],
          },
        },
      ),
    );
  });

  it("refuses oversize videos and PDFs with the configured limit named", () => {
    renderAsyncForm([{ id: "q1", question: "Attach files" }], vi.fn(), {
      file_bytes: 2 * 1024 * 1024,
      pdf_bytes: 1024 * 1024,
    });
    const bigVideo = new File(["mp4"], "long-demo.mp4", { type: "video/mp4" });
    Object.defineProperty(bigVideo, "size", { value: 3 * 1024 * 1024 });
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [bigVideo] },
    });
    expect(screen.getByRole("alert")).toHaveTextContent("long-demo.mp4");
    expect(screen.getByRole("alert")).toHaveTextContent("2 MB");
    expect(screen.queryByText("long-demo.mp4")).not.toBeInTheDocument();

    const bigPdf = new File(["pdf"], "huge.pdf", { type: "application/pdf" });
    Object.defineProperty(bigPdf, "size", { value: 2 * 1024 * 1024 });
    fireEvent.change(screen.getByLabelText("Choose answer files"), { target: { files: [bigPdf] } });
    expect(screen.getByRole("alert")).toHaveTextContent("huge.pdf");
    expect(screen.getByRole("alert")).toHaveTextContent("1 MB");
  });

  it("follows the server filesystem attachment policy for picker accept and validation", () => {
    renderAsyncForm([{ id: "q1", question: "Attach files" }], vi.fn(), undefined, {
      extensions: [".zip"],
      all_types: false,
    });
    const picker = screen.getByLabelText("Choose answer files");
    expect(picker).toHaveAttribute(
      "accept",
      "image/*,application/pdf,text/*,application/json,.tsv,.zip",
    );
    const blocked = new File(["mp4"], "clip.mp4", { type: "video/mp4" });
    fireEvent.change(picker, { target: { files: [blocked] } });
    expect(screen.getByRole("alert")).toHaveTextContent("clip.mp4");
    expect(screen.queryByText("clip.mp4")).not.toBeInTheDocument();
  });

  it("claims dropped files without duplicating them to an enclosing chat drop target", () => {
    const outerFiles = vi.fn();
    const payload = castAskUserQuestionPayload({
      questions: [{ id: "q1", question: "Drop here" }],
    });
    if (!payload) throw new Error("Expected valid question payload");
    function Wrapped() {
      const [outer, setOuter] = useState<HTMLElement | null>(null);
      const outerActive = useFileDropTarget(outer, outerFiles);
      return (
        <div ref={setOuter} data-testid="chat-surface" data-drag={outerActive ? "yes" : "no"}>
          <AskUserQuestionForm
            questions={payload!.questions}
            asyncTarget={{ sessionId: "session-a", cardId: "card-a" }}
            onSubmit={vi.fn()}
            onReject={vi.fn()}
          />
        </div>
      );
    }
    render(
      <QueryClientProvider client={new QueryClient()}>
        <FileViewerContext.Provider value={fileViewer}>
          <Wrapped />
        </FileViewerContext.Provider>
      </QueryClientProvider>,
    );
    const video = new File(["mp4"], "screen.mp4", { type: "video/mp4" });
    fireEvent.dragEnter(screen.getByTestId("chat-surface"), {
      dataTransfer: { types: ["Files"], files: [] },
    });
    fireEvent.dragEnter(screen.getByTestId("ask-user-question-form"), {
      dataTransfer: { types: ["Files"], files: [] },
    });
    fireEvent.drop(screen.getByTestId("ask-user-question-form"), {
      dataTransfer: { types: ["Files"], files: [video] },
    });
    expect(screen.getByText("screen.mp4")).toBeInTheDocument();
    expect(outerFiles).not.toHaveBeenCalled();
    expect(screen.getByTestId("chat-surface")).toHaveAttribute("data-drag", "no");
  });

  it("reuses completed and in-flight upload promises when retrying after a partial failure", async () => {
    let resolveVideo!: (value: Awaited<ReturnType<typeof filesApi.uploadFile>>) => void;
    let pdfAttempts = 0;
    vi.mocked(filesApi.uploadFile).mockImplementation(async (_session, file) => {
      if (file.name === "repro.mp4") {
        return new Promise((resolve) => {
          resolveVideo = resolve;
        });
      }
      pdfAttempts += 1;
      if (pdfAttempts === 1) throw new Error("PDF upload failed");
      return { id: "pdf-id", filename: "spec.pdf", bytes: file.size, created_at: 0 };
    });
    const onSubmit = renderAsyncForm([{ id: "q1", question: "Share artifacts" }]);
    const video = new File(["mp4"], "repro.mp4", { type: "video/mp4" });
    const pdf = new File(["pdf"], "spec.pdf", { type: "application/pdf" });
    fireEvent.change(screen.getByLabelText("Choose answer files"), {
      target: { files: [video, pdf] },
    });

    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    expect(await screen.findByRole("alert")).toHaveTextContent("PDF upload failed");
    expect(onSubmit).not.toHaveBeenCalled();

    // Retry while repro.mp4 is still in flight: it must reuse the pending promise.
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await act(async () => {
      resolveVideo({ id: "video-id", filename: "repro.mp4", bytes: video.size, created_at: 0 });
    });
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "[file 1] [file 2]" },
        { omnigent_question_images: { q1: ["video-id", "pdf-id"] } },
      ),
    );
    const uploadedNames = vi.mocked(filesApi.uploadFile).mock.calls.map(([, file]) => file.name);
    expect(uploadedNames.filter((name) => name === "repro.mp4")).toHaveLength(1);
    expect(uploadedNames.filter((name) => name === "spec.pdf")).toHaveLength(2);
  });

  it("keeps async custom-answer attachments and radio focus working when CodeMirror composer is enabled", async () => {
    vi.mocked(filesApi.uploadFile).mockResolvedValue({
      id: "pdf-cm-id",
      filename: "notes.pdf",
      bytes: 8,
      created_at: 0,
    } as Awaited<ReturnType<typeof filesApi.uploadFile>>);
    const payload = castAskUserQuestionPayload({
      questions: [
        {
          id: "q1",
          header: "Artifact",
          question: "Attach notes",
          options: [{ label: "Skip" }],
        },
      ],
    });
    if (!payload) throw new Error("Expected valid question payload");
    const onSubmit = vi.fn().mockResolvedValue(true);
    const codeMirrorInfo: ServerInfo = {
      ...FALLBACK_SERVER_INFO,
      features: { chat_composer_codemirror: true },
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CapabilitiesProvider info={codeMirrorInfo}>
          <FileViewerContext.Provider value={fileViewer}>
            <AskUserQuestionForm
              questions={payload.questions}
              asyncTarget={{ sessionId: "session-a", cardId: "card-cm" }}
              onSubmit={onSubmit}
              onReject={vi.fn()}
            />
          </FileViewerContext.Provider>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );

    // Selecting the custom radio focuses the native textarea and keeps Submit
    // disabled until text or a file is provided.
    fireEvent.click(screen.getByTestId("ask-user-question-custom-toggle"));
    const input = screen.getByTestId("ask-user-question-custom-input");
    expect(input.tagName).toBe("TEXTAREA");
    expect(input).toHaveFocus();
    expect(screen.getByTestId("ask-user-question-submit")).toBeDisabled();

    fireEvent.change(input, { target: { value: "See attached " } });
    const pdf = new File(["%PDF-1.7"], "notes.pdf", { type: "application/pdf" });
    fireEvent.paste(input, {
      clipboardData: { items: [{ kind: "file", getAsFile: () => pdf }] },
    });
    expect(screen.getByText("notes.pdf")).toBeInTheDocument();
    expect(screen.getByTestId("ask-user-question-submit")).toBeEnabled();

    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(onSubmit).toHaveBeenCalledWith(
        { q1: "See attached [file 1]" },
        { omnigent_question_images: { q1: ["pdf-cm-id"] } },
      ),
    );
  });
});
