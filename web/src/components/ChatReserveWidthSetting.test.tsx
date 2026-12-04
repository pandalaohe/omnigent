import { cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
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
});
