import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  resetShortcutPreference,
  writeShortcutPreference,
} from "@/lib/keyboardShortcutPreferences";
import { useFileFinderHotkey } from "./useFileFinderHotkey";

afterEach(() => {
  cleanup();
  resetShortcutPreference("findFile");
});

describe("useFileFinderHotkey", () => {
  it("triggers on Cmd+P on macOS, suppresses Print on repeat, and leaves Ctrl+P / Shift+Cmd+P / Alt+Cmd+P alone", () => {
    const onToggle = vi.fn();
    renderHook(() => useFileFinderHotkey(onToggle, true, true));

    const ctrlP = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      ctrlKey: true,
      cancelable: true,
    });
    const shiftCmdP = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      metaKey: true,
      shiftKey: true,
      cancelable: true,
    });
    const altCmdP = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      metaKey: true,
      altKey: true,
      cancelable: true,
    });
    const repeatCmdP = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      metaKey: true,
      repeat: true,
      cancelable: true,
    });
    act(() => {
      window.dispatchEvent(ctrlP);
      window.dispatchEvent(shiftCmdP);
      window.dispatchEvent(altCmdP);
      window.dispatchEvent(repeatCmdP);
    });
    expect(onToggle).not.toHaveBeenCalled();
    expect(ctrlP.defaultPrevented).toBe(false);
    expect(shiftCmdP.defaultPrevented).toBe(false);
    expect(altCmdP.defaultPrevented).toBe(false);
    // Repeated Cmd+P must still cancel browser Print without toggling again.
    expect(repeatCmdP.defaultPrevented).toBe(true);

    const cmdP = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      metaKey: true,
      cancelable: true,
    });
    act(() => {
      window.dispatchEvent(cmdP);
    });
    expect(onToggle).toHaveBeenCalledTimes(1);
    expect(cmdP.defaultPrevented).toBe(true);
  });

  it("respects custom shortcut rebinding and disabling while still suppressing browser Print", () => {
    const onToggle = vi.fn();
    writeShortcutPreference("findFile", {
      enabled: true,
      common: [{ code: "KeyJ", modifiers: ["primary", "shift"] }],
    });
    renderHook(() => useFileFinderHotkey(onToggle, true, true));

    const defaultChord = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      metaKey: true,
      cancelable: true,
    });
    const rebound = new KeyboardEvent("keydown", {
      key: "j",
      code: "KeyJ",
      metaKey: true,
      shiftKey: true,
      cancelable: true,
    });
    act(() => {
      window.dispatchEvent(defaultChord);
      window.dispatchEvent(rebound);
    });
    // Default Cmd+P still prevents browser Print, but does not open the finder once rebound.
    expect(defaultChord.defaultPrevented).toBe(true);
    expect(rebound.defaultPrevented).toBe(true);
    expect(onToggle).toHaveBeenCalledTimes(1);

    writeShortcutPreference("findFile", { enabled: false });
    const disabledPrint = new KeyboardEvent("keydown", {
      key: "p",
      code: "KeyP",
      metaKey: true,
      cancelable: true,
    });
    const afterDisable = new KeyboardEvent("keydown", {
      key: "j",
      code: "KeyJ",
      metaKey: true,
      shiftKey: true,
      cancelable: true,
    });
    act(() => {
      window.dispatchEvent(disabledPrint);
      window.dispatchEvent(afterDisable);
    });
    expect(disabledPrint.defaultPrevented).toBe(true);
    expect(afterDisable.defaultPrevented).toBe(false);
    expect(onToggle).toHaveBeenCalledTimes(1);
  });
});
