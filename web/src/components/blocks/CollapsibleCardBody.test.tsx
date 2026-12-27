import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { copyText } from "@/lib/clipboard";
import { interfaceText } from "@/lib/interfaceText";
import { CollapsibleCardBody } from "./CollapsibleCardBody";

vi.mock("@/lib/clipboard", () => ({
  copyText: vi.fn(() => Promise.resolve()),
}));

afterEach(() => {
  cleanup();
  localStorage.removeItem("omnigent:question-card-fold");
  vi.clearAllMocks();
});

describe("CollapsibleCardBody", () => {
  it("leaves short content uncapped with no expand control", () => {
    render(
      <CollapsibleCardBody data-testid="wrapper" copyText="Short line">
        <p>Short line</p>
      </CollapsibleCardBody>,
    );

    expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "false");
    expect(screen.queryByTestId("card-body-expand")).toBeNull();
    expect(screen.queryByTestId("card-body-dialog")).toBeNull();
  });

  it("caps overflowing content via measured DOM scrollHeight, opens dialog, and uncaps cleanly after shrinking", async () => {
    const callbacks: ResizeObserverCallback[] = [];
    const originalRO = globalThis.ResizeObserver;
    const originalGetComputedStyle = globalThis.getComputedStyle;
    globalThis.ResizeObserver = class MockResizeObserver {
      constructor(cb: ResizeObserverCallback) {
        callbacks.push(cb);
      }
      observe() {}
      disconnect() {}
      unobserve() {}
    };

    try {
      const { rerender } = render(
        <CollapsibleCardBody
          data-testid="wrapper"
          copyText={"Line 1\nLine 2"}
          dialogTitle="Custom Details"
        >
          <p>Body line</p>
        </CollapsibleCardBody>,
      );

      const scroller = screen.getByTestId("card-body-scroller");
      Object.defineProperty(scroller, "clientHeight", { configurable: true, value: 120 });
      Object.defineProperty(scroller, "scrollHeight", { configurable: true, value: 420 });
      act(() => {
        for (const cb of callbacks) cb([], {} as ResizeObserver);
      });

      expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "true");
      const expand = screen.getByTestId("card-body-expand");
      expect(expand).toHaveTextContent(interfaceText("cardBodyExpand"));

      fireEvent.click(expand);
      const dialog = screen.getByTestId("card-body-dialog");
      expect(dialog).toBeVisible();
      expect(dialog).toHaveAttribute("aria-modal", "true");
      expect(dialog).toHaveAttribute("data-escape-owner", "");
      expect(screen.getByText("Custom Details")).toBeVisible();
      expect(screen.getByTestId("card-body-dialog-content")).toHaveTextContent("Body line");

      await act(async () => {
        fireEvent.click(screen.getByTestId("card-body-dialog-copy"));
      });
      expect(copyText).toHaveBeenCalledWith("Line 1\nLine 2");
      expect(screen.getByTestId("card-body-dialog-copy")).toHaveTextContent(
        interfaceText("cardBodyCopied"),
      );

      vi.mocked(copyText).mockRejectedValueOnce(new Error("denied"));
      await act(async () => {
        fireEvent.click(screen.getByTestId("card-body-dialog-copy"));
      });
      expect(screen.getByTestId("card-body-dialog-copy")).toHaveTextContent(
        interfaceText("cardBodyCopyFailed"),
      );

      fireEvent.click(screen.getByTestId("card-body-dialog-close"));
      expect(screen.queryByTestId("card-body-dialog")).toBeNull();
      await waitFor(() => expect(expand).toHaveFocus());

      fireEvent.click(expand);
      const reopened = screen.getByTestId("card-body-dialog");
      expect(reopened).toBeVisible();
      fireEvent.keyDown(reopened, { key: "Escape" });
      expect(screen.queryByTestId("card-body-dialog")).toBeNull();
      await waitFor(() => expect(expand).toHaveFocus());

      // Simulate pb-4 (16px) inflating scrollHeight just above clientHeight while applied.
      globalThis.getComputedStyle = vi.fn((el: Element) => {
        if ((el as HTMLElement).dataset.overflowPad === "true") {
          return { paddingBottom: "16px" } as CSSStyleDeclaration;
        }
        return originalGetComputedStyle(el);
      });
      const inner = scroller.firstElementChild as HTMLElement;
      Object.defineProperty(scroller, "scrollHeight", {
        configurable: true,
        get: () => (inner.dataset.overflowPad === "true" ? 132 : 116),
      });
      rerender(
        <CollapsibleCardBody data-testid="wrapper" copyText="Short" dialogTitle="Custom Details">
          <p>Short</p>
        </CollapsibleCardBody>,
      );
      act(() => {
        for (const cb of callbacks) cb([], {} as ResizeObserver);
      });
      expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "false");
      expect(screen.queryByTestId("card-body-expand")).toBeNull();
    } finally {
      globalThis.ResizeObserver = originalRO;
      globalThis.getComputedStyle = originalGetComputedStyle;
    }
  });

  it("uses text fallback thresholds for compact, default, tall, and question sizes in unmeasured DOMs", () => {
    localStorage.setItem("omnigent:question-card-fold", "true");
    const fiveLines = Array.from({ length: 5 }, (_, i) => `line-${i + 1}`).join("\n");
    const tenLines = Array.from({ length: 10 }, (_, i) => `line-${i + 1}`).join("\n");
    const elevenLines = Array.from({ length: 11 }, (_, i) => `line-${i + 1}`).join("\n");
    const eighteenLines = Array.from({ length: 18 }, (_, i) => `line-${i + 1}`).join("\n");
    const nineteenLines = Array.from({ length: 19 }, (_, i) => `line-${i + 1}`).join("\n");

    const { rerender } = render(
      <CollapsibleCardBody data-testid="wrapper" copyText={fiveLines} size="default">
        <pre>{fiveLines}</pre>
      </CollapsibleCardBody>,
    );
    expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "false");
    expect(screen.getByTestId("card-body-scroller")).toHaveClass("max-h-[7.5rem]");

    rerender(
      <CollapsibleCardBody data-testid="wrapper" copyText={fiveLines} size="compact">
        <pre>{fiveLines}</pre>
      </CollapsibleCardBody>,
    );
    expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "true");
    expect(screen.getByTestId("card-body-scroller")).toHaveClass("max-h-[3.5rem]");

    rerender(
      <CollapsibleCardBody data-testid="wrapper" copyText={tenLines} size="tall">
        <pre>{tenLines}</pre>
      </CollapsibleCardBody>,
    );
    expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "false");
    expect(screen.getByTestId("card-body-scroller")).toHaveClass("max-h-[10lh]");

    rerender(
      <CollapsibleCardBody data-testid="wrapper" copyText={elevenLines} size="tall">
        <pre>{elevenLines}</pre>
      </CollapsibleCardBody>,
    );
    expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "true");
    expect(screen.getByTestId("card-body-scroller")).toHaveClass("max-h-[10lh]");

    rerender(
      <CollapsibleCardBody data-testid="wrapper" copyText={eighteenLines} size="question">
        <pre>{eighteenLines}</pre>
      </CollapsibleCardBody>,
    );
    expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "false");
    expect(screen.getByTestId("card-body-scroller")).toHaveClass("max-h-[18lh]");
    expect(screen.queryByTestId("card-body-expand")).toBeNull();

    rerender(
      <CollapsibleCardBody data-testid="wrapper" copyText={nineteenLines} size="question">
        <pre>{nineteenLines}</pre>
      </CollapsibleCardBody>,
    );
    expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "true");
    expect(screen.getByTestId("card-body-scroller")).toHaveClass("max-h-[18lh]");
    expect(screen.getByTestId("card-body-expand")).toBeVisible();
  });

  it("keeps 16-line question headers uncapped at 18lh geometry while capping 26 lines and keeping tall capped at 10lh", () => {
    localStorage.setItem("omnigent:question-card-fold", "true");
    const callbacks = new Set<ResizeObserverCallback>();
    const originalRO = globalThis.ResizeObserver;
    globalThis.ResizeObserver = class MockResizeObserver {
      private cb: ResizeObserverCallback;
      constructor(cb: ResizeObserverCallback) {
        this.cb = cb;
        callbacks.add(cb);
      }
      observe() {}
      disconnect() {
        callbacks.delete(this.cb);
      }
      unobserve() {}
    };

    try {
      const sixteenLines = Array.from({ length: 16 }, (_, i) => `q-${i + 1}`).join("\n");
      const twentySixLines = Array.from({ length: 26 }, (_, i) => `q-${i + 1}`).join("\n");
      const { rerender } = render(
        <CollapsibleCardBody
          data-testid="wrapper"
          copyText={sixteenLines}
          size="question"
          dialogTitle="Question context"
        >
          <pre>{sixteenLines}</pre>
        </CollapsibleCardBody>,
      );

      const scroller = screen.getByTestId("card-body-scroller");
      Object.defineProperty(scroller, "clientHeight", { configurable: true, value: 403 });
      Object.defineProperty(scroller, "scrollHeight", { configurable: true, value: 358 });
      act(() => {
        for (const cb of callbacks) cb([], {} as ResizeObserver);
      });
      expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "false");
      expect(scroller).toHaveClass("max-h-[18lh]");
      expect(screen.queryByTestId("card-body-expand")).toBeNull();

      rerender(
        <CollapsibleCardBody
          data-testid="wrapper"
          copyText={twentySixLines}
          size="question"
          dialogTitle="Question context"
        >
          <pre>{twentySixLines}</pre>
        </CollapsibleCardBody>,
      );
      Object.defineProperty(scroller, "clientHeight", { configurable: true, value: 403 });
      Object.defineProperty(scroller, "scrollHeight", { configurable: true, value: 582 });
      act(() => {
        for (const cb of callbacks) cb([], {} as ResizeObserver);
      });
      expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "true");
      fireEvent.click(screen.getByTestId("card-body-expand"));
      expect(screen.getByTestId("card-body-dialog")).toBeVisible();
      expect(screen.getByText("Question context")).toBeVisible();
      fireEvent.click(screen.getByTestId("card-body-dialog-close"));

      rerender(
        <CollapsibleCardBody
          data-testid="wrapper"
          copyText={sixteenLines}
          size="tall"
          dialogTitle="Approval request"
        >
          <pre>{sixteenLines}</pre>
        </CollapsibleCardBody>,
      );
      Object.defineProperty(scroller, "clientHeight", { configurable: true, value: 224 });
      Object.defineProperty(scroller, "scrollHeight", { configurable: true, value: 358 });
      act(() => {
        for (const cb of callbacks) cb([], {} as ResizeObserver);
      });
      expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "true");
      expect(scroller).toHaveClass("max-h-[10lh]");
      expect(screen.getByTestId("card-body-expand")).toBeVisible();
    } finally {
      globalThis.ResizeObserver = originalRO;
    }
  });

  it("restores focus to the view trigger when closing an unfolded long question body", async () => {
    const longQuestion = Array.from({ length: 24 }, (_, i) => `question-line-${i + 1}`).join("\n");
    render(
      <CollapsibleCardBody
        data-testid="wrapper"
        copyText={longQuestion}
        size="question"
        dialogTitle="Question details"
      >
        <pre>{longQuestion}</pre>
      </CollapsibleCardBody>,
    );
    expect(screen.getByTestId("wrapper")).toHaveAttribute("data-card-body-capped", "false");
    const trigger = screen.getByTestId("card-body-expand");
    expect(trigger).toHaveTextContent(interfaceText("cardBodyView"));

    fireEvent.click(trigger);
    expect(screen.getByTestId("card-body-dialog")).toBeVisible();
    fireEvent.click(screen.getByTestId("card-body-dialog-close"));
    expect(screen.queryByTestId("card-body-dialog")).toBeNull();
    await waitFor(() => expect(trigger).toHaveFocus());

    fireEvent.click(trigger);
    const reopened = screen.getByTestId("card-body-dialog");
    expect(reopened).toBeVisible();
    fireEvent.keyDown(reopened, { key: "Escape" });
    expect(screen.queryByTestId("card-body-dialog")).toBeNull();
    await waitFor(() => expect(trigger).toHaveFocus());
  });
});
