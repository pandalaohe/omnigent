import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { copyText } from "@/lib/clipboard";
import { interfaceText } from "@/lib/interfaceText";
import { CollapsibleCardBody } from "./CollapsibleCardBody";

vi.mock("@/lib/clipboard", () => ({
  copyText: vi.fn(() => Promise.resolve()),
}));

afterEach(() => {
  cleanup();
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

      fireEvent.click(expand);
      const reopened = screen.getByTestId("card-body-dialog");
      expect(reopened).toBeVisible();
      fireEvent.keyDown(reopened, { key: "Escape" });
      expect(screen.queryByTestId("card-body-dialog")).toBeNull();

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

  it("uses text fallback thresholds for compact, default, and tall sizes in unmeasured DOMs", () => {
    const fiveLines = Array.from({ length: 5 }, (_, i) => `line-${i + 1}`).join("\n");
    const tenLines = Array.from({ length: 10 }, (_, i) => `line-${i + 1}`).join("\n");
    const elevenLines = Array.from({ length: 11 }, (_, i) => `line-${i + 1}`).join("\n");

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
  });
});
