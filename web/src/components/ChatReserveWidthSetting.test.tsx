import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  readPanelKindWidths,
  readPanelSharePreference,
  readPanelSizePreference,
  writePanelKindWidth,
  writePanelSharePreference,
  writePanelSizePreference,
} from "@/lib/panelSizePreferences";
import {
  ChatPreferredWidthSetting,
  ChatReserveWidthSetting,
  RememberedPanelWidthsSetting,
} from "./ChatReserveWidthSetting";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe("Workspace layout width settings", () => {
  it("saves chat minimum (480–1600), rejects out-of-range drafts, and resets to 600", () => {
    render(<ChatReserveWidthSetting />);
    const input = screen.getByRole("spinbutton", { name: "Chat minimum width" });
    expect(input).toHaveValue(600);
    fireEvent.change(input, { target: { value: "1400" } });
    expect(readPanelSizePreference("inlinePanelChatReserveWidthPx")).toBe(1400);
    fireEvent.change(input, { target: { value: "1800" } });
    fireEvent.blur(input);
    expect(input).toHaveValue(1400);
    expect(readPanelSizePreference("inlinePanelChatReserveWidthPx")).toBe(1400);
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(input).toHaveValue(600);
    expect(readPanelSizePreference("inlinePanelChatReserveWidthPx")).toBeNull();
  });

  it("saves chat preferred (480–2400), notes when minimum exceeds it, and resets to 900", () => {
    writePanelSizePreference("inlinePanelChatReserveWidthPx", 1000);
    render(<ChatPreferredWidthSetting />);
    const input = screen.getByRole("spinbutton", { name: "Chat preferred width" });
    expect(input).toHaveValue(900);
    expect(screen.getByText(/Effective preferred width is 1000 px/)).toBeInTheDocument();

    fireEvent.change(input, { target: { value: "1200" } });
    expect(readPanelSizePreference("chatPreferredWidthPx")).toBe(1200);
    expect(screen.queryByText(/Effective preferred width/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(input).toHaveValue(900);
    expect(readPanelSizePreference("chatPreferredWidthPx")).toBeNull();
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
    expect(screen.getByText("700 px")).toBeInTheDocument();
    expect(screen.getByText("Files")).toBeInTheDocument();
    expect(screen.getByText("800 px")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("reset-remembered-panel-widths"));
    expect(readPanelKindWidths()).toEqual({});
    expect(readPanelSizePreference("inlinePanelWidthPx")).toBeNull();
    expect(readPanelSizePreference("sidebarWidthPx")).toBe(300);
    expect(readPanelSharePreference("filesTreeShare")).toBe(0.3);
    expect(trigger).toHaveTextContent("0 kinds");
  });
});
