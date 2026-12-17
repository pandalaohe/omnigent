import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { OverflowTooltip } from "./overflow-tooltip";

afterEach(cleanup);

function clip(element: HTMLElement, scrollWidth: number, clientWidth: number) {
  Object.defineProperty(element, "scrollWidth", { configurable: true, value: scrollWidth });
  Object.defineProperty(element, "clientWidth", { configurable: true, value: clientWidth });
}

it("shows the full text on focus only while the field clips it", async () => {
  const value = "cxrouter/an-uncommonly-long-model-name";
  render(
    <OverflowTooltip text={value}>
      <input aria-label="Model" readOnly value={value} />
    </OverflowTooltip>,
  );
  const field = screen.getByLabelText("Model");
  fireEvent.focus(field);
  expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  fireEvent.blur(field);
  clip(field, 240, 120);
  fireEvent.focus(field);
  expect(await screen.findByRole("tooltip")).toHaveTextContent(value);
});

it("checks text clipped inside a wrapper", async () => {
  render(
    <OverflowTooltip text={"Agent A\nagent-a · cxrouter/gpt-x"}>
      <button type="button">
        <span data-testid="title">Agent A</span>
      </button>
    </OverflowTooltip>,
  );
  clip(screen.getByTestId("title"), 300, 80);
  fireEvent.focus(screen.getByRole("button"));
  expect(await screen.findByRole("tooltip")).toHaveTextContent("agent-a · cxrouter/gpt-x");
});

it("reveals clipped text on touch tap and closes on outside tap or Escape", async () => {
  const value = "cxrouter/an-uncommonly-long-model-name";
  render(
    <div>
      <OverflowTooltip text={value}>
        <input aria-label="Model" readOnly value={value} />
      </OverflowTooltip>
      <button type="button">Outside</button>
    </div>,
  );
  const field = screen.getByLabelText("Model");
  clip(field, 240, 120);
  fireEvent.pointerDown(field, { pointerType: "touch" });
  expect(await screen.findByRole("tooltip")).toHaveTextContent(value);
  fireEvent.pointerDown(screen.getByRole("button", { name: "Outside" }), {
    pointerType: "touch",
  });
  expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();

  fireEvent.pointerDown(field, { pointerType: "touch" });
  expect(await screen.findByRole("tooltip")).toHaveTextContent(value);
  fireEvent.keyDown(document, { key: "Escape" });
  expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
});

it("stays closed when suppressed even while clipped and focused or tapped", () => {
  const value = "cxrouter/an-uncommonly-long-model-name";
  render(
    <OverflowTooltip text={value} suppressed>
      <input aria-label="Model" readOnly value={value} />
    </OverflowTooltip>,
  );
  const field = screen.getByLabelText("Model");
  clip(field, 240, 120);
  fireEvent.focus(field);
  expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  fireEvent.pointerDown(field, { pointerType: "touch" });
  expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
});
