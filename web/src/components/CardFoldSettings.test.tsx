import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { CARD_FOLD_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsRevealPart } from "@/pages/settings/search/settingsControl";
import { revealSettingsRow } from "@/pages/settings/search/settingsReveal";
import { CardFoldSettings } from "./CardFoldSettings";
import { CollapsibleCardBody } from "./blocks/CollapsibleCardBody";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

function renderCards() {
  const text = "Detail\n".repeat(30);
  render(
    <>
      <CardFoldSettings />
      <CollapsibleCardBody data-testid="question" size="question" copyText={text}>
        <pre>{text}</pre>
      </CollapsibleCardBody>
      <CollapsibleCardBody data-testid="approval" size="tall" copyText={text}>
        <pre>{text}</pre>
      </CollapsibleCardBody>
    </>,
  );
}

it("applies independent limits live, hides unused inputs and restores saved lines after remount", () => {
  renderCards();
  const question = screen.getByTestId("question");
  const approval = screen.getByTestId("approval");
  expect(question).toHaveAttribute("data-card-body-capped", "false");
  expect(approval).toHaveAttribute("data-card-body-capped", "true");
  expect(screen.queryByRole("spinbutton", { name: "Question lines to show" })).toBeNull();
  const approvalLines = screen.getByRole("spinbutton", { name: "Approval lines to show" });
  expect(approvalLines).toHaveAttribute("data-settings-control", "question-cards:approvalLines");
  expect(approvalLines).toHaveValue(10);
  fireEvent.change(approvalLines, { target: { value: "6" } });
  expect(within(approval).getByTestId("card-body-scroller").style.maxHeight).toBe("6lh");
  fireEvent.click(screen.getByRole("switch", { name: "Fold long approval requests" }));
  expect(approvalLines).not.toBeInTheDocument();
  expect(approval).toHaveAttribute("data-card-body-capped", "false");
  expect(within(approval).getByRole("button", { name: "View full text" })).toBeVisible();
  fireEvent.click(screen.getByRole("switch", { name: "Fold long questions and context" }));
  const questionLines = screen.getByRole("spinbutton", { name: "Question lines to show" });
  expect(questionLines).toHaveAttribute("data-settings-control", "question-cards:questionLines");
  expect(questionLines).toHaveValue(18);
  expect(question).toHaveAttribute("data-card-body-capped", "true");
  fireEvent.change(questionLines, { target: { value: "40" } });
  expect(question).toHaveAttribute("data-card-body-capped", "false");
  expect(within(question).queryByRole("button")).toBeNull();
  for (const invalid of ["", "0", "-1", "1.5", "101"]) {
    fireEvent.change(questionLines, { target: { value: invalid } });
    fireEvent.blur(questionLines);
    expect(questionLines).toHaveValue(40);
  }
  cleanup();
  renderCards();
  expect(screen.getByRole("spinbutton", { name: "Question lines to show" })).toHaveValue(40);
  expect(screen.queryByRole("spinbutton", { name: "Approval lines to show" })).toBeNull();
  fireEvent.click(screen.getByRole("switch", { name: "Fold long approval requests" }));
  expect(screen.getByRole("spinbutton", { name: "Approval lines to show" })).toHaveValue(6);
});

it("reveals each hidden line limit through its own switch without enabling it", () => {
  localStorage.setItem("omnigent:approval-card-fold", "false");
  const { container } = render(<CardFoldSettings />);
  container.dataset.settingsItem = CARD_FOLD_ENTRY.id;
  for (const kind of ["question", "approval"] as const) {
    const controller = new AbortController();
    revealSettingsRow({
      row: container,
      entry: CARD_FOLD_ENTRY,
      target: { id: CARD_FOLD_ENTRY.id, part: settingsRevealPart(CARD_FOLD_ENTRY, `${kind}Lines`) },
      location: {},
      signal: controller.signal,
    });
    controller.abort();
    const toggle = screen.getByRole("switch", { name: CARD_FOLD_ENTRY.parts[kind] });
    expect(toggle).toHaveFocus();
    expect(toggle).not.toBeChecked();
  }
});

it("ignores malformed stored limits and toggles", () => {
  localStorage.setItem("omnigent:question-card-fold", "yes");
  localStorage.setItem("omnigent:approval-card-lines", "3.5");
  localStorage.setItem("omnigent:question-card-lines", "101");
  renderCards();
  expect(screen.getByRole("spinbutton")).toHaveValue(10);
  fireEvent.click(screen.getByRole("switch", { name: "Fold long questions and context" }));
  expect(screen.getByRole("spinbutton", { name: "Question lines to show" })).toHaveValue(18);
});
