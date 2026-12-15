import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { SessionTasksView } from "./useSessionTasks";
import type * as IdentityModule from "@/lib/identity";
import { useTaskFrames } from "./useTaskFrames";
import { useTaskWaits, receiptId } from "./useTaskWaits";
import { sessionTaskList } from "@/lib/sessionJournal";
import { indexWaits, retainWaitFacts } from "@/lib/taskWaitFacts";
import { conversationRegistry } from "@/store/conversationRegistry";
import { journalEntry, journalPlan } from "@/test/journalFixtures";

const user = vi.hoisted(() => ({ id: "reader" }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => user.id,
}));

const session = "plan-session";
const storage = 'task-waits:["reader","plan-session"]';
function view(handled = false, loading = false): SessionTasksView {
  const entries = [
    journalPlan(0, ["draft"], ["check"]),
    journalEntry(1, {
      kind: "status",
      step: "draft",
      content: {
        status: "needs_input",
        user_action: "manual_receipt",
        message_id: "draft-message",
      },
    }),
    journalEntry(2, {
      kind: "status",
      step: "check",
      content: { status: "needs_input", user_action: "reply_only", text: "Reply here" },
    }),
  ];
  if (handled)
    entries.push(journalEntry(3, { kind: "status", step: "draft", content: { status: "done" } }));
  return {
    ...sessionTaskList(entries, [], false),
    journal: {
      entries,
      isLoading: loading,
      error: null,
      hasOlder: false,
      loadingOlder: false,
      loadOlder: vi.fn(),
      retry: vi.fn(),
    },
    loading,
    sessionWorking: false,
    journalSupported: true,
    paused: null,
  };
}

afterEach(() => {
  document.body.replaceChildren();
  conversationRegistry.clear();
  localStorage.removeItem(storage);
  user.id = "reader";
});

it("restores only this viewer's anchors, keeps unloaded waits and removes exactly the settled one", async () => {
  conversationRegistry.acquire(session).setState({ loadingConversation: false });
  localStorage.setItem(
    storage,
    JSON.stringify({ e1: { anchor: "draft-message" }, e2: { anchor: "journal-e2" } }),
  );
  const root = document.createElement("section");
  document.body.appendChild(root);
  root.innerHTML =
    '<div data-message-id="response"><div data-message-id="first">Before</div><div data-message-id="draft-message">Draft</div></div>';
  const { rerender, result } = renderHook(({ tasks }) => useTaskFrames(session, tasks, root), {
    initialProps: { tasks: view(true, true) },
  });
  expect(localStorage.getItem(storage)).toContain("draft-message");
  rerender({ tasks: view() });
  const first = root.querySelector('[data-message-id="draft-message"]')!;
  expect(root.firstElementChild).not.toHaveAttribute("data-task-wait");
  expect(first.previousElementSibling).not.toHaveAttribute("data-task-wait");
  expect(first).toHaveAttribute("data-task-wait");
  result.current("draft-message", first);
  expect(document.activeElement).toBe(first);
  const second = document.createElement("div");
  second.dataset.messageId = "journal-e2";
  root.append(second);
  await waitFor(() => expect(second).toHaveAttribute("data-task-wait"));
  user.id = "other";
  rerender({ tasks: view() });
  expect(root.querySelectorAll("[data-task-wait]")).toHaveLength(0);
  user.id = "reader";
  rerender({ tasks: view(true) });
  expect(first).not.toHaveAttribute("data-task-wait");
  expect(second).toHaveAttribute("data-task-wait");
  expect(localStorage.getItem(storage)).not.toContain("draft-message");
});

it("reuses receipt facts through a burst of assistant text deltas", () => {
  const entry = conversationRegistry.acquire("stream");
  const before = entry.getState().blocks;
  const facts = indexWaits(before);
  const next = [...before];
  retainWaitFacts(before, next);
  expect(indexWaits(next)).toBe(facts);
});

it("joins a persisted accepted workflow answer by both identities after reload", () => {
  const entry = conversationRegistry.acquire("reopened");
  const tasks = view();
  const wait = tasks.progress[0]!.status!;
  wait.content = { status: "needs_input", text: "Which preview?" };
  const answer = {
    elicitation_id: "q1",
    journal_entry_id: wait.id,
    action: "accept",
    answers: [{ question: "Which preview?", answer: "Morning" }],
  };
  entry.setState({
    loadingConversation: false,
    blocks: [
      {
        type: "user_message",
        ctx: {
          itemId: "receipt",
          agent: null,
          depth: 0,
          turn: 1,
          timestamp: 0,
          responseId: "reply",
        },
        content: [
          { type: "input_text", text: "[System: Question answered]\n" + JSON.stringify(answer) },
        ],
      },
    ],
  });
  const { result } = renderHook(() => useTaskWaits("reopened", tasks));
  // Pasting the exact visible receipt is not confirmation.
  expect(result.current.waits.get("draft")).toBeUndefined();
  act(() =>
    entry.setState((state) => ({
      blocks: state.blocks.map((block) => ({
        ...block,
        workflowReceipt: { entryId: wait.id, elicitationId: "q1" },
      })),
    })),
  );
  expect(result.current.waits.get("draft")?.receipt).toBe("accepted");
  localStorage.removeItem('task-waits:["reader","reopened"]');
});

it("prefers confirmed delivery over a locally failed request", async () => {
  const entry = conversationRegistry.acquire("lost");
  entry.setState({ loadingConversation: false });
  const { result } = renderHook(() => useTaskWaits("lost", view(), async () => false));
  await act(async () => {
    await result.current.waits.get("draft")!.report!();
  });
  expect(result.current.waits.get("draft")?.receipt).toBe("failed");
  act(() =>
    entry.setState({
      blocks: [
        {
          type: "user_message",
          ctx: {
            webStableId: receiptId("lost", "e1"),
            itemId: "mirror",
            agent: null,
            depth: 0,
            turn: 1,
            timestamp: 0,
            responseId: "reply",
          },
          content: [],
        },
      ],
    }),
  );
  expect(result.current.waits.get("draft")?.receipt).toBe("accepted");
  localStorage.removeItem('task-waits:["reader","lost"]');
});

it("recovers an accepted receipt from native replay before the transcript arrives", () => {
  const entry = conversationRegistry.acquire("native");
  const stableId = receiptId("native", "e1");
  entry.setState({
    loadingConversation: false,
    pendingUserMessages: [{ tempId: "pending", stableId, content: [], replayed: true }],
  });
  const { result } = renderHook(() => useTaskWaits("native", view(), vi.fn()));
  expect(result.current.waits.get("draft")?.receipt).toBe("accepted");
  act(() => entry.setState({ pendingUserMessages: [] }));
  expect(result.current.waits.get("draft")?.report).toBeUndefined();
  expect(result.current.waits.get("check")?.receipt).toBeUndefined();
  localStorage.removeItem('task-waits:["reader","native"]');
});
