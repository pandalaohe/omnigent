import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  resetWidthStoreForTesting,
  useResizableInlinePanel,
} from "@/hooks/useResizableInlinePanel";
import {
  readPanelKindWidth,
  readPanelKindWidths,
  readPanelSharePreference,
  readPanelSizePreference,
  writePanelKindWidth,
  writePanelSharePreference,
  writePanelSizePreference,
} from "@/lib/panelSizePreferences";
import { ChatReserveWidthSetting, RememberedPanelWidthsSetting } from "./ChatReserveWidthSetting";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe("Workspace layout width settings", () => {
  it("saves chat minimum (480–1600), rejects out-of-range drafts, and resets to 875", () => {
    render(<ChatReserveWidthSetting />);
    const input = screen.getByRole("spinbutton", { name: "Chat minimum width" });
    expect(input).toHaveValue(875);
    fireEvent.change(input, { target: { value: "1400" } });
    expect(readPanelSizePreference("inlinePanelChatReserveWidthPx")).toBe(1400);
    fireEvent.change(input, { target: { value: "1800" } });
    fireEvent.blur(input);
    expect(input).toHaveValue(1400);
    expect(readPanelSizePreference("inlinePanelChatReserveWidthPx")).toBe(1400);
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(input).toHaveValue(875);
    expect(readPanelSizePreference("inlinePanelChatReserveWidthPx")).toBeNull();
  });

  it("lists remembered kind widths in a popover and resets only inline panel widths", () => {
    writePanelKindWidth("subagents", 700);
    writePanelKindWidth("files", 800);
    writePanelSizePreference("inlinePanelWidthPx", 520);
    writePanelSizePreference("sidebarWidthPx", 300);
    writePanelSharePreference("filesTreeShare", 0.3);

    render(<RememberedPanelWidthsSetting />);
    const trigger = screen.getByTestId("remembered-panel-widths-trigger");
    expect(trigger).toHaveTextContent("2 kinds");

    fireEvent.click(trigger);
    expect(screen.getByText("Agents")).toBeInTheDocument();
    expect(screen.getByRole("spinbutton", { name: "Agents width in pixels" })).toHaveValue(700);
    expect(screen.getByText("Files")).toBeInTheDocument();
    expect(screen.getByRole("spinbutton", { name: "Files width in pixels" })).toHaveValue(800);

    fireEvent.click(screen.getByTestId("reset-remembered-panel-widths"));
    expect(readPanelKindWidths()).toEqual({});
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBeNull();
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(300);
    expect(readPanelSharePreference("filesTreeShare")).toBe(0.3);
    expect(trigger).toHaveTextContent("0 kinds");
  });

  it("can reset a saved wide drag even with no remembered narrow widths", () => {
    writePanelSizePreference("widePanelDragWidthPx", 730);
    render(<RememberedPanelWidthsSetting />);
    fireEvent.click(screen.getByTestId("remembered-panel-widths-trigger"));
    expect(screen.getByText("Wide panel drag")).toBeInTheDocument();
    expect(screen.getByRole("spinbutton", { name: "Wide panel drag width in pixels" })).toHaveValue(
      730,
    );
    fireEvent.click(screen.getByTestId("reset-remembered-panel-widths"));
    expect(readPanelSizePreference("widePanelDragWidthPx")).toBeNull();
  });

  it("commits edited kind and wide drag widths on Enter or blur", () => {
    writePanelKindWidth("subagents", 700);
    writePanelKindWidth("files", 800);
    writePanelSizePreference("widePanelDragWidthPx", 730);

    render(<RememberedPanelWidthsSetting />);
    fireEvent.click(screen.getByTestId("remembered-panel-widths-trigger"));

    const agentsInput = screen.getByRole("spinbutton", { name: "Agents width in pixels" });
    fireEvent.change(agentsInput, { target: { value: "620" } });
    fireEvent.keyDown(agentsInput, { key: "Enter" });
    expect(readPanelKindWidth("subagents")).toBe(620);
    expect(agentsInput).toHaveValue(620);
    expect(readPanelKindWidth("files")).toBe(800);

    const filesInput = screen.getByRole("spinbutton", { name: "Files width in pixels" });
    fireEvent.change(filesInput, { target: { value: "910" } });
    fireEvent.blur(filesInput);
    expect(readPanelKindWidth("files")).toBe(910);
    expect(filesInput).toHaveValue(910);

    const wideInput = screen.getByRole("spinbutton", {
      name: "Wide panel drag width in pixels",
    });
    fireEvent.change(wideInput, { target: { value: "950" } });
    fireEvent.keyDown(wideInput, { key: "Enter" });
    expect(readPanelSizePreference("widePanelDragWidthPx")).toBe(950);
    expect(wideInput).toHaveValue(950);
  });

  it("clears a single row without removing other saved widths", () => {
    writePanelKindWidth("subagents", 700);
    writePanelKindWidth("files", 800);
    writePanelSizePreference("widePanelDragWidthPx", 730);

    render(<RememberedPanelWidthsSetting />);
    const trigger = screen.getByTestId("remembered-panel-widths-trigger");
    fireEvent.click(trigger);

    fireEvent.click(screen.getByRole("button", { name: "Clear Agents width" }));
    expect(readPanelKindWidth("subagents")).toBeNull();
    expect(readPanelKindWidth("files")).toBe(800);
    expect(readPanelSizePreference("widePanelDragWidthPx")).toBe(730);
    expect(screen.queryByText("Agents")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Clear Wide panel drag width" }));
    expect(readPanelSizePreference("widePanelDragWidthPx")).toBeNull();
    expect(readPanelKindWidth("files")).toBe(800);
    expect(trigger).toHaveTextContent("1 kind");

    fireEvent.click(screen.getByRole("button", { name: "Clear Files width" }));
    expect(readPanelKindWidth("files")).toBeNull();
    expect(trigger).toHaveTextContent("0 kinds");
    expect(screen.getByText("No per-kind widths saved yet.")).toBeInTheDocument();
    expect(screen.getByTestId("reset-remembered-panel-widths")).toBeDisabled();
  });

  it("refuses out-of-range or invalid drafts with a visible reason without storing them", () => {
    writePanelKindWidth("subagents", 700);
    render(<RememberedPanelWidthsSetting />);
    fireEvent.click(screen.getByTestId("remembered-panel-widths-trigger"));

    const agentsInput = screen.getByRole("spinbutton", { name: "Agents width in pixels" });

    fireEvent.change(agentsInput, { target: { value: "100" } });
    fireEvent.keyDown(agentsInput, { key: "Enter" });
    expect(readPanelKindWidth("subagents")).toBe(700);
    expect(agentsInput).toHaveValue(700);
    expect(screen.getByRole("alert")).toHaveTextContent(/240/);

    fireEvent.change(agentsInput, { target: { value: "5000" } });
    fireEvent.blur(agentsInput);
    expect(readPanelKindWidth("subagents")).toBe(700);
    expect(agentsInput).toHaveValue(700);
    expect(screen.getByRole("alert")).toHaveTextContent(/2400/);

    fireEvent.change(agentsInput, { target: { value: "650.5" } });
    fireEvent.blur(agentsInput);
    expect(readPanelKindWidth("subagents")).toBe(700);
    expect(agentsInput).toHaveValue(700);
    expect(screen.getByRole("alert")).toHaveTextContent(/whole number/i);

    fireEvent.change(agentsInput, { target: { value: "620" } });
    fireEvent.keyDown(agentsInput, { key: "Escape" });
    expect(readPanelKindWidth("subagents")).toBe(700);
  });

  it("updates an open normal panel live when edited or cleared in the popover", () => {
    const originalWidth = window.innerWidth;
    Object.defineProperty(window, "innerWidth", {
      configurable: true,
      writable: true,
      value: 2000,
    });
    try {
      writePanelKindWidth("subagents", 700);
      resetWidthStoreForTesting();
      const { result: panelResult } = renderHook(() =>
        useResizableInlinePanel(
          "conv_live",
          {
            ownerId: "conv_live",
            kind: "subagents",
            itemId: "conv_live:tab:subagents",
            openItemIds: ["conv_live:tab:subagents"],
          },
          undefined,
          320,
          true,
          undefined,
          false,
          "conv_live",
          { smartWideEpisode: false },
        ),
      );
      expect(panelResult.current.panelWidth).toBe(700);

      render(<RememberedPanelWidthsSetting />);
      fireEvent.click(screen.getByTestId("remembered-panel-widths-trigger"));

      const agentsInput = screen.getByRole("spinbutton", { name: "Agents width in pixels" });
      fireEvent.change(agentsInput, { target: { value: "540" } });
      fireEvent.keyDown(agentsInput, { key: "Enter" });
      expect(readPanelKindWidth("subagents")).toBe(540);
      expect(panelResult.current.panelWidth).toBe(540);

      fireEvent.click(screen.getByRole("button", { name: "Clear Agents width" }));
      expect(readPanelKindWidth("subagents")).toBeNull();
      expect(panelResult.current.panelWidth).toBe(600);
    } finally {
      Object.defineProperty(window, "innerWidth", {
        configurable: true,
        writable: true,
        value: originalWidth,
      });
      resetWidthStoreForTesting();
    }
  });

  it("allows editing within handle bounds at a 390 px viewport", () => {
    const originalWidth = window.innerWidth;
    Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value: 390 });
    try {
      writePanelKindWidth("files", 368);
      writePanelKindWidth("html", 842);
      render(<RememberedPanelWidthsSetting />);
      fireEvent.click(screen.getByTestId("remembered-panel-widths-trigger"));

      const dialog = screen.getByRole("dialog");
      expect(dialog.className).toContain("max-w-[calc(100vw-2rem)]");

      const filesInput = screen.getByRole("spinbutton", { name: "Files width in pixels" });
      fireEvent.change(filesInput, { target: { value: "420" } });
      fireEvent.blur(filesInput);
      expect(readPanelKindWidth("files")).toBe(420);
    } finally {
      Object.defineProperty(window, "innerWidth", {
        configurable: true,
        writable: true,
        value: originalWidth,
      });
    }
  });

  it("clears without committing dirty draft first and keeps keyboard focus inside the popover", () => {
    writePanelKindWidth("subagents", 700);
    writePanelKindWidth("files", 640);

    render(<RememberedPanelWidthsSetting />);
    fireEvent.click(screen.getByTestId("remembered-panel-widths-trigger"));

    const agentsInput = screen.getByRole("spinbutton", { name: "Agents width in pixels" });
    const clearAgents = screen.getByRole("button", { name: "Clear Agents width" });

    // Typing a dirty value and immediately clicking Clear must delete without saving 620 first.
    const spy = vi.fn();
    window.addEventListener("omnigent:panel-size-preferences-changed", spy);
    try {
      agentsInput.focus();
      fireEvent.change(agentsInput, { target: { value: "620" } });
      fireEvent.pointerDown(clearAgents);
      fireEvent.mouseDown(clearAgents);
      fireEvent.blur(agentsInput, { relatedTarget: clearAgents });
      fireEvent.click(clearAgents);
    } finally {
      window.removeEventListener("omnigent:panel-size-preferences-changed", spy);
    }

    expect(readPanelKindWidth("subagents")).toBeNull();
    // Only one preference write (the clear), never an intermediate commit of 620.
    expect(spy).toHaveBeenCalledTimes(1);

    // Focus must move to the surviving row's input rather than falling back to document.body.
    const filesInput = screen.getByRole("spinbutton", { name: "Files width in pixels" });
    expect(document.activeElement).toBe(filesInput);

    // External deletion of the focused surviving row moves focus to the popover body.
    act(() => {
      writePanelKindWidth("files", null);
    });
    expect(screen.queryByRole("spinbutton")).toBeNull();
    expect(document.activeElement).not.toBe(document.body);
    expect(screen.getByRole("dialog").contains(document.activeElement)).toBe(true);
  });

  it("cancels a dirty draft on Escape without dismissing the popover", () => {
    writePanelKindWidth("subagents", 700);

    render(<RememberedPanelWidthsSetting />);
    fireEvent.click(screen.getByTestId("remembered-panel-widths-trigger"));

    const agentsInput = screen.getByRole("spinbutton", { name: "Agents width in pixels" });
    fireEvent.change(agentsInput, { target: { value: "620" } });
    fireEvent.keyDown(agentsInput, { key: "Escape", bubbles: true });

    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(readPanelKindWidth("subagents")).toBe(700);
    expect(agentsInput).toHaveValue(700);
  });

  it("refreshes the upper bound on window resize while the popover is open", () => {
    const originalWidth = window.innerWidth;
    Object.defineProperty(window, "innerWidth", {
      configurable: true,
      writable: true,
      value: 2000,
    });
    try {
      writePanelKindWidth("subagents", 700);

      render(<RememberedPanelWidthsSetting />);
      fireEvent.click(screen.getByTestId("remembered-panel-widths-trigger"));

      const agentsInput = screen.getByRole("spinbutton", { name: "Agents width in pixels" });
      expect(agentsInput).toHaveAttribute("max", "2400");

      Object.defineProperty(window, "innerWidth", {
        configurable: true,
        writable: true,
        value: 3600,
      });
      fireEvent(window, new Event("resize"));

      expect(agentsInput).toHaveAttribute("max", "3112");
      fireEvent.change(agentsInput, { target: { value: "2800" } });
      fireEvent.keyDown(agentsInput, { key: "Enter" });
      expect(readPanelKindWidth("subagents")).toBe(2800);
    } finally {
      Object.defineProperty(window, "innerWidth", {
        configurable: true,
        writable: true,
        value: originalWidth,
      });
    }
  });

  it("commits a dirty edit when tabbing onto Clear without activating Clear", () => {
    writePanelKindWidth("subagents", 700);

    render(<RememberedPanelWidthsSetting />);
    fireEvent.click(screen.getByTestId("remembered-panel-widths-trigger"));

    const agentsInput = screen.getByRole("spinbutton", { name: "Agents width in pixels" });
    const clearAgents = screen.getByRole("button", { name: "Clear Agents width" });

    agentsInput.focus();
    fireEvent.change(agentsInput, { target: { value: "620" } });
    // Tabbing from the input puts focus on the next tab stop (Clear) without pointer-down.
    fireEvent.blur(agentsInput, { relatedTarget: clearAgents });

    expect(readPanelKindWidth("subagents")).toBe(620);
    expect(agentsInput).toHaveValue(620);
  });

  it("does not emit live edit notifications or drop open overrides when storage write fails", () => {
    const originalWidth = window.innerWidth;
    Object.defineProperty(window, "innerWidth", {
      configurable: true,
      writable: true,
      value: 2400,
    });
    try {
      resetWidthStoreForTesting();
      const { result: panelResult, rerender } = renderHook(
        ({ session, openItemIds }) =>
          useResizableInlinePanel(
            session,
            {
              ownerId: session,
              kind: "subagents",
              itemId: `${session}:tab:subagents`,
              openItemIds,
            },
            undefined,
            320,
            true,
            undefined,
            false,
            session,
            { smartWideEpisode: false },
          ),
        {
          initialProps: {
            session: "conv_fail_a",
            openItemIds: ["conv_fail_a:tab:subagents"],
          },
        },
      );

      // Session A has manual override 900; session B writes 700 to storage.
      act(() =>
        panelResult.current.handleProps.onMouseDown({
          clientX: 2400 - 600,
          preventDefault: () => {},
        } as React.MouseEvent),
      );
      act(() => {
        window.dispatchEvent(new MouseEvent("mousemove", { clientX: 2400 - 900 }));
        window.dispatchEvent(new MouseEvent("mouseup", { clientX: 2400 - 900 }));
      });
      rerender({
        session: "conv_fail_b",
        openItemIds: ["conv_fail_a:tab:subagents", "conv_fail_b:tab:subagents"],
      });
      act(() =>
        panelResult.current.handleProps.onMouseDown({
          clientX: 2400 - 900,
          preventDefault: () => {},
        } as React.MouseEvent),
      );
      act(() => {
        window.dispatchEvent(new MouseEvent("mousemove", { clientX: 2400 - 700 }));
        window.dispatchEvent(new MouseEvent("mouseup", { clientX: 2400 - 700 }));
      });
      rerender({
        session: "conv_fail_a",
        openItemIds: ["conv_fail_a:tab:subagents", "conv_fail_b:tab:subagents"],
      });
      expect(panelResult.current.panelWidth).toBe(900);
      expect(readPanelKindWidth("subagents")).toBe(700);

      render(<RememberedPanelWidthsSetting />);
      fireEvent.click(screen.getByTestId("remembered-panel-widths-trigger"));
      const agentsInput = screen.getByRole("spinbutton", { name: "Agents width in pixels" });

      const editSpy = vi.fn();
      window.addEventListener("omnigent:remembered-panel-width-edited", editSpy);
      const setItemSpy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new Error("QuotaExceededError");
      });
      try {
        fireEvent.change(agentsInput, { target: { value: "620" } });
        fireEvent.keyDown(agentsInput, { key: "Enter" });
      } finally {
        setItemSpy.mockRestore();
        window.removeEventListener("omnigent:remembered-panel-width-edited", editSpy);
      }

      expect(editSpy).not.toHaveBeenCalled();
      expect(readPanelKindWidth("subagents")).toBe(700);
      expect(panelResult.current.panelWidth).toBe(900);
      expect(agentsInput).toHaveValue(700);
      expect(screen.getByRole("alert")).toHaveTextContent(/could not save/i);
    } finally {
      Object.defineProperty(window, "innerWidth", {
        configurable: true,
        writable: true,
        value: originalWidth,
      });
      resetWidthStoreForTesting();
    }
  });
});
