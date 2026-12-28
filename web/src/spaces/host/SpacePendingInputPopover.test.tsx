import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useRef } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useApproveHotkey } from "@/hooks/useApproveHotkey";
import { useApprovalVerdicts } from "@/components/approvals/pendingApprovals";
import type { Conversation } from "@/hooks/useConversations";
import * as viewport from "@/hooks/useIsMobileViewport";
import type { InboxItem } from "@/lib/inbox";
import { collectInboxItems } from "@/lib/inbox";
import {
  askUserQuestionSignature,
  clearAskUserQuestionDraft,
  readAskUserQuestionDraft,
  saveAskUserQuestionDraft,
} from "@/lib/askUserQuestionDrafts";
import {
  clearQuestionCardInputTarget,
  insertIntoQuestionCard,
  setQuestionCardInputTarget,
} from "@/lib/questionCardInput";
import {
  resetLocalElicitationResolutionsForTests,
  useLocalElicitationResolutions,
} from "@/lib/localElicitationResolutions";
import * as sessionsApi from "@/lib/sessionsApi";
import { useChatStore } from "@/store/chatStore";

import { SpacePendingInputPopover } from "./SpacePendingInputPopover";

vi.mock("@/lib/sessionsApi", async (importActual) => ({
  ...(await importActual<typeof sessionsApi>()),
  approve: vi.fn(),
}));
vi.mock("@/hooks/useIsMobileViewport", async (importActual) => ({
  ...(await importActual<typeof viewport>()),
  useIsMobileViewport: vi.fn(() => false),
}));

function conversation(overrides: Partial<Conversation> = {}): Conversation {
  return {
    id: "sess_1",
    title: "Deploy check",
    updated_at: 1_700_000_000,
    created_at: 1_700_000_000,
    pending_elicitations_count: 1,
    ...overrides,
  } as Conversation;
}

function items(row: Conversation, ...messages: [string, string][]): InboxItem[] {
  return collectInboxItems([
    {
      row,
      pendingElicitations: messages.map(([id, message]) => ({
        elicitation_id: id,
        params: { message, mode: "form", requested_schema: {} },
      })),
    },
  ]);
}

function guidedItems(row: Conversation, childId: string, fingerprint: string): InboxItem[] {
  return collectInboxItems([
    {
      row,
      pendingElicitations: [
        {
          elicitation_id: "eli_guided",
          params: {
            message: "Run the deployment check?",
            mode: "form",
            requested_schema: {},
            async_kind: "approval",
            target_session_id: childId,
            decline_guidance_v1: true,
            decline_guidance_structured: true,
            decline_guidance_fingerprint: fingerprint,
          },
        },
      ],
    },
  ]);
}

function Harness({
  list,
  onClose,
  failed = false,
}: {
  list: InboxItem[];
  onClose: () => void;
  failed?: boolean;
}) {
  const areaRef = useRef<HTMLDivElement>(null);
  const verdicts = useApprovalVerdicts(list, "1");
  return (
    <div ref={areaRef}>
      <SpacePendingInputPopover
        title="Deploy check"
        items={list}
        failed={failed}
        verdicts={verdicts}
        anchor={{ x: 10, y: 10, width: 40, height: 20 }}
        areaRef={areaRef}
        onClose={onClose}
      />
    </div>
  );
}

function AnsweredIds() {
  const { answeredElicitationIds } = useLocalElicitationResolutions();
  return <output data-testid="answered">{[...answeredElicitationIds].join(",")}</output>;
}

function renderPopover(list: InboxItem[], onClose = vi.fn(), failed = false) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = (next: InboxItem[]) => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <Harness list={next} onClose={onClose} failed={failed} />
        <AnsweredIds />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(tree(list));
  return { onClose, setItems: (next: InboxItem[]) => view.rerender(tree(next)) };
}

const armed = () => screen.getByTestId("space-pending-input-cards").hasAttribute("data-armed");
/** A mouse press: down and up on `element`, then its click. */
const press = (element: Element) => {
  fireEvent.pointerDown(element);
  fireEvent.pointerUp(element);
  fireEvent.click(element, { detail: 1 });
};
const waitUntilArmed = () => waitFor(() => expect(armed()).toBe(true));

beforeEach(() => {
  vi.mocked(sessionsApi.approve).mockReset();
  vi.mocked(sessionsApi.approve).mockResolvedValue(
    {} as Awaited<ReturnType<typeof sessionsApi.approve>>,
  );
});

afterEach(() => {
  resetLocalElicitationResolutionsForTests();
  vi.mocked(viewport.useIsMobileViewport).mockReturnValue(false);
});

describe("SpacePendingInputPopover", () => {
  it("keeps a rejected draft and submits a deliberate retry only once to the original child", async () => {
    vi.mocked(viewport.useIsMobileViewport).mockReturnValue(true);
    vi.mocked(sessionsApi.approve).mockRejectedValueOnce(
      new sessionsApi.ApiError("Invalid guidance", 422, null),
    );
    renderPopover(guidedItems(conversation({ permission_level: null }), "sess_child", "original"));

    fireEvent.click(screen.getByRole("button", { name: "Reject with guidance" }));
    const reason = screen.getByRole("textbox", { name: "Why are you rejecting this?" });
    const next = screen.getByRole("textbox", { name: "What should the session do next?" });
    const confirm = screen.getByRole("button", { name: "Confirm rejection with guidance" });
    fireEvent.change(reason, { target: { value: "The target has not been verified." } });
    expect(confirm).toBeDisabled();
    fireEvent.change(next, { target: { value: "Check the staging result." } });
    fireEvent.click(confirm);

    expect(await screen.findByRole("alert")).toHaveTextContent("Your draft is still here.");
    expect(reason).toHaveValue("The target has not been verified.");
    expect(next).toHaveValue("Check the staging result.");
    const expected = {
      action: "decline",
      content: {
        decline_reason: "The target has not been verified.",
        next_step: "Check the staging result.",
        decline_guidance_version: 2,
        request_fingerprint: "original",
      },
    };
    expect(sessionsApi.approve).toHaveBeenCalledExactlyOnceWith(
      "sess_child",
      "eli_guided",
      expected,
    );

    fireEvent.click(confirm);
    fireEvent.click(confirm);
    await waitFor(() => expect(screen.getByTestId("answered")).toHaveTextContent("eli_guided"));
    expect(sessionsApi.approve).toHaveBeenCalledTimes(2);
    expect(sessionsApi.approve).toHaveBeenLastCalledWith("sess_child", "eli_guided", expected);
    expect(screen.queryByRole("textbox", { name: "Why are you rejecting this?" })).toBeNull();
  });

  it("discards guided drafts when the bound child changes or access is revoked", () => {
    const row = conversation({ permission_level: null });
    const { setItems } = renderPopover(guidedItems(row, "sess_first", "first"));
    const openEditor = () =>
      fireEvent.click(screen.getByRole("button", { name: "Reject with guidance" }));
    const reason = () => screen.getByRole("textbox", { name: "Why are you rejecting this?" });
    openEditor();
    fireEvent.change(reason(), { target: { value: "Draft for the first child" } });
    setItems(guidedItems(row, "sess_second", "second"));
    openEditor();
    expect(reason()).toHaveValue("");
    fireEvent.change(reason(), { target: { value: "Draft before revocation" } });

    setItems(guidedItems({ ...row, permission_level: 0 }, "sess_second", "second"));
    expect(screen.queryByRole("button", { name: "Reject with guidance" })).toBeNull();
    setItems(guidedItems(row, "sess_second", "second"));
    openEditor();
    expect(reason()).toHaveValue("");
    expect(sessionsApi.approve).not.toHaveBeenCalled();
  });

  it("leaves a rebound request pending when the original rejection settles late", async () => {
    type ApprovalResponse = Awaited<ReturnType<typeof sessionsApi.approve>>;
    let finishRejection!: (response: ApprovalResponse) => void;
    const submitted = new Promise<ApprovalResponse>((resolve) => {
      finishRejection = resolve;
    });
    vi.mocked(sessionsApi.approve).mockReturnValueOnce(submitted);
    const row = conversation({ permission_level: null });
    const { setItems } = renderPopover(guidedItems(row, "sess_first", "first"));
    fireEvent.click(screen.getByRole("button", { name: "Reject with guidance" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Why are you rejecting this?" }), {
      target: { value: "The first result is stale." },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "What should the session do next?" }), {
      target: { value: "Read the current result." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Confirm rejection with guidance" }));
    expect(sessionsApi.approve).toHaveBeenCalledTimes(1);

    setItems(guidedItems(row, "sess_second", "second"));
    await act(async () => {
      finishRejection({} as ApprovalResponse);
    });

    expect(screen.getByTestId("answered")).toBeEmptyDOMElement();
    expect(screen.getByRole("button", { name: "Reject with guidance" })).toBeEnabled();
    expect(sessionsApi.approve).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["approval_blind flag", { approval_blind: true }, false, "resolve"],
    ["approval_blind flag", { approval_blind: true }, true, "reject"],
    ["raw source-only blind", { approval_advice: { source: "blind" } }, false, "resolve"],
    ["raw source-only blind", { approval_advice: { source: "blind" } }, true, "reject"],
    ["raw status-only blind", { approval_advice: { status: "blind" } }, false, "resolve"],
    ["raw status-only blind", { approval_advice: { status: "blind" } }, true, "reject"],
  ] as const)(
    "revokes guidance and drops stale %s callback (offered=%s, settle=%s)",
    async (_label, blindPatch, offered, settle) => {
      type ApprovalResponse = Awaited<ReturnType<typeof sessionsApi.approve>>;
      let resolveReq!: (response: ApprovalResponse) => void;
      let rejectReq!: (error: unknown) => void;
      const pending = new Promise<ApprovalResponse>((resolve, reject) => {
        resolveReq = resolve;
        rejectReq = reject;
      });
      vi.mocked(sessionsApi.approve).mockReturnValueOnce(pending);
      const row = conversation({ permission_level: null });
      const { setItems } = renderPopover(guidedItems(row, "sess_first", "first"));
      fireEvent.click(screen.getByRole("button", { name: "Reject with guidance" }));
      fireEvent.change(screen.getByRole("textbox", { name: "Why are you rejecting this?" }), {
        target: { value: "Wait for verification." },
      });
      fireEvent.change(screen.getByRole("textbox", { name: "What should the session do next?" }), {
        target: { value: "Report current state." },
      });
      fireEvent.click(screen.getByRole("button", { name: "Confirm rejection with guidance" }));
      expect(sessionsApi.approve).toHaveBeenCalledTimes(1);

      const blinded = collectInboxItems([
        {
          row,
          pendingElicitations: [
            {
              elicitation_id: "eli_guided",
              params: {
                message: "Run the deployment check?",
                mode: "form",
                requested_schema: {},
                async_kind: "approval",
                target_session_id: "sess_first",
                decline_guidance_v1: true,
                decline_guidance_structured: true,
                decline_guidance_fingerprint: "first",
                reviewer_reason: "Secret reviewer text",
                ...blindPatch,
                ...(offered
                  ? {
                      triage: {
                        offer_id: "off_blind",
                        root_session_id: "parent",
                        mode: "answer",
                        state: "offered",
                        note: "Secret parent note",
                        recommend: "approve",
                      },
                    }
                  : {}),
              },
            },
          ],
        },
      ]);
      setItems(blinded);
      expect(screen.getByTestId("approval-card-blind-banner")).toBeVisible();
      expect(screen.queryByRole("button", { name: "Reject with guidance" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Confirm rejection with guidance" })).toBeNull();
      expect(screen.queryByText("Secret reviewer text")).toBeNull();
      expect(screen.queryByText("Secret parent note")).toBeNull();
      expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
      expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();

      await act(async () => {
        if (settle === "resolve") {
          resolveReq({} as ApprovalResponse);
        } else {
          rejectReq(new sessionsApi.ApiError("Service unavailable", 503, null));
        }
      });

      expect(screen.getByTestId("answered")).toBeEmptyDOMElement();
      expect(screen.queryByRole("button", { name: "Reject with guidance" })).toBeNull();
      expect(screen.queryByText("Rejection is awaiting confirmation.")).toBeNull();
      expect(screen.queryByText("Service unavailable")).toBeNull();
      expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
    },
  );

  it("answers a mirrored question in the child without opening the parent's upload controls", async () => {
    renderPopover(
      collectInboxItems([
        {
          row: conversation({ id: "parent" }),
          pendingElicitations: [
            {
              elicitation_id: "eli_question",
              params: {
                async_kind: "question",
                target_session_id: "child",
                ask_user_question: {
                  questions: [
                    {
                      question: "Which environment?",
                      options: [{ label: "Staging" }, { label: "Production" }],
                    },
                  ],
                },
              },
            },
          ],
        },
      ]),
    );
    fireEvent.click(screen.getByLabelText(/^Staging/));
    expect(screen.queryByLabelText("Choose answer files")).toBeNull();
    fireEvent.click(screen.getByTestId("ask-user-question-submit"));
    await waitFor(() =>
      expect(sessionsApi.approve).toHaveBeenCalledExactlyOnceWith("child", "eli_question", {
        action: "accept",
        content: { "Which environment?": "Staging" },
      }),
    );
  });

  it("keeps a child’s staged file when a mirror edits the answer and closes", async () => {
    const id = "eli_mirror_draft";
    const questions = [
      {
        id: "env",
        question: "Which environment?",
        multiSelect: false,
        options: [{ label: "Staging" }, { label: "Production" }],
      },
    ];
    const file = new File(["example"], "child.pdf", { type: "application/pdf" });
    await saveAskUserQuestionDraft(id, askUserQuestionSignature(questions), {
      currentIndex: 0,
      selections: { env: "Staging" },
      customSelected: { env: false },
      customInputs: { env: "" },
      attachments: { sessionId: "child", files: { env: [file] }, comments: {} },
    });
    const element = document.createElement("textarea");
    document.body.appendChild(element);
    const insert = vi.fn(() => true);
    setQuestionCardInputTarget({
      sessionId: "child",
      cardId: id,
      questionKey: "env",
      element,
      insert,
    });
    try {
      const view = renderPopover(
        collectInboxItems([
          {
            row: conversation({ id: "parent" }),
            pendingElicitations: [
              {
                elicitation_id: id,
                params: {
                  async_kind: "question",
                  target_session_id: "child",
                  ask_user_question: { questions },
                },
              },
            ],
          },
        ]),
      );
      expect(screen.queryByLabelText("Choose answer files")).toBeNull();
      fireEvent.click(screen.getByLabelText(/^Production/));
      await waitFor(() =>
        expect(readAskUserQuestionDraft(id).entry?.draft.selections.env).toBe("Production"),
      );
      view.setItems([]);
      expect(screen.queryByLabelText(/^Production/)).toBeNull();
      const saved = readAskUserQuestionDraft(id).entry?.draft.attachments;
      expect(saved?.sessionId).toBe("child");
      expect(saved?.files.env?.[0]).toBe(file);
      expect(sessionsApi.approve).not.toHaveBeenCalled();
      expect(insertIntoQuestionCard("child", "still active")).toBe("inserted");
      expect(insert).toHaveBeenCalledOnce();
    } finally {
      clearQuestionCardInputTarget("child", id);
      element.remove();
      await clearAskUserQuestionDraft(id);
    }
  });

  it("shows the session's own card for each waiting prompt, in order", () => {
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"], ["eli_2", "Then prod?"]));

    const popover = screen.getByTestId("space-pending-input-popover");
    expect(popover).toHaveAttribute("aria-label", "Answer Deploy check");
    const text = popover.textContent ?? "";
    expect(text.indexOf("Deploy to staging?")).toBeGreaterThanOrEqual(0);
    expect(text.indexOf("Then prod?")).toBeGreaterThan(text.indexOf("Deploy to staging?"));
  });

  it("takes no answer from a press right after it opens, then answers through the Inbox's path", async () => {
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
    const approveButton = await screen.findByRole("button", { name: /^(Accept|Approve|Allow)/ });

    // The space placed it: a follow-up press the viewer meant for the space answers nothing.
    press(approveButton);
    expect(sessionsApi.approve).not.toHaveBeenCalled();

    await waitUntilArmed();
    press(approveButton);

    await waitFor(() =>
      expect(sessionsApi.approve).toHaveBeenCalledWith(
        "sess_1",
        "eli_1",
        expect.objectContaining({ action: "accept" }),
      ),
    );
    // The local overlay holds the answer, so the sidebar, the Inbox and the space drop it now.
    await waitFor(() => expect(screen.getByTestId("answered")).toHaveTextContent("eli_1"));
  });

  it("keeps the shell's Cmd/Ctrl+Enter from answering anything while it is open", async () => {
    const submitApproval = vi.fn();
    const previous = useChatStore.getState();
    // The open chat has its own plain approval waiting.
    useChatStore.setState({
      blocks: [{ type: "elicitation", elicitationId: "e_chat", status: "pending" }],
      submitApproval,
    } as never);
    try {
      renderHook(() => useApproveHotkey(false));
      renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));

      fireEvent.keyDown(document.activeElement as Element, { key: "Enter", ctrlKey: true });
      const approveButton = await screen.findByRole("button", {
        name: /^(Accept|Approve|Allow)/,
      });
      fireEvent.keyDown(approveButton, { key: "Enter", ctrlKey: true });

      expect(submitApproval).not.toHaveBeenCalled();
      expect(sessionsApi.approve).not.toHaveBeenCalled();
    } finally {
      useChatStore.setState(previous, true);
    }
  });

  it("never arms while presses keep coming, then answers after a real pause", async () => {
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
    const approveButton = await screen.findByRole("button", { name: /^(Accept|Approve|Allow)/ });
    const pause = (ms: number) =>
      act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, ms);
        });
      });

    // Presses 200 ms apart run past the first 600 ms: each held one starts the interval over.
    press(approveButton);
    await pause(200);
    press(approveButton);
    await pause(200);
    press(approveButton);
    await pause(200);
    press(approveButton);
    await pause(200);
    press(approveButton);
    expect(sessionsApi.approve).not.toHaveBeenCalled();

    await waitUntilArmed();
    press(approveButton);
    await waitFor(() => expect(sessionsApi.approve).toHaveBeenCalledTimes(1));
  });

  it("doesn't count a press that went down before it armed and came up after", async () => {
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
    const approveButton = await screen.findByRole("button", { name: /^(Accept|Approve|Allow)/ });

    fireEvent.pointerDown(approveButton);
    await waitUntilArmed();
    fireEvent.pointerUp(approveButton);
    fireEvent.click(approveButton, { detail: 1 });

    expect(sessionsApi.approve).not.toHaveBeenCalled();
  });

  it("re-arms on any change inside it: Next turning into Submit, a late card, a resize", async () => {
    const question = (id: string) =>
      collectInboxItems([
        {
          row: conversation(),
          pendingElicitations: [
            {
              elicitation_id: id,
              params: {
                message: "Pick two",
                mode: "form",
                requested_schema: {},
                ask_user_question: {
                  questions: [
                    {
                      question: "Which framework?",
                      options: [{ label: "React" }, { label: "Vue" }],
                    },
                    {
                      question: "Which bundler?",
                      options: [{ label: "Vite" }, { label: "esbuild" }],
                    },
                  ],
                },
              },
            },
          ],
        },
      ]);
    const resized: (() => void)[] = [];
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback: () => void) {
          resized.push(callback);
        }
        observe() {}
        disconnect() {}
      },
    );
    try {
      // A late card: opened while the prompts load, armed, then the card arrives.
      const { setItems } = renderPopover([]);
      await waitUntilArmed();
      setItems(question("eli_q"));
      // The DOM change is seen as it settles.
      await waitFor(() => expect(armed()).toBe(false));
      await waitUntilArmed();

      // Pick an answer (a press once armed goes through, and its change re-arms the popover).
      press(screen.getByLabelText(/^Vue/));
      await waitFor(() => expect(screen.getByLabelText(/^Vue/)).toBeChecked());
      await waitUntilArmed();

      // Next turns into Submit in the same place: the change re-arms, so the second press
      // (inside the quiet interval) submits nothing, though Submit is enabled.
      press(screen.getByTestId("ask-user-question-next"));
      await waitFor(() => expect(screen.getByTestId("ask-user-question-submit")).toBeEnabled());
      press(screen.getByTestId("ask-user-question-submit"));
      expect(sessionsApi.approve).not.toHaveBeenCalled();

      // A resize re-arms too.
      await waitUntilArmed();
      act(() => resized.forEach((callback) => callback()));
      expect(armed()).toBe(false);
      press(screen.getByTestId("ask-user-question-submit"));
      expect(sessionsApi.approve).not.toHaveBeenCalled();

      // Down on one control and up on another counts for neither.
      await waitUntilArmed();
      fireEvent.pointerDown(screen.getByTestId("ask-user-question-submit"));
      fireEvent.pointerUp(screen.getByTestId("ask-user-question-prev"));
      fireEvent.click(screen.getByTestId("ask-user-question-submit"), { detail: 1 });
      expect(sessionsApi.approve).not.toHaveBeenCalled();

      // Only the guard held those presses: a quiet press on Submit answers.
      await waitUntilArmed();
      press(screen.getByTestId("ask-user-question-submit"));
      await waitFor(() => expect(sessionsApi.approve).toHaveBeenCalledTimes(1));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("lets a keyboard press through: focus reaches its controls only by the viewer's own action", async () => {
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
    // It takes focus itself, outside the cards: Enter there answers nothing.
    fireEvent.keyDown(document.activeElement as Element, { key: "Enter" });
    expect(sessionsApi.approve).not.toHaveBeenCalled();

    // A keyboard click on a control the viewer moved focus to (no pointer detail) counts.
    const approveButton = await screen.findByRole("button", { name: /^(Accept|Approve|Allow)/ });
    act(() => approveButton.focus());
    expect(document.activeElement).toBe(approveButton);
    fireEvent.click(approveButton, { detail: 0 });
    await waitFor(() => expect(sessionsApi.approve).toHaveBeenCalledTimes(1));
  });

  it("closes when focus goes back into the space's frame", async () => {
    const { onClose } = renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));
    const frame = document.createElement("iframe");
    document.body.append(frame);
    try {
      frame.focus();
      act(() => {
        window.dispatchEvent(new Event("blur"));
      });
      await waitFor(() => expect(onClose).toHaveBeenCalled());
    } finally {
      frame.remove();
    }
  });

  it("closes on Escape, the close button and a click outside it", () => {
    const { onClose } = renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));

    // It takes focus when it opens, so Escape reaches it from the page.
    expect(document.activeElement).toBe(screen.getByTestId("space-pending-input-popover"));
    fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    fireEvent.pointerDown(document.body);

    expect(onClose).toHaveBeenCalledTimes(3);
  });

  it("says so when the session's prompts couldn't be loaded, instead of loading forever", () => {
    renderPopover([], vi.fn(), true);

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn’t load what this session is waiting for",
    );
    expect(screen.queryByText("Loading…")).toBeNull();
  });

  it("is a sheet along the bottom on a phone", () => {
    vi.mocked(viewport.useIsMobileViewport).mockReturnValue(true);
    renderPopover(items(conversation(), ["eli_1", "Deploy to staging?"]));

    const popover = screen.getByTestId("space-pending-input-popover");
    expect(popover.className).toContain("fixed");
    expect(popover.className).toContain("bottom-0");
    expect(popover.style.left).toBe("");
  });
});
