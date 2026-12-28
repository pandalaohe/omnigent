import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ARCHIVE_TRANSCRIPT_ENTRY } from "@/pages/settings/search/catalog/archived";
import { auditSettingsDom } from "@/test/settingsDomAudit";
import { AnsweredQuestionCard } from "./AnsweredQuestionCard";
import { ApprovalCard } from "./ApprovalCard";

afterEach(cleanup);

const repeated = [
  {
    question: "Same?",
    header: "Platforms",
    options: [{ label: "Phone" }, { label: "Desktop" }],
    multiSelect: true,
  },
  { question: "Same?", header: "Timing", options: [{ label: "Later" }], multiSelect: false },
];

const asyncCard = {
  inChat: true,
  elicitationId: "elicit_abcdef",
  message: "Choose",
  phase: "async_question",
  policyName: "claude_async_question",
  asyncKind: "question",
  contentPreview: "",
  requestedSchema: {},
} as const;

it("blocks duplicate prompt keys in chat and only sends a decline on cancel", () => {
  const onSubmit = vi.fn();
  render(
    <ApprovalCard
      {...asyncCard}
      askUserQuestion={{ questions: repeated }}
      status="pending"
      response={null}
      onSubmit={onSubmit}
    />,
  );
  expect(screen.getByText("This question card has duplicate answer IDs.")).toBeVisible();
  expect(screen.queryByTestId("ask-user-question-submit")).toBeNull();
  expect(screen.queryByRole("radio")).toBeNull();
  expect(screen.queryByRole("checkbox")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(onSubmit.mock.calls).toEqual([[asyncCard.elicitationId, "decline"]]);
});

it.each(["Timing", undefined])("does not guess a repeated prompt answer for id %s", (id) => {
  const questions = [
    { ...repeated[0]!, id: "Platforms" },
    { ...repeated[1]!, id },
  ];
  render(
    <AnsweredQuestionCard
      payload={{ questions }}
      answers={{ Platforms: ["Phone", "Desktop"], "Same?": "stale answer" }}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: /Same/ }));
  expect(screen.getByText("Phone; Desktop")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Next question" }));
  expect(screen.queryByText("stale answer")).toBeNull();
  expect(screen.getByText("Answer details unavailable")).toBeVisible();
});

it("keeps ordered receipt answers, headers and options together across reopen and remount", () => {
  const onSubmit = vi.fn();
  const card = (
    <ApprovalCard
      {...asyncCard}
      askUserQuestion={{ questions: repeated }}
      status="responded"
      response={{
        action: "accept",
        content: { 0: "Phone; Desktop", 1: "Tomorrow" },
        _meta: { detachedReceiptId: asyncCard.elicitationId },
      }}
      onSubmit={onSubmit}
    />
  );
  for (const key of ["initial", "reload"]) {
    const view = render(card);
    const toggle = screen.getByRole("button", { name: /Same/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(screen.getByText("Platforms")).toBeVisible();
    expect(screen.getByText("Phone")).toBeVisible();
    expect(screen.getByText("Phone; Desktop")).toBeVisible();
    expect(screen.queryByText("Later")).toBeNull();
    expect(screen.queryByText("Tomorrow")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Next question" }));
    fireEvent.click(toggle);
    fireEvent.click(toggle);
    expect(screen.getByText("Timing")).toBeVisible();
    expect(screen.getByText("Later")).toBeVisible();
    expect(screen.getByText("Tomorrow")).toBeVisible();
    expect(screen.queryByText("Phone")).toBeNull();
    expect(screen.queryByText("Phone; Desktop")).toBeNull();
    expect(onSubmit, key).not.toHaveBeenCalled();
    view.unmount();
  }
});

it("owns archive answer actions and preserves focus while paging", () => {
  const entry = ARCHIVE_TRANSCRIPT_ENTRY;
  const question = { question: "First?", options: [], multiSelect: false };
  const { container } = render(
    <div data-settings-item={entry.id}>
      <div data-settings-region="archive-transcript:transcript">
        <AnsweredQuestionCard
          payload={{ questions: [question, { ...question, question: "Second?" }] }}
          answers={{ "First?": "One", "Second?": "Two" }}
        />
      </div>
    </div>,
  );
  const audit = () =>
    auditSettingsDom({ roots: [container], entries: new Map([[entry.id, entry]]) });
  const toggle = screen.getByRole("button", { name: /Answered.*First/ });
  fireEvent.click(toggle);
  const next = screen.getByRole("button", { name: "Next question" });
  next.focus();
  fireEvent.click(next);
  expect(next).toHaveFocus();
  expect(screen.getByText("Two")).toBeVisible();
  expect(audit()).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Previous question" }));
  expect(screen.getByText("One")).toBeVisible();
  fireEvent.click(toggle);
  expect(screen.queryByText("One")).toBeNull();
  expect(audit()).toEqual([]);
});

it("looks up repeated prompts by ID and never discloses a secret answer", () => {
  const question = { question: "Which one?", options: [{ label: "Default" }], multiSelect: false };
  render(
    <AnsweredQuestionCard
      payload={{
        questions: [
          { ...question, id: "first" },
          { ...question, id: "second" },
          { ...question, id: "private", isSecret: true },
        ],
      }}
      answers={{ first: "One", second: "Two", private: "sensitive example" }}
    />,
  );
  const toggle = screen.getByRole("button", { name: /Answered.*Which one/ });
  expect(screen.queryByText("One")).toBeNull();
  fireEvent.click(toggle);
  expect(screen.getByText("One")).toBeVisible();
  expect(screen.queryByText("Two")).toBeNull();
  fireEvent.keyDown(toggle, { key: "ArrowRight", code: "ArrowRight" });
  expect(screen.getByText("Two")).toBeVisible();
  expect(screen.queryByText("One")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Next question" }));
  expect(screen.getByText("[redacted]")).toBeVisible();
  expect(screen.queryByText("sensitive example")).toBeNull();
});

it("shows an unavailable answer instead of treating the first choice as submitted", () => {
  render(
    <AnsweredQuestionCard
      payload={{
        questions: [{ question: "Ship?", options: [{ label: "Yes" }], multiSelect: false }],
      }}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: /Ship/ }));
  expect(screen.getByText("Answer details unavailable")).toBeVisible();
  expect(screen.getAllByText("Yes")).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "Next question" })).toBeNull();
});

it("does not attribute a shared live answer to either question", () => {
  const question = { question: "Same?", options: [], multiSelect: false };
  render(
    <AnsweredQuestionCard
      payload={{ questions: [question, question] }}
      answers={{ "Same?": "Two" }}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: /Same/ }));
  expect(screen.getByText("Answer details unavailable")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Next question" }));
  expect(screen.getByText("2 / 2")).toBeVisible();
  expect(screen.getByText("Answer details unavailable")).toBeVisible();
  expect(screen.queryByText("Two")).toBeNull();
});

it("shows a reloaded Codex answer stored under its unique prompt", () => {
  render(
    <AnsweredQuestionCard
      payload={{
        questions: [
          { question: "Which one?", id: "call_async:0", options: [], multiSelect: false },
        ],
      }}
      answers={{ "Which one?": "One" }}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: /Which one/ }));
  expect(screen.getByText("One")).toBeVisible();
});
