import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AskUserQuestionForm } from "@/components/blocks/AskUserQuestionForm";
import { showToast } from "@/components/ui/toast";
import { useAddComment } from "@/hooks/useComments";
import { CommentsPanel } from "@/shell/CommentsPanel";
import { useAnnotationSubmit } from "@/shell/annotate/useAnnotationSubmit";
import { castAskUserQuestionPayload } from "./askUserQuestion";
import {
  addressInsertedComments,
  captureCommentInsertion,
  commentDelivery,
  useCommentInput,
} from "./commentDelivery";
import type * as Identity from "./identity";
import { authenticatedFetch } from "./identity";

vi.mock("@/components/ui/toast", () => ({ showToast: vi.fn() }));
vi.mock("./identity", async (original) => ({
  ...(await original<typeof Identity>()),
  authenticatedFetch: vi.fn(),
}));

const request = vi.mocked(authenticatedFetch);
const response = (text: string) =>
  Response.json({ formatted_message: text, sent_comment_ids: ["new"] });

afterEach(() => {
  cleanup();
  commentDelivery.write("batch");
  vi.resetAllMocks();
});

function panel() {
  return render(
    <CommentsPanel
      conversationId="session"
      commentPath="plan.md"
      comments={[]}
      addressedComments={[]}
      activeSelection={null}
      onAddComment={vi.fn()}
      onAddressAll={vi.fn()}
      onEditComment={vi.fn()}
      onDeleteComment={vi.fn()}
      canAddress
      addressPending={false}
    />,
  );
}

describe("comment delivery on this device", () => {
  it("defaults to batch and remembers a local choice across viewers", () => {
    const first = panel();
    expect(screen.getByRole("button", { name: "Address All" })).toBeVisible();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "cursor" } });
    first.unmount();
    panel();
    expect(screen.getByRole("combobox")).toHaveValue("cursor");
    expect(screen.queryByRole("button", { name: "Address All" })).toBeNull();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "batch" } });
    expect(captureCommentInsertion("session")).toBeNull();
  });

  it("formats only the new file comment and falls back to the session composer", async () => {
    commentDelivery.write("cursor");
    const insert = vi.fn(() => true);
    renderHook(() => useCommentInput("session", null, insert));
    const client = new QueryClient();
    const { result } = renderHook(() => useAddComment("session"), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    const row = { path: "plan.md", start_index: 3, end_index: 6, body: "Review" };
    request.mockResolvedValueOnce(Response.json({ ...row, id: "new" }));
    request.mockResolvedValueOnce(response("Location: plan.md\nReview"));
    await result.current.mutateAsync(row);
    expect(insert).toHaveBeenCalledWith("Location: plan.md\nReview", [], ["new"]);
    expect(request).toHaveBeenCalledTimes(2);
    expect(JSON.parse(String(request.mock.calls[1][1]?.body))).toEqual({
      comment_ids: ["new"],
      mark_addressed: false,
    });
  });

  it("keeps a selected range in the last focused card and advances its caret", async () => {
    commentDelivery.write("cursor");
    const payload = castAskUserQuestionPayload({ questions: [{ id: "q", question: "Notes" }] });
    if (!payload) throw new Error("Invalid test question");
    const composer = vi.fn(() => true);
    const { result } = renderHook(() => useCommentInput("session", null, composer));
    render(
      <QueryClientProvider client={new QueryClient()}>
        {["first", "second"].map((cardId) => (
          <AskUserQuestionForm
            key={cardId}
            asyncTarget={{ sessionId: "session", cardId }}
            questions={payload.questions}
            onSubmit={vi.fn()}
            onReject={vi.fn()}
          />
        ))}
      </QueryClientProvider>,
    );
    const [field, other] = screen.getAllByTestId<HTMLTextAreaElement>(
      "ask-user-question-custom-input",
    );
    fireEvent.focus(field);
    fireEvent.change(field, { target: { value: "headtail" } });
    field.setSelectionRange(1, 4);
    fireEvent.select(field);
    fireEvent.blur(field);
    request.mockResolvedValueOnce(response("one")).mockResolvedValueOnce(response("two"));
    await act(async () => {
      await captureCommentInsertion("session")?.("new");
      await captureCommentInsertion("session")?.("new");
    });
    expect(field).toHaveValue("head\n\none\n\ntwo\n\ntail");
    expect(other).toHaveValue("");
    result.current();
    request.mockResolvedValueOnce(response("next"));
    await captureCommentInsertion("session")?.("new");
    expect(composer).toHaveBeenCalledWith("next", [], ["new"]);
  });

  it("keeps the preset answer chosen while formatting a card insertion", async () => {
    commentDelivery.write("cursor");
    const payload = castAskUserQuestionPayload({
      questions: [{ id: "q", question: "Notes", options: [{ label: "Skip" }] }],
    });
    if (!payload) throw new Error("Invalid test question");
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AskUserQuestionForm
          asyncTarget={{ sessionId: "session", cardId: "card" }}
          questions={payload.questions}
          onSubmit={vi.fn()}
          onReject={vi.fn()}
        />
      </QueryClientProvider>,
    );
    const field = screen.getByTestId("ask-user-question-custom-input");
    fireEvent.focus(field);
    fireEvent.change(field, { target: { value: "existing" } });
    request.mockResolvedValueOnce(response("pending"));
    const pending = captureCommentInsertion("session")?.("new");
    const skip = screen.getByRole("radio", { name: "Skip" });
    fireEvent.click(skip);
    await act(async () => pending);
    expect(skip).toBeChecked();
    expect(field).toHaveValue("existing");
  });

  it("never redirects a pending insert to the next question or another session", async () => {
    commentDelivery.write("cursor");
    const insert = vi.fn(() => true);
    const hook = renderHook((key) => useCommentInput("session", key, insert), {
      initialProps: "a",
    });
    hook.result.current();
    request.mockResolvedValueOnce(response("note"));
    const pending = captureCommentInsertion("session")?.("new");
    hook.rerender("b");
    hook.result.current();
    await pending;
    await captureCommentInsertion("elsewhere")?.("new");
    expect(showToast).toHaveBeenCalledTimes(2);
    expect(insert).not.toHaveBeenCalled();
  });

  it("refreshes partial updates and retains only failed comment IDs for retry", async () => {
    const client = new QueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    renderHook(() => useCommentInput("partial", null, () => true));
    for (const id of ["a", "b"]) {
      request.mockResolvedValueOnce(
        Response.json({ formatted_message: id, sent_comment_ids: [id] }),
      );
    }
    const insert = captureCommentInsertion("partial", "cursor");
    await Promise.all([insert?.("a"), insert?.("b")]);
    request.mockResolvedValueOnce(Response.json({})).mockResolvedValueOnce(Response.error());
    await addressInsertedComments("partial", "a b", [], client);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["comments", "partial"] });
    request.mockResolvedValueOnce(Response.json({}));
    await addressInsertedComments("partial", "a b", [], client);
    expect(request).toHaveBeenCalledTimes(5);
    expect(request.mock.calls[4][0]).toBe("/v1/sessions/partial/comments/b");
  });

  it("addresses a browser annotation only after delivery with its screenshot intact", async () => {
    const insert = vi.fn((_text: string, _files: File[]) => true);
    renderHook(() => useCommentInput("session", null, insert));
    const { result } = renderHook(() =>
      useAnnotationSubmit({ sessionId: "session", path: "https://example.test/", comments: [] }),
    );
    request.mockResolvedValueOnce(Response.json({ id: "new" }));
    request.mockResolvedValueOnce(
      Response.json({
        formatted_message: "Browser\nElement annotation 1 (image 1)\nUser comment: note",
        sent_comment_ids: ["new"],
        attachments: [{ file_id: "shot", filename: "shot.png", comment_id: "new" }],
      }),
    );
    request.mockResolvedValueOnce(
      new Response("image", { headers: { "Content-Type": "image/png" } }),
    );
    result.current(
      {
        v: 1,
        kind: "element",
        page: { url: "https://example.test/", title: "", vw: 800, vh: 600, sx: 0, sy: 0, dpr: 1 },
        target: {
          label: "Title",
          css: "h1",
          xpath: "//h1",
          quote: { exact: "Title", prefix: "", suffix: "" },
          fingerprint: "title",
          neighborText: "",
          tag: "H1",
          id: "",
          role: "",
          ariaLabel: "",
          text: "Title",
        },
        rect: { x: 0, y: 0, w: 40, h: 20 },
        region: null,
        selectedText: "",
        console: [],
        network: [],
        screenshot: null,
      },
      null,
      "note",
      "insert",
    );
    await waitFor(() =>
      expect(insert).toHaveBeenCalledWith(
        "Browser\nElement annotation\nUser comment: note",
        [expect.objectContaining({ name: "shot.png" })],
        ["new"],
      ),
    );
    expect(request).toHaveBeenCalledTimes(3);
    const [text, files] = insert.mock.calls[0];
    await addressInsertedComments("session", text, [], null);
    await addressInsertedComments("session", "changed", files, null);
    await addressInsertedComments("elsewhere", text, files, null);
    expect(request).toHaveBeenCalledTimes(3);
    request.mockResolvedValueOnce(Response.json({}));
    await addressInsertedComments("session", text, files, null);
    await addressInsertedComments("session", text, files, null);
    expect(request).toHaveBeenCalledTimes(4);
    expect(request).toHaveBeenLastCalledWith(
      "/v1/sessions/session/comments/new",
      expect.objectContaining({ method: "PATCH" }),
    );
  });
});
