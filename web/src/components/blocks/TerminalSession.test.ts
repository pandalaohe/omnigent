// Unit tests for the terminal session's pure helpers.
//
// The full TerminalSession constructor needs a real xterm + WebSocket
// + DOM container, so it's exercised via manual REPL verification (see
// TerminalView.test.ts). `openTerminalLink` is the click handler the
// terminal link provider delegates to — the piece that makes terminal URLs
// open the right way — so we pin it here.

import { FitAddon } from "@xterm/addon-fit";
import { WebglAddon } from "@xterm/addon-webgl";
import { Terminal } from "@xterm/xterm";
import { render } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TerminalClipboardAction } from "@/lib/terminalPaste";
import { TerminalSelectionHandles } from "./TerminalSelectionHandles";
import { MOBILE_ASSISTANT_STORAGE_KEY } from "@/lib/mobileAssistantPreferences";
import { installTerminalHardwareInput } from "@/lib/terminalHardwareInput";
import {
  terminalHardwareKeyAction,
  writeTerminalKeyboardPreferences,
} from "@/lib/terminalKeyboardPreferences";
import {
  terminalSoftKeyPayload,
  TerminalSession,
  WHEEL_REPORTS_MAX_PER_EVENT,
  applyTerminalCopy,
  decodeTerminalClipboardBase64,
  hadRecentTerminalInput,
  isUnexpectedTerminalClose,
  loadWebglRenderer,
  openTerminalLink,
  parseTerminalClipboardMessage,
  resolveTerminalWorkspaceFileLink,
  sgrWheelReports,
  terminalFitReserveWidth,
  terminalTheme,
  touchScrollPayload,
  type ConnectionState,
  wheelReportPayload,
  type WheelMouseState,
  type WheelScreenMetrics,
} from "./TerminalSession";

describe("openTerminalLink", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("opens the uri in a new tab with noopener,noreferrer", () => {
    // Stub window.open so we observe the call without spawning a tab.
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const event = new MouseEvent("click");

    openTerminalLink(event, "https://example.com/foo");

    // Proves the handler routes the detected URL to a new tab with the
    // hardening flags. If it regressed to navigating in-place, _blank
    // would be missing and the live terminal session would be torn down.
    expect(openSpy).toHaveBeenCalledWith(
      "https://example.com/foo",
      "_blank",
      "noopener,noreferrer",
    );
  });

  it("routes same-origin session links in-place without opening a new tab", () => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const pushSpy = vi.spyOn(window.history, "pushState");
    const event = new MouseEvent("click");
    const preventSpy = vi.spyOn(event, "preventDefault");

    openTerminalLink(event, `${window.location.origin}/c/conv_next`);

    expect(preventSpy).toHaveBeenCalledOnce();
    expect(openSpy).not.toHaveBeenCalled();
    expect(pushSpy).toHaveBeenCalledWith(null, "", "/c/conv_next");
  });

  it("keeps the router's history index on the entry it pushes", () => {
    window.history.replaceState({ usr: null, key: "start", idx: 3 }, "", "/c/conv_a");
    openTerminalLink(new MouseEvent("click"), `${window.location.origin}/c/conv_b`);
    expect(window.history.state).toEqual({ usr: null, key: expect.any(String), idx: 4 });
    expect(window.location.pathname).toBe("/c/conv_b");
  });

  it("does not reopen the current same-origin session link", () => {
    window.history.replaceState(null, "", "/c/conv_current");
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const pushSpy = vi.spyOn(window.history, "pushState");
    const event = new MouseEvent("click");

    openTerminalLink(event, `${window.location.origin}/c/conv_current`);

    expect(openSpy).not.toHaveBeenCalled();
    expect(pushSpy).not.toHaveBeenCalled();
  });

  it("rebases session links under the configured base path", () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    window.history.replaceState(null, "", "/proxy/6767/");
    try {
      const pushSpy = vi.spyOn(window.history, "pushState");
      const event = new MouseEvent("click");
      // Unprefixed terminal link is rebased under the basename.
      openTerminalLink(event, `${window.location.origin}/c/conv_x`);
      expect(pushSpy).toHaveBeenCalledWith(null, "", "/proxy/6767/c/conv_x");
      // Already-prefixed link is pushed unchanged (idempotent, no doubling).
      openTerminalLink(event, `${window.location.origin}/proxy/6767/c/conv_y`);
      expect(pushSpy).toHaveBeenCalledWith(null, "", "/proxy/6767/c/conv_y");
    } finally {
      delete window.__OMNIGENT_BASE_PATH__;
    }
  });

  it("prevents the click's default in-place navigation", () => {
    vi.spyOn(window, "open").mockReturnValue(null);
    const event = new MouseEvent("click");
    const preventSpy = vi.spyOn(event, "preventDefault");

    openTerminalLink(event, "https://example.com/foo");

    // Without preventDefault the click's default navigation would unload the
    // SPA (and kill the WebSocket-attached terminal) before window.open's
    // tab is usable.
    expect(preventSpy).toHaveBeenCalledOnce();
  });

  it("lets the app consume an OSC 8 file link instead of opening the browser", () => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);
    const onFileLink = vi.fn(() => true);
    const event = new MouseEvent("click");

    openTerminalLink(event, "file:///home/u/ws/src/app.ts#L42", onFileLink);

    expect(onFileLink).toHaveBeenCalledWith("file:///home/u/ws/src/app.ts#L42");
    expect(openSpy).not.toHaveBeenCalled();
  });

  it("keeps the normal external-link path when the app declines a link", () => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    openTerminalLink(new MouseEvent("click"), "https://example.com/foo", () => false);

    expect(openSpy).toHaveBeenCalledWith(
      "https://example.com/foo",
      "_blank",
      "noopener,noreferrer",
    );
  });

  it.each([
    "file:///etc/hosts#L1",
    "javascript:alert(document.domain)",
    "data:text/html,<script>alert(1)</script>",
    "mailto:user@example.com",
  ])("does not browser-open a declined non-HTTP OSC 8 link: %s", (uri) => {
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    openTerminalLink(new MouseEvent("click"), uri, () => false);

    expect(openSpy).not.toHaveBeenCalled();
  });
});

describe("resolveTerminalWorkspaceFileLink", () => {
  const ROOT = "/home/u/ws";
  const HOME = "/home/u";

  it.each([
    ["file:///home/u/ws/src/app.ts", "src/app.ts", null],
    ["file:///home/u/ws/src/app.ts:42", "src/app.ts", 42],
    ["file:///home/u/ws/src/app.ts:42:7", "src/app.ts", 42],
    ["file:///home/u/ws/src/app.ts#L43", "src/app.ts", 43],
    ["file:///home/u/ws/src/app.ts#L44C3", "src/app.ts", 44],
    ["file:///home/u/ws/Design%20Notes.md#L46", "Design Notes.md", 46],
  ])("resolves %s", (uri, path, line) => {
    expect(resolveTerminalWorkspaceFileLink(uri, ROOT, HOME)).toEqual({ path, line });
  });

  it.each([
    ["file:///home/u/ws/src/app.ts#L45-L50", 45, 50],
    ["file:///home/u/ws/src/app.ts:45-50", 45, 50],
    ["file:///home/u/ws/src/app.ts:50-45", 50, undefined],
  ])("carries the cited range of %s", (uri, line, endLine) => {
    expect(resolveTerminalWorkspaceFileLink(uri, ROOT, HOME)).toStrictEqual({
      path: "src/app.ts",
      line,
      ...(endLine ? { endLine } : {}),
    });
  });

  it.each([
    "https://example.com/src/app.ts#L42",
    "file:///etc/hosts#L1",
    "file:///home/u/ws/src/app.ts#heading",
    "file:///home/u/ws/src/app.ts?line=42",
    "file://fileserver/home/u/ws/src/app.ts#L42",
    "file:///home/u/ws/%E0%A4%A.md#L42",
  ])("rejects a non-workspace or unsafe target: %s", (uri) => {
    expect(resolveTerminalWorkspaceFileLink(uri, ROOT, HOME)).toBeNull();
  });
});

describe("applyTerminalCopy", () => {
  function copyEvent() {
    const setData = vi.fn();
    const preventDefault = vi.fn();
    const event: Pick<ClipboardEvent, "clipboardData" | "preventDefault"> = {
      clipboardData: { setData } as unknown as DataTransfer,
      preventDefault,
    };
    return { event, setData, preventDefault };
  }

  it("writes the selection to the clipboard and prevents default", () => {
    const { event, setData, preventDefault } = copyEvent();

    // A real selection must be placed on the clipboard as text/plain and
    // the browser's default (per-visual-row) copy suppressed, so a
    // soft-wrapped paragraph pastes as the single logical line that
    // getSelection() already reflowed.
    expect(applyTerminalCopy(event, "selected text")).toBe(true);
    expect(setData).toHaveBeenCalledWith("text/plain", "selected text");
    expect(preventDefault).toHaveBeenCalledOnce();
  });

  it("does nothing when there is no selection", () => {
    const { event, setData, preventDefault } = copyEvent();

    // With no selection the event must be left untouched so the browser's
    // default copy behavior still applies (and we never clobber the
    // clipboard with an empty string).
    expect(applyTerminalCopy(event, "")).toBe(false);
    expect(setData).not.toHaveBeenCalled();
    expect(preventDefault).not.toHaveBeenCalled();
  });
});

describe("tmux clipboard parsing", () => {
  function utf8Base64(text: string): string {
    const bytes = new TextEncoder().encode(text);
    return btoa(String.fromCharCode(...bytes));
  }

  it("decodes bounded UTF-8 base64", () => {
    expect(decodeTerminalClipboardBase64(utf8Base64("hello λ\nworld"))).toBe("hello λ\nworld");
    expect(decodeTerminalClipboardBase64("not base64")).toBeNull();
    expect(decodeTerminalClipboardBase64("")).toBeNull();
  });

  it("accepts only the clipboard-write websocket schema", () => {
    const encoded = utf8Base64("from control mode");
    expect(
      parseTerminalClipboardMessage(
        JSON.stringify({ type: "clipboard-write", encoding: "base64", data: encoded }),
      ),
    ).toBe("from control mode");
    expect(
      parseTerminalClipboardMessage(JSON.stringify({ type: "resize", data: encoded })),
    ).toBeNull();
    expect(parseTerminalClipboardMessage("not json")).toBeNull();
  });

  it("requires positive, recent input timing", () => {
    expect(hadRecentTerminalInput(9000, 10_000)).toBe(true);
    expect(hadRecentTerminalInput(0, 100)).toBe(false);
    expect(hadRecentTerminalInput(1000, 10_000)).toBe(false);
    expect(hadRecentTerminalInput(2000, 1000)).toBe(false);
  });
});

describe("loadWebglRenderer", () => {
  it("returns null without throwing when WebGL is unavailable", () => {
    // jsdom has no WebGL context (getContext() is unimplemented), so this
    // exercises the exact degraded environment the fallback exists for:
    // headless CI, a blocklisted GPU, or a browser with WebGL disabled.
    // The function must swallow the failure and return null so the caller
    // keeps the working DOM renderer — a throw here would crash terminal
    // construction and leave the user with no terminal at all.
    const term = new Terminal();
    const container = document.createElement("div");
    term.open(container);

    expect(loadWebglRenderer(term)).toBeNull();

    term.dispose();
  });
});

describe("terminalTheme", () => {
  it("uses a light ANSI bright-black in light mode", () => {
    const theme = terminalTheme(false);

    // Codex paints its prompt/input band with ANSI gray. In the web light
    // theme that gray must be a pale surface so dark prompt text remains
    // readable.
    expect(theme.background).toBe("#ffffff");
    expect(theme.foreground).toBe("#18181b");
    expect(theme.brightBlack).toBe("#e4e4e7");

    // CLIs that assume a dark terminal paint primary text with ANSI
    // white / bright-white. On the white card background those slots must
    // be dark, or the text renders white-on-white and disappears.
    expect(theme.white).toBe("#3f3f46");
    expect(theme.brightWhite).toBe("#18181b");
  });

  it("keeps dark mode terminal surfaces dark", () => {
    const theme = terminalTheme(true);

    // Dark mode should retain the terminal-like contrast the rest of the
    // app expects rather than inheriting the light prompt-band treatment.
    expect(theme.background).toBe("#0a0a0a");
    expect(theme.foreground).toBe("#e4e4e7");
    expect(theme.brightBlack).toBe("#71717a");
  });
});

describe("default terminal keyboard shortcuts", () => {
  function keyEvent(init: KeyboardEventInit): KeyboardEvent {
    return new KeyboardEvent("keydown", init);
  }

  function terminalKeyEventPayload(event: KeyboardEvent): string | null {
    const action = terminalHardwareKeyAction(event, { v: 1 }, "macos");
    return action && "bytes" in action ? action.bytes : null;
  }

  it("encodes Shift+Enter as Kitty CSI-u", () => {
    const payload = terminalKeyEventPayload(keyEvent({ key: "Enter", shiftKey: true }));

    // This is the byte sequence prompt-toolkit maps to F20, which the
    // REPL binds to "insert newline". Returning "\x1b\r" here would be
    // the old Alt+Enter fallback, not Kitty/CSI-u support.
    expect(payload).toBe("\x1b[13;2u");
    expect(
      terminalKeyEventPayload(keyEvent({ key: "Enter", code: "NumpadEnter", shiftKey: true })),
    ).toBe(payload);
  });

  it("maps macOS Cmd line shortcuts to their readline control bytes", () => {
    // WHY: Option+key works because xterm encodes Alt as ESC-prefixes, but
    // Cmd (metaKey) combos reach neither xterm nor the PTY — native-terminal
    // line editing (delete to start / home / end) silently did nothing.
    expect(terminalKeyEventPayload(keyEvent({ key: "Backspace", metaKey: true }))).toBe("\x15");
    expect(terminalKeyEventPayload(keyEvent({ key: "ArrowLeft", metaKey: true }))).toBe("\x01");
    expect(terminalKeyEventPayload(keyEvent({ key: "ArrowRight", metaKey: true }))).toBe("\x05");
  });

  it("keeps browser-owned Cmd combos off the mapping", () => {
    // Cmd+C/V/K/R (copy/paste/clear/reload) and every Cmd combo with another
    // modifier must keep their browser meaning — only the bare three
    // line-editing combos are synthesized.
    expect(terminalKeyEventPayload(keyEvent({ key: "c", metaKey: true }))).toBeNull();
    expect(terminalKeyEventPayload(keyEvent({ key: "v", metaKey: true }))).toBeNull();
    expect(terminalKeyEventPayload(keyEvent({ key: "k", metaKey: true }))).toBeNull();
    expect(terminalKeyEventPayload(keyEvent({ key: "r", metaKey: true }))).toBeNull();
    // Meta combined with another modifier (e.g. Cmd+Shift+Backspace, or a
    // Windows-flag AltGr-adjacent event) stays on the default path.
    expect(
      terminalKeyEventPayload(keyEvent({ key: "Backspace", metaKey: true, shiftKey: true })),
    ).toBeNull();
    expect(
      terminalKeyEventPayload(keyEvent({ key: "ArrowLeft", metaKey: true, altKey: true })),
    ).toBeNull();
    // Plain, unmodified keys never hit the mapping either.
    expect(terminalKeyEventPayload(keyEvent({ key: "Backspace" }))).toBeNull();
  });

  it("leaves plain Enter on xterm's default path", () => {
    expect(terminalKeyEventPayload(keyEvent({ key: "Enter" }))).toBeNull();
  });

  it("does not override other modified Enter combinations", () => {
    expect(terminalKeyEventPayload(keyEvent({ key: "Enter", altKey: true }))).toBeNull();
    expect(terminalKeyEventPayload(keyEvent({ key: "Enter", ctrlKey: true }))).toBeNull();
    expect(terminalKeyEventPayload(keyEvent({ key: "Enter", metaKey: true }))).toBeNull();
    expect(
      terminalKeyEventPayload(keyEvent({ key: "Enter", shiftKey: true, altKey: true })),
    ).toBeNull();
  });

  it("does not synthesize Shift+Enter while an IME owns the key event", () => {
    expect(
      terminalKeyEventPayload(keyEvent({ key: "Enter", shiftKey: true, isComposing: true })),
    ).toBeNull();
    expect(
      terminalKeyEventPayload(keyEvent({ key: "Enter", shiftKey: true, keyCode: 229 })),
    ).toBeNull();
  });
});

describe("terminalSoftKeyPayload", () => {
  it("uses normal and application cursor sequences for arrow, Home, and End buttons", () => {
    expect(terminalSoftKeyPayload("arrowUp", false)).toBe("\u001b[A");
    expect(terminalSoftKeyPayload("arrowUp", true)).toBe("\u001bOA");
    expect(terminalSoftKeyPayload("home", false)).toBe("\u001b[H");
    expect(terminalSoftKeyPayload("home", true)).toBe("\u001bOH");
    expect(terminalSoftKeyPayload("end", false)).toBe("\u001b[F");
    expect(terminalSoftKeyPayload("end", true)).toBe("\u001bOF");
  });

  it("maps the non-arrow mobile keys to terminal control bytes", () => {
    expect(terminalSoftKeyPayload("escape", false)).toBe("\u001b");
    expect(terminalSoftKeyPayload("tab", false)).toBe("\t");
    expect(terminalSoftKeyPayload("enter", false)).toBe("\r");
  });
});

describe("isUnexpectedTerminalClose", () => {
  it("treats transport-shaped close codes as reconnectable", () => {
    // WHY: 1001/1006/1012/1013 happen TO the connection (proxy restart, dead
    // TCP on tab thaw, service restart) rather than being a deliberate end, so
    // a reconnect is appropriate.
    expect(isUnexpectedTerminalClose(1001)).toBe(true);
    expect(isUnexpectedTerminalClose(1006)).toBe(true);
    expect(isUnexpectedTerminalClose(1012)).toBe(true);
    expect(isUnexpectedTerminalClose(1013)).toBe(true);
    // 1005 "no status" is the browser's other no-clean-close sentinel
    // (mirror of 1006); a server redeploy behind an ingress surfaces as
    // 1005. 1011/1014 are the proxy's server-error / bad-gateway codes
    // while the backend restarts.
    expect(isUnexpectedTerminalClose(1005)).toBe(true);
    expect(isUnexpectedTerminalClose(1011)).toBe(true);
    expect(isUnexpectedTerminalClose(1014)).toBe(true);
  });

  it("treats deliberate closes (normal, policy, app 4xxx) as terminal", () => {
    // WHY: 1000 normal, 1008 policy, and the app's 4xxx codes mean the server
    // decided the attach should end — reconnecting would loop or resurrect a
    // terminal the user intentionally left.
    expect(isUnexpectedTerminalClose(1000)).toBe(false);
    expect(isUnexpectedTerminalClose(1008)).toBe(false);
    expect(isUnexpectedTerminalClose(4404)).toBe(false);
    expect(isUnexpectedTerminalClose(4405)).toBe(false);
    expect(isUnexpectedTerminalClose(4500)).toBe(false);
  });
});

describe("sgrWheelReports", () => {
  it("encodes wheel-up as button 64 and wheel-down as 65, one report per line", () => {
    expect(sgrWheelReports(-2, 5, 7)).toBe("\x1b[<64;5;7M\x1b[<64;5;7M");
    expect(sgrWheelReports(1, 1, 1)).toBe("\x1b[<65;1;1M");
  });

  it("emits nothing for zero lines", () => {
    expect(sgrWheelReports(0, 5, 7)).toBe("");
  });
});

describe("wheelReportPayload", () => {
  const sgrModes: WheelMouseState = { mouseTrackingMode: "vt200", sgrEncoding: true };
  const screen: WheelScreenMetrics = {
    left: 0,
    top: 0,
    cellWidth: 8,
    cellHeight: 16,
    cols: 80,
    rows: 24,
  };

  /** Count occurrences of an SGR report prefix without a control-char regex. */
  function countReports(data: string, prefix: string): number {
    return data.split(prefix).length - 1;
  }

  function wheelEvent(
    deltaY: number,
    over: Partial<Pick<WheelEvent, "deltaMode" | "shiftKey" | "clientX" | "clientY">> = {},
  ) {
    return {
      deltaY,
      deltaMode: WheelEvent.DOM_DELTA_PIXEL,
      shiftKey: false,
      clientX: 100,
      clientY: 100,
      ...over,
    };
  }

  it("defers to xterm and resets the carry when mouse tracking is off", () => {
    // WHY: with no app tracking (a plain shell on the control transport) the
    // wheel must scroll xterm's native scrollback, and a stale fraction from a
    // previous tracking-on scroll must not leak into the next one.
    const result = wheelReportPayload(
      wheelEvent(-40),
      { mouseTrackingMode: "none", sgrEncoding: true },
      screen,
      0.9,
    );
    expect(result).toEqual({ consume: false, data: "", partial: 0 });
  });

  it("defers to xterm when the program did not request SGR encoding", () => {
    // WHY: synthesized reports are SGR-formatted; a program tracking the
    // mouse with the legacy default encoding could not parse them.
    const result = wheelReportPayload(
      wheelEvent(-40),
      { mouseTrackingMode: "vt200", sgrEncoding: false },
      screen,
      0,
    );
    expect(result.consume).toBe(false);
  });

  it("defers on shift-wheel, zero delta, and unmeasurable layout, keeping the carry", () => {
    // WHY: shift-wheel mirrors xterm's built-in escape hatch; deltaY 0 is a
    // horizontal-only tick; null screen means layout isn't measurable yet. None
    // of these should destroy accumulated fractional scroll.
    for (const [ev, scr] of [
      [wheelEvent(-40, { shiftKey: true }), screen],
      [wheelEvent(0), screen],
      [wheelEvent(-40), null],
    ] as const) {
      expect(wheelReportPayload(ev, sgrModes, scr, 0.4)).toEqual({
        consume: false,
        data: "",
        partial: 0.4,
      });
    }
  });

  it("accumulates small trackpad deltas across events into whole-line reports", () => {
    // WHY: this is the macOS-trackpad regression this helper exists for —
    // xterm's own conversion damps sub-50px deltas to nearly nothing. Ten 4px
    // ticks over a 16px cell are 2.5 lines and must yield exactly 2 reports,
    // with the remaining half line carried, and every event consumed so
    // xterm's damped path never double-fires.
    let partial = 0;
    let reports = "";
    for (let i = 0; i < 10; i++) {
      const result = wheelReportPayload(wheelEvent(4), sgrModes, screen, partial);
      expect(result.consume).toBe(true);
      partial = result.partial;
      reports += result.data;
    }
    expect(countReports(reports, "\x1b[<65")).toBe(2);
    expect(partial).toBeCloseTo(0.5);
  });

  it("converts a discrete wheel notch to one report per whole line, carrying the rest", () => {
    const result = wheelReportPayload(wheelEvent(-120), sgrModes, screen, 0);
    expect(countReports(result.data, "\x1b[<64")).toBe(7); // 120/16 = 7.5
    expect(result.partial).toBeCloseTo(-0.5);
  });

  it("honors line and page delta modes", () => {
    const line = wheelReportPayload(
      wheelEvent(3, { deltaMode: WheelEvent.DOM_DELTA_LINE }),
      sgrModes,
      screen,
      0,
    );
    expect(countReports(line.data, "\x1b[<65")).toBe(3);

    const page = wheelReportPayload(
      wheelEvent(1, { deltaMode: WheelEvent.DOM_DELTA_PAGE }),
      sgrModes,
      screen,
      0,
    );
    expect(countReports(page.data, "\x1b[<65")).toBe(screen.rows);
  });

  it("caps the reports for one event and discards the excess", () => {
    // WHY: the cap bounds the input burst; discarding (not banking) the excess
    // keeps a pathological delta from continuing to scroll long after the
    // gesture ended.
    const result = wheelReportPayload(wheelEvent(16 * 1000), sgrModes, screen, 0);
    expect(countReports(result.data, "\x1b[<65")).toBe(WHEEL_REPORTS_MAX_PER_EVENT);
    expect(result.partial).toBe(0);
  });

  it("places the report at the pointer's cell, clamped to the grid", () => {
    // clientX 100 / 8px = col 13 (1-based); clientY 100 / 16px = row 7.
    const at = wheelReportPayload(wheelEvent(16), sgrModes, screen, 0);
    expect(at.data).toBe("\x1b[<65;13;7M");

    // Pointer outside the grid clamps to the edges instead of emitting
    // coordinates tmux/the app would reject.
    const clamped = wheelReportPayload(
      wheelEvent(16, { clientX: -50, clientY: 99999 }),
      sgrModes,
      screen,
      0,
    );
    expect(clamped.data).toBe("\x1b[<65;1;24M");
  });
});

describe("touchScrollPayload", () => {
  const noTracking: WheelMouseState = { mouseTrackingMode: "none", sgrEncoding: false };
  const sgrModes: WheelMouseState = { mouseTrackingMode: "vt200", sgrEncoding: true };
  const screen: WheelScreenMetrics = {
    left: 0,
    top: 0,
    cellWidth: 8,
    cellHeight: 16,
    cols: 80,
    rows: 24,
  };

  function drag(previousY: number, currentY: number, clientX = 100) {
    return { previousY, currentY, clientX };
  }

  it("leaves the gesture to the browser when layout is unmeasurable, keeping the carry", () => {
    // WHY: pre-mount (or jsdom) there is no grid to convert pixels to lines;
    // consuming the event would swallow the gesture with no effect at all.
    expect(touchScrollPayload(drag(100, 50), noTracking, null, 0.4)).toEqual({
      consume: false,
      lines: 0,
      data: "",
      partial: 0.4,
    });
  });

  it("scrolls xterm's scrollback when no app is tracking the mouse", () => {
    // WHY: this is the reported bug's exact shape — a plain shell on a phone.
    // Dragging the finger DOWN 64px over 16px cells reveals 4 older lines:
    // negative lines (scrollLines scrolls up for negative amounts), no reports.
    const result = touchScrollPayload(drag(100, 164), noTracking, screen, 0);
    expect(result).toEqual({ consume: true, lines: -4, data: "", partial: 0 });
  });

  it("accumulates small drag steps across moves into whole lines", () => {
    // WHY: touchmove fires with tiny deltas; without a carry a slow drag
    // would floor every step to zero lines and never move at all.
    let partial = 0;
    let lines = 0;
    for (let i = 0; i < 10; i++) {
      const result = touchScrollPayload(
        drag(100 + i * 4, 100 + (i + 1) * 4),
        noTracking,
        screen,
        partial,
      );
      expect(result.consume).toBe(true);
      partial = result.partial;
      lines += result.lines;
    }
    // 40px total / 16px cells = 2.5 lines: 2 whole lines back, 0.5 carried.
    expect(lines).toBe(-2);
    expect(partial).toBeCloseTo(-0.5);
  });

  it("synthesizes SGR wheel reports at the touched cell when the app tracks the mouse", () => {
    // WHY: a mouse-tracking TUI (e.g. Claude Code) owns scrolling; the drag
    // must reach it as wheel reports, exactly like the wheel path. A downward
    // 32px drag is 2 lines of "older" — wheel-up, button 64 — placed at the
    // finger's cell (x 100/8 = col 13, y 164/16 = row 11, 1-based).
    const result = touchScrollPayload(drag(132, 164), sgrModes, screen, 0);
    expect(result.lines).toBe(0);
    expect(result.data).toBe("\x1b[<64;13;11M".repeat(2));
    expect(result.partial).toBe(0);
  });

  it("caps per-step reports and discards the excess on the tracking path", () => {
    // WHY: same flood guard as the wheel path — a giant drag step must not
    // bank hundreds of lines that keep scrolling after the finger stops.
    const result = touchScrollPayload(drag(16 * 1000, 0), sgrModes, screen, 0);
    expect(result.data.split("\x1b[<65").length - 1).toBe(WHEEL_REPORTS_MAX_PER_EVENT);
    expect(result.partial).toBe(0);
  });
});

// ---------------------------------------------------------------------------
// TerminalSession class — wired up against a fake WebSocket + ResizeObserver.
// The real xterm Terminal runs (it already does in jsdom for loadWebglRenderer
// above), but the WebSocket and ResizeObserver globals are stubbed so the
// constructor can complete and we can drive its event handlers directly.
// ---------------------------------------------------------------------------

class FakeWebSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];
  readyState = 0;
  binaryType = "blob";
  sent: (string | Uint8Array)[] = [];
  closed = false;
  private listeners: Record<string, ((ev: unknown) => void)[]> = {};
  url: string;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  addEventListener(type: string, fn: (ev: unknown) => void) {
    (this.listeners[type] ??= []).push(fn);
  }

  send(data: string | Uint8Array) {
    this.sent.push(data);
  }

  close() {
    this.closed = true;
    this.readyState = FakeWebSocket.CLOSED;
  }

  // Test helpers to drive the handlers the session registers.
  emit(type: string, ev: unknown) {
    for (const fn of this.listeners[type] ?? []) fn(ev);
  }
  open(sendLegacyOutput = true) {
    this.readyState = FakeWebSocket.OPEN;
    this.emit("open", {});
    if (sendLegacyOutput) this.emit("message", { data: new ArrayBuffer(0) });
  }
}

class FakeResizeObserver {
  static instances: FakeResizeObserver[] = [];
  disconnected = false;
  observed: Element[] = [];
  cb: () => void;
  constructor(cb: () => void) {
    this.cb = cb;
    FakeResizeObserver.instances.push(this);
  }
  observe(el: Element) {
    this.observed.push(el);
  }
  disconnect() {
    this.disconnected = true;
  }
}

describe("terminalFitReserveWidth", () => {
  it("holds back the scrollbar's width as the fit does, or nothing without scrollback", () => {
    expect(terminalFitReserveWidth({ options: { scrollback: 1000 } })).toBe(14);
    expect(
      terminalFitReserveWidth({ options: { scrollback: 1000, overviewRuler: { width: 20 } } }),
    ).toBe(20);
    expect(
      terminalFitReserveWidth({ options: { scrollback: 0, overviewRuler: { width: 20 } } }),
    ).toBe(0);
  });
});

describe("TerminalSession", () => {
  beforeEach(() => {
    FakeWebSocket.instances = [];
    FakeResizeObserver.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket);
    vi.stubGlobal("ResizeObserver", FakeResizeObserver);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function makeSession(
    onActivity?: () => void,
    onInput?: () => void,
    clipboardEnabled = true,
    onClipboardRequest?: (text: string) => void,
    focusOnConnect = true,
    adaptCodexPalette = false,
    onClipboardAction?: TerminalClipboardAction,
    scrollPastEnd = false,
  ) {
    const states: ConnectionState[] = [];
    const container = document.createElement("div");
    document.body.appendChild(container);
    // jsdom has neither checkVisibility nor layout; report the container as laid out.
    container.checkVisibility = () => true;
    const session = new TerminalSession(
      container,
      "ws://localhost/attach",
      (s) => states.push(s),
      false,
      onActivity,
      onInput,
      clipboardEnabled,
      onClipboardRequest,
      focusOnConnect,
      adaptCodexPalette,
      undefined,
      onClipboardAction,
      false,
      scrollPastEnd,
    );
    return { session, states, container, socket: FakeWebSocket.instances.at(-1)! };
  }

  function makeWheelSession(scrollPastEnd: boolean) {
    const fixture = makeSession(
      undefined,
      undefined,
      true,
      undefined,
      false,
      false,
      undefined,
      scrollPastEnd,
    );
    const { session, container } = fixture;
    const term = (session as unknown as { term: Terminal }).term;
    term.resize(40, 8);
    const screen = container.querySelector<HTMLElement>(".xterm-screen")!;
    const measure = vi.spyOn(screen, "getBoundingClientRect");
    const setScreenHeight = (height: number) => {
      measure.mockReturnValue({ height, width: 400, left: 0, top: 0 } as DOMRect);
    };
    setScreenHeight(160);
    const wheel = (target: Element, deltaY: number) =>
      target.dispatchEvent(new WheelEvent("wheel", { bubbles: true, cancelable: true, deltaY }));
    const write = (data: string) =>
      new Promise<void>((resolve) => {
        term.write(data, resolve);
      });
    return { ...fixture, term, screen, setScreenHeight, wheel, write };
  }

  it("raises the Shell cursor after live scrollback and reverses over the blank area without PTY traffic", async () => {
    const { session, socket, term, screen, wheel, write } = makeWheelSession(true);
    try {
      socket.open();
      await write("line\r\n".repeat(12));
      expect(term.buffer.active.baseY).toBeGreaterThan(0);
      // jsdom cannot lay out xterm's scrollbar. Report a viewport in history.
      const viewportY = vi.spyOn(term.buffer.active, "viewportY", "get").mockReturnValue(0);
      wheel(screen, 40);
      expect(screen.style.translate).toBe("");
      viewportY.mockRestore();
      const sent = [...socket.sent];

      expect(wheel(screen, 40)).toBe(false);
      expect(screen.style.translate).toBe("0 -40px");
      wheel(term.element!, 999);
      expect(screen.style.translate).toBe("0 -120px");
      expect(term.element?.style.translate).toBe("");
      expect(term.buffer.active.viewportY).toBe(term.buffer.active.baseY);
      expect([term.cols, term.rows]).toEqual([40, 8]);
      expect(socket.sent).toEqual(sent);

      wheel(term.element!, -20);
      expect(screen.style.translate).toBe("0 -100px");
      wheel(term.element!, -999);
      expect(screen.style.translate).toBe("");
    } finally {
      session.dispose();
    }
  });

  it("keeps typing at the lifted prompt and adjusts when incoming output moves the cursor up", async () => {
    const { session, socket, term, screen, setScreenHeight, wheel, write } = makeWheelSession(true);
    try {
      socket.open();
      await write("\x1b[8;1H$ ");
      wheel(screen, 999);
      term.element!.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true }));
      expect(document.activeElement).toBe(term.textarea);
      term.input("a", true);
      expect(socket.sent.at(-1)).toEqual(new TextEncoder().encode("a"));
      expect(screen.style.translate).toBe("0 -120px");

      // Renderer cell height can change even while the terminal's grid size stays fixed.
      setScreenHeight(128);
      FakeResizeObserver.instances.find((observer) => observer.observed.includes(screen))!.cb();
      expect(screen.style.translate).toBe("0 -96px");
      expect([term.cols, term.rows]).toEqual([40, 8]);

      const parsed = new Promise<void>((resolve) => {
        const subscription = term.onWriteParsed(() => {
          subscription.dispose();
          resolve();
        });
      });
      const bytes = new TextEncoder().encode("\x1b[3;1Hnew prompt ");
      const data = new ArrayBuffer(bytes.length);
      new Uint8Array(data).set(bytes);
      socket.emit("message", { data });
      await parsed;
      expect(term.buffer.active.getLine(2)?.translateToString(true)).toBe("new prompt ");
      expect(screen.style.translate).toBe("0 -16px");

      await write("\x1b[?1049h");
      wheel(screen, 40);
      expect(screen.style.translate).toBe("");
      await write("\x1b[?1049l\x1b[8;1H");
      wheel(screen, 999);
      expect(screen.style.translate).toBe("0 -96px");
      await write("\x1b[?1000h\x1b[?1006h");
      expect(screen.style.translate).toBe("");
      expect(term.modes.mouseTrackingMode).toBe("vt200");
      // xterm's mouse coordinates need real character layout. Check that the
      // capture handler yields the event to xterm when tracking takes over.
      const receiveWheel = vi.fn();
      term.element!.addEventListener("wheel", receiveWheel);
      wheel(screen, 16);
      expect(receiveWheel).toHaveBeenCalledOnce();
    } finally {
      session.dispose();
    }
  });

  it("keeps scroll past end opt-in for Shell surfaces", async () => {
    const { session, screen, wheel, write } = makeWheelSession(false);
    try {
      await write("\x1b[8;1H");
      wheel(screen, 40);
      expect(screen.style.translate).toBe("");
    } finally {
      session.dispose();
    }
  });

  it("resumes at the last parsed byte and keeps the ConPTY screen and split escape", async () => {
    const { session, states, socket } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const epoch = "0123456789abcdef".repeat(2);
    const resolve = async () => ({ url: "ws://example.test/attach?route=relay", isRelay: true });
    const meta = (target: FakeWebSocket, offset: number, through: number, prelude: string | null) =>
      target.emit("message", {
        data: JSON.stringify({ type: "replay_meta", epoch, offset, through, prelude }),
      });
    const output = (target: FakeWebSocket, text: string | number[]) => {
      const bytes = typeof text === "string" ? new TextEncoder().encode(text) : text;
      const data = new ArrayBuffer(bytes.length);
      new Uint8Array(data).set(bytes);
      target.emit("message", { data });
    };
    const ack = (offset: number) => JSON.stringify({ type: "output_ack", offset });
    const resizes = (target: FakeWebSocket) =>
      target.sent.filter((data) => typeof data === "string" && data.includes('"resize"'));
    expect(new URL(socket.url).searchParams.get("conpty_replay")).toBe("2");

    socket.open(false);
    term.resize(40, 8);
    expect(session.canPaste()).toBe(false);
    expect(resizes(socket)).toHaveLength(0);
    expect(states).toHaveLength(0);
    const before = "\x1b[?2004hbefore\r\n";
    meta(socket, 0, before.length, "");
    output(socket, before);
    await vi.waitFor(() => expect(socket.sent).toContain(ack(before.length)));
    expect(session.pastesBracketed()).toBe(true);

    const partialEscape = "\x1b[3";
    const cursor = before.length + partialEscape.length;
    output(socket, partialEscape);
    expect(socket.sent).not.toContain(ack(cursor));
    expect(session.reconnect(resolve)).toBe(true);
    expect(FakeWebSocket.instances).toHaveLength(1);
    socket.emit("close", { code: 1006, reason: "late" });
    expect(states.at(-1)).toEqual({ kind: "connected" });
    await vi.waitFor(() => expect(FakeWebSocket.instances).toHaveLength(2));
    const resumed = FakeWebSocket.instances[1]!;
    expect(Object.fromEntries(new URL(resumed.url).searchParams)).toEqual({
      route: "relay",
      conpty_replay: "2",
      replay_epoch: epoch,
      since_offset: String(cursor),
    });
    resumed.open(false);
    const missed = "1mafter\x1b[?2004l";
    const through = cursor + missed.length;
    meta(resumed, cursor, through, null);
    expect(resizes(resumed)).toHaveLength(0);
    expect(session.pastesBracketed()).toBe(true);
    expect(session.paste("one\ntwo", false)).toBe(false);
    expect(states).toHaveLength(1);
    output(resumed, missed);
    await vi.waitFor(() => expect(resumed.sent).toContain(ack(through)));
    expect(session.bufferText()).toBe("before\nafter");
    expect(term.buffer.active.getLine(1)?.getCell(0)?.getFgColor()).toBe(1);
    expect(session.canPaste()).toBe(true);
    expect(session.pastesBracketed()).toBe(false);
    expect(resizes(resumed)).toHaveLength(1);
    expect(states).toHaveLength(2);

    output(resumed, [0xe4]);
    await vi.waitFor(() => expect(resumed.sent).toContain(ack(through + 1)));
    meta(resumed, 100, 105, "");
    output(resumed, [0xbd, 0xa0, 0x6e, 0x65, 0x77]);
    await vi.waitFor(() => expect(resumed.sent).toContain(ack(105)));
    expect(session.bufferText()).toBe("new");

    expect(session.reconnect(resolve)).toBe(true);
    await vi.waitFor(() => expect(FakeWebSocket.instances).toHaveLength(3));
    const legacy = FakeWebSocket.instances[2]!;
    legacy.open(false);
    expect(session.canPaste()).toBe(false);
    output(legacy, "full legacy history");
    await vi.waitFor(() => expect(session.canPaste()).toBe(true));
    expect(session.bufferText()).toBe("full legacy history");
    expect(
      legacy.sent.some((data) => typeof data === "string" && data.includes("output_ack")),
    ).toBe(false);
    session.dispose();
  });

  it("requests paste without Enter for armed and recorded Cmd+V", () => {
    const clipboard = vi.fn();
    const { session, socket } = makeSession(
      undefined,
      undefined,
      true,
      undefined,
      true,
      false,
      clipboard,
    );
    socket.open();
    socket.sent.length = 0;
    const term = (session as unknown as { term: Terminal }).term;
    session.setStickyModifiers({ ctrl: "off", alt: "off", shift: "off", cmd: "once" });
    term.input("v", true);
    session.sendBarChord({ code: "KeyV", modifiers: ["meta"] });
    expect(clipboard.mock.calls).toEqual(
      Array.from({ length: 2 }, () => ["paste", { enter: false }]),
    );
    expect(socket.sent).toEqual([]);
    session.dispose();
  });

  it("updates attached terminals on save and sends a remapped chord only on keydown", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("Linux x86_64");
    const { session, socket, container } = makeSession();
    try {
      socket.open();
      socket.sent.length = 0;
      const textarea = container.querySelector("textarea")!;
      expect(
        writeTerminalKeyboardPreferences({
          v: 1,
          modifierMap: { linux: { ctrl: "ctrl", alt: "ctrl", meta: "cmd" } },
        }),
      ).toBe("saved");
      const dispatch = (type: string, init: KeyboardEventInit) => {
        const event = new KeyboardEvent(type, { bubbles: true, cancelable: true, ...init });
        textarea.dispatchEvent(event);
        return event;
      };
      expect(dispatch("keydown", { key: "b", code: "KeyB", altKey: true }).defaultPrevented).toBe(
        true,
      );
      dispatch("keypress", { key: "b", code: "KeyB", charCode: 98 });
      dispatch("keyup", { key: "b", code: "KeyB" });
      expect(socket.sent).toEqual([new TextEncoder().encode("\x02")]);
    } finally {
      session.dispose();
      container.remove();
      localStorage.removeItem(MOBILE_ASSISTANT_STORAGE_KEY);
    }
  });

  it("routes swapped terminal Cmd+B before app hotkeys and leaves the same chord alone elsewhere", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
    const controller = new AbortController();
    const { session, socket, container } = makeSession();
    const outside = document.createElement("textarea");
    document.body.appendChild(outside);
    try {
      socket.open();
      socket.sent.length = 0;
      expect(
        writeTerminalKeyboardPreferences({
          v: 1,
          modifierMap: { macos: { ctrl: "ctrl", alt: "cmd", meta: "alt" } },
        }),
      ).toBe("saved");
      installTerminalHardwareInput(controller.signal);
      const appShortcut = vi.fn((event: KeyboardEvent) => event.stopPropagation());
      window.addEventListener("keydown", appShortcut, { capture: true, signal: controller.signal });
      const cmdB = () =>
        new KeyboardEvent("keydown", {
          key: "b",
          code: "KeyB",
          metaKey: true,
          bubbles: true,
          cancelable: true,
        });
      const terminalEvent = cmdB();
      container.querySelector("textarea")!.dispatchEvent(terminalEvent);
      expect(terminalEvent.defaultPrevented).toBe(true);
      expect(socket.sent).toEqual([new TextEncoder().encode("\x1bb")]);
      expect(appShortcut).not.toHaveBeenCalled();

      outside.dispatchEvent(cmdB());
      expect(appShortcut).toHaveBeenCalledOnce();
      expect(socket.sent).toHaveLength(1);
    } finally {
      controller.abort();
      session.dispose();
      container.remove();
      outside.remove();
      localStorage.removeItem(MOBILE_ASSISTANT_STORAGE_KEY);
    }
  });

  it("uses the S5 clipboard callback for remapped Alt+C and Alt+V", () => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
    const clipboard = vi.fn();
    const { session, socket, container } = makeSession(
      undefined,
      undefined,
      true,
      undefined,
      true,
      false,
      clipboard,
    );
    try {
      socket.open();
      socket.sent.length = 0;
      vi.spyOn(session, "selectedText").mockReturnValue("selected text");
      const textarea = container.querySelector("textarea")!;
      for (const [key, code, keyCode] of [
        ["c", "KeyC", 67],
        ["v", "KeyV", 86],
      ] as const) {
        const event = new KeyboardEvent("keydown", {
          key,
          code,
          keyCode,
          altKey: true,
          bubbles: true,
          cancelable: true,
        });
        expect(textarea.dispatchEvent(event)).toBe(false);
      }
      expect(clipboard.mock.calls).toEqual([
        ["copy", { enter: false }],
        ["paste", { enter: false }],
      ]);
      expect(socket.sent).toEqual([]);
    } finally {
      session.dispose();
      container.remove();
    }
  });

  it.each([undefined, "never", "always"] as const)(
    "routes Mac Cmd+V with paste box preference %s and still accepts a native paste event",
    (mode) => {
      vi.spyOn(navigator, "platform", "get").mockReturnValue("MacIntel");
      const clipboard = vi.fn();
      const { session, socket, container } = makeSession(
        undefined,
        undefined,
        true,
        undefined,
        true,
        false,
        clipboard,
      );
      try {
        socket.open();
        socket.sent.length = 0;
        if (mode) {
          expect(writeTerminalKeyboardPreferences({ v: 1, pasteBoxMode: { macos: mode } })).toBe(
            "saved",
          );
        }
        const input = container.querySelector("textarea")!;
        const key = new KeyboardEvent("keydown", {
          key: "v",
          code: "KeyV",
          keyCode: 86,
          metaKey: true,
          bubbles: true,
          cancelable: true,
        });
        expect(input.dispatchEvent(key)).toBe(mode !== "always");
        if (mode === "always") {
          expect(clipboard).toHaveBeenCalledExactlyOnceWith("paste", { enter: false });
        } else {
          expect(clipboard).not.toHaveBeenCalled();
        }
        clipboard.mockClear();

        const getData = vi.fn(() => "native\r\ntext");
        const paste = new Event("paste", { bubbles: true, cancelable: true });
        Object.defineProperty(paste, "clipboardData", { value: { getData } });
        input.dispatchEvent(paste);

        expect(getData).toHaveBeenCalledExactlyOnceWith("text/plain");
        expect(clipboard).toHaveBeenCalledExactlyOnceWith(
          "paste",
          { enter: false },
          "native\r\ntext",
        );
        expect(socket.sent).toEqual([]);
      } finally {
        session.dispose();
        container.remove();
        localStorage.removeItem(MOBILE_ASSISTANT_STORAGE_KEY);
      }
    },
  );

  it("uses xterm bracketed paste without appending Enter to the lines", async () => {
    const { session, socket } = makeSession();
    socket.open();
    const term = (session as unknown as { term: Terminal }).term;
    await new Promise<void>((resolve) => {
      term.write("\x1b[?2004h", resolve);
    });
    socket.sent.length = 0;
    session.setStickyModifiers({ ctrl: "once", alt: "off", shift: "off" });
    expect(session.paste("a\nb", false)).toBe(true);
    expect(socket.sent).toEqual([new TextEncoder().encode("\x1b[200~a\rb\x1b[201~")]);
    session.dispose();
  });

  it("rejoins wrapped buffer rows into logical lines", async () => {
    const { session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    term.resize(6, 6);
    await new Promise<void>((resolve) => {
      term.write("first\r\nlong wrapped\r\nlast\r\n", resolve);
    });
    expect(session.bufferText()).toBe("first\nlong wrapped\nlast");
    session.dispose();
  });

  it("matches host replies on their own socket, refuses old hosts, and times out", async () => {
    vi.useFakeTimers();
    const first = makeSession();
    const second = makeSession();
    const signal = new AbortController().signal;
    const message = (socket: FakeWebSocket, frame: Record<string, unknown>) =>
      socket.emit("message", { data: JSON.stringify(frame) });
    try {
      for (const { socket } of [first, second]) socket.open();
      await expect(first.session.readHostClipboard(signal)).resolves.toEqual({
        error: "The host needs a newer version",
      });
      for (const { socket } of [first, second])
        message(socket, { type: "capabilities", hostClipboard: 1 });
      const firstRead = first.session.readHostClipboard(signal);
      const secondRead = second.session.readHostClipboard(signal);
      const firstRequest = JSON.parse(first.socket.sent.at(-1) as string);
      const secondRequest = JSON.parse(second.socket.sent.at(-1) as string);
      expect(firstRequest.type).toBe("host-clipboard-read");
      message(second.socket, {
        type: "host-clipboard",
        id: firstRequest.id,
        ok: true,
        text: "wrong",
      });
      message(first.socket, { type: "host-clipboard", id: firstRequest.id, ok: true, text: "pwd" });
      message(second.socket, {
        type: "host-clipboard",
        id: secondRequest.id,
        ok: true,
        text: "date",
      });
      await expect(firstRead).resolves.toEqual({ text: "pwd" });
      await expect(secondRead).resolves.toEqual({ text: "date" });
      const unanswered = second.session.readHostClipboard(signal);
      await vi.advanceTimersByTimeAsync(5000);
      await expect(unanswered).resolves.toEqual({ error: "The host did not answer" });
    } finally {
      first.session.dispose();
      second.session.dispose();
      vi.useRealTimers();
    }
  });

  function testTouch(identifier: number, clientX: number, clientY: number): Touch {
    return { identifier, clientX, clientY } as Touch;
  }

  it.each([0, 19045, 26300])("sets ConPTY build %s before consuming output", (build) => {
    const onActivity = vi.fn();
    const { socket, session } = makeSession(onActivity);
    const term = (session as unknown as { term: Terminal }).term;
    const observed: unknown[] = [];
    vi.spyOn(term, "write").mockImplementation(() => observed.push(term.options.windowsPty));
    socket.emit("message", {
      data: JSON.stringify({ type: "pty_info", windows_pty: { backend: "conpty", build } }),
    });
    expect(onActivity).not.toHaveBeenCalled();
    socket.emit("message", { data: new ArrayBuffer(1) });
    expect(observed).toEqual([{ backend: "conpty", buildNumber: build }]);
    session.dispose();
  });

  it("keeps xterm defaults for POSIX, unknown and malformed control frames", () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const initial = term.options.windowsPty;
    for (const data of [
      "not json",
      "null",
      "{}",
      '{"type":"future-frame"}',
      ...[
        null,
        {},
        { backend: "future", build: 26300 },
        { backend: "conpty", build: "26300" },
        { backend: "conpty", build: -1 },
        { backend: "conpty", build: 1.5 },
      ].map((windows_pty) => JSON.stringify({ type: "pty_info", windows_pty })),
    ]) {
      expect(() => socket.emit("message", { data })).not.toThrow();
    }
    expect(term.options.windowsPty).toEqual(initial);
    session.dispose();
  });

  it.each([false, true])(
    "uses the visual IME caret only for ConPTY (metadata: %s)",
    async (conpty) => {
      const { socket, session, container } = makeSession();
      const term = (session as unknown as { term: Terminal }).term;
      try {
        if (conpty)
          socket.emit("message", {
            data: JSON.stringify({
              type: "pty_info",
              windows_pty: { backend: "conpty", build: 26300 },
            }),
          });
        const screen = container.querySelector<HTMLElement>(".xterm-screen")!;
        vi.spyOn(screen, "getBoundingClientRect").mockReturnValue({
          width: 800,
          height: 480,
        } as DOMRect);
        await new Promise<void>((resolve) => {
          term.write("\x1b[2;3H\x1b[7m \x1b[27m\x1b[2;80H", resolve);
        });
        const textarea = container.querySelector<HTMLTextAreaElement>(".xterm-helper-textarea")!;
        const preedit = container.querySelector<HTMLElement>(".composition-view")!;
        textarea.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true }));
        if (conpty) {
          expect(textarea.style.left).toBe("20px");
          expect(textarea.style.top).toBe("20px");
          expect(preedit.style.left).toBe("20px");
          expect(textarea.style.getPropertyPriority("left")).toBe("important");
          textarea.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true }));
          expect(textarea.style.getPropertyPriority("left")).toBe("");
        } else {
          expect(textarea.style.getPropertyPriority("left")).toBe("");
          expect(preedit.style.getPropertyPriority("left")).toBe("");
        }
      } finally {
        session.dispose();
      }
    },
  );

  function testTouchList(touches: Touch[]): TouchList {
    const list = {
      length: touches.length,
      item: (index: number) => touches[index] ?? null,
    } as TouchList & Record<number, Touch>;
    touches.forEach((touch, index) => {
      list[index] = touch;
    });
    return list;
  }

  function dispatchTouch(
    target: Element,
    type: "touchstart" | "touchmove" | "touchend" | "touchcancel",
    touches: Touch[],
    changedTouches = touches,
  ): Event {
    const event = new Event(type, { bubbles: true, cancelable: true });
    Object.defineProperties(event, {
      touches: { value: testTouchList(touches) },
      changedTouches: { value: testTouchList(changedTouches) },
    });
    target.dispatchEvent(event);
    return event;
  }

  it("reports 'connected' and sends an initial resize on socket open", () => {
    // WHY: the open handler must push a resize frame before the user sees the
    // default 80x24, then surface kind:"connected" to React. readyState is
    // OPEN by the time sendResize runs, so a JSON resize control frame is sent.
    // The container says the same size in cells, for layouts that measure in cells.
    const { states, container, socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const resizes = () =>
      socket.sent
        .filter((m): m is string => typeof m === "string" && m.includes('"type":"resize"'))
        .map((m) => JSON.parse(m) as { cols: number; rows: number });
    const saidSize = () => ({
      cols: Number(container.dataset.terminalCols),
      rows: Number(container.dataset.terminalRows),
    });
    expect(container.dataset.terminalCols).toBeUndefined();

    socket.open();

    expect(states.at(-1)).toEqual({ kind: "connected" });
    expect(resizes()).toHaveLength(1);
    // Both carry xterm's own fitted size, not just the same size as each other.
    expect(resizes()[0]).toMatchObject({ cols: term.cols, rows: term.rows });
    expect(saidSize()).toEqual({ cols: term.cols, rows: term.rows });
    expect(container.dataset.terminalFitReserveWidth).toBe(String(terminalFitReserveWidth(term)));

    // A later refit to another size sends it and says it on the container too.
    (session as unknown as { fit: { fit: () => void } }).fit.fit = () => term.resize(97, 31);
    FakeResizeObserver.instances[0]!.cb();
    expect(resizes().at(-1)).toMatchObject({ cols: 97, rows: 31 });
    expect(saidSize()).toEqual({ cols: 97, rows: 31 });
    session.dispose();
  });

  it.each([
    [
      "its socket closes",
      (socket: FakeWebSocket) => socket.emit("close", { code: 1006, reason: "" }),
    ],
    ["it's disposed", (_socket: FakeWebSocket, session: TerminalSession) => session.dispose()],
  ])("stops saying a fitted size once %s", (_case, end) => {
    const { container, socket, session } = makeSession();
    socket.open();
    expect(container.dataset.terminalCols).toBeDefined();

    end(socket, session);

    expect(container.dataset.terminalCols).toBeUndefined();
    expect(container.dataset.terminalRows).toBeUndefined();
    expect(container.dataset.terminalFitReserveWidth).toBeUndefined();
    session.dispose();
  });

  it("sends mobile soft keys through xterm's onData websocket path", () => {
    const onInput = vi.fn();
    const { socket, session } = makeSession(undefined, onInput);
    socket.open();
    socket.sent = [];

    session.sendSoftKey("arrowUp");

    expect(onInput).toHaveBeenCalledOnce();
    expect(socket.sent).toHaveLength(1);
    expect(new TextDecoder().decode(socket.sent[0] as Uint8Array)).toBe("\u001b[A");
    session.dispose();
  });

  it("can send soft keys without focusing and tracks focus/blur state", () => {
    const { socket, session } = makeSession(undefined, undefined, true, undefined, false);
    const term = (session as unknown as { term: Terminal }).term;
    const focusSpy = vi.spyOn(term, "focus");
    socket.open();
    socket.sent = [];

    expect(session.isFocused()).toBe(false);
    session.sendSoftKey("home", undefined, { focus: false });
    expect(focusSpy).not.toHaveBeenCalled();
    expect(session.isFocused()).toBe(false);
    expect(new TextDecoder().decode(socket.sent[0] as Uint8Array)).toBe("\u001b[H");

    session.focus();
    expect(session.isFocused()).toBe(true);
    session.blur();
    expect(session.isFocused()).toBe(false);
    session.dispose();
  });

  it("applies one-shot and locked modifiers to keyboard input, notifying the row on consumption", () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    socket.open();
    socket.sent = [];
    const consumed = vi.fn();
    const unsubscribe = session.onStickyConsumed(consumed);

    session.setStickyModifiers({ ctrl: "once", alt: "off", shift: "off" });
    term.input("r", true);
    term.input("c", true);
    expect(consumed).toHaveBeenCalledWith({ ctrl: "off", alt: "off", shift: "off" });
    session.setStickyModifiers({ ctrl: "locked", alt: "once", shift: "off" });
    term.input("c", true);
    term.input("d", true);
    expect(consumed).toHaveBeenLastCalledWith({ ctrl: "locked", alt: "off", shift: "off" });
    session.setStickyModifiers({ ctrl: "off", alt: "off", shift: "off" });
    term.input("x", true);

    expect(socket.sent.map((frame) => new TextDecoder().decode(frame as Uint8Array))).toEqual([
      "\x12",
      "c",
      "\x1b\x03",
      "\x04",
      "x",
    ]);
    unsubscribe();
    session.dispose();
  });

  it.each([false, true])(
    "sends one CR frame for a Send key containing only Enter (autoEnter: %s)",
    (autoEnter) => {
      const { socket, session } = makeSession();
      socket.open();
      socket.sent = [];

      session.sendBarSequence("\\r", autoEnter);

      expect(socket.sent.map((frame) => Array.from(frame as Uint8Array))).toEqual([[0x0d]]);
      session.dispose();
    },
  );

  it("sends Escape and CR from the phone keyboard with Ctrl and Alt armed, then releases both", () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    socket.open();
    socket.sent = [];
    session.setStickyModifiers({ ctrl: "once", alt: "once", shift: "off" });

    term.input("\r", true);

    expect(socket.sent.map((frame) => Array.from(frame as Uint8Array))).toEqual([[0x1b, 0x0d]]);
    expect(session.getStickyModifiers()).toEqual({ ctrl: "off", alt: "off", shift: "off" });
    session.dispose();
  });

  it("keeps legacy text literal and gives a Cmd chord the same bytes as an armed Cmd", () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    socket.open();
    socket.sent = [];
    session.setStickyModifiers({ ctrl: "once", alt: "off", shift: "off" });
    for (const text of ["^C", String.raw`echo a\nb`, "\x03\r", "ls"]) {
      session.sendSoftKey("enter", text, { focus: false });
    }
    expect(session.getStickyModifiers().ctrl).toBe("once");
    term.input("c", true);
    session.setStickyModifiers({ ctrl: "off", alt: "off", shift: "off", cmd: "once" });
    session.sendSoftKey("arrowLeft", undefined, {
      focus: false,
      chord: { code: "ArrowLeft", modifiers: [] },
    });
    session.sendBarChord({ code: "ArrowLeft", modifiers: ["meta"] });
    session.sendBarChord({ code: "KeyV", modifiers: ["meta"] });
    expect(socket.sent.map((frame) => new TextDecoder().decode(frame as Uint8Array))).toEqual([
      "^C",
      String.raw`echo a\nb`,
      "\x03\r",
      "ls",
      "\x03",
      "\x01",
      "\x01",
    ]);
    session.dispose();
  });

  it("preserves escape sequences and DEL, but clears a one-shot on committed Chinese or pasted text", () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    socket.open();
    socket.sent = [];
    const consumed = vi.fn();
    session.onStickyConsumed(consumed);
    session.setStickyModifiers({ ctrl: "once", alt: "off", shift: "off" });
    consumed.mockClear();
    term.input("\x7f", true);
    term.input("\x1b[A", true);
    expect(consumed).not.toHaveBeenCalled();
    term.input("中文", true);
    expect(consumed).toHaveBeenCalledExactlyOnceWith({ ctrl: "off", alt: "off", shift: "off" });
    term.input("r", true);
    session.setStickyModifiers({ ctrl: "once", alt: "once", shift: "off" });
    term.input("paste", true);
    term.input("c", true);
    expect(socket.sent.map((frame) => new TextDecoder().decode(frame as Uint8Array))).toEqual([
      "\x7f",
      "\x1b[A",
      "中文",
      "r",
      "paste",
      "c",
    ]);
    session.dispose();
  });

  it("sends sticky Ctrl then Up as one modified arrow frame and consumes Ctrl", () => {
    const { socket, session } = makeSession();
    socket.open();
    socket.sent = [];
    session.setStickyModifiers({ ctrl: "once", alt: "off", shift: "off" });
    session.sendSoftKey("arrowUp", undefined, {
      focus: false,
      chord: { code: "ArrowUp", modifiers: [] },
    });
    expect(socket.sent.map((frame) => new TextDecoder().decode(frame as Uint8Array))).toEqual([
      "\x1b[1;5A",
    ]);
    expect(session.getStickyModifiers()).toEqual({ ctrl: "off", alt: "off", shift: "off" });
    session.dispose();
  });

  it("encodes row chords once and retains one-shots on unsupported chords", () => {
    const { socket, session } = makeSession();
    socket.open();
    socket.sent = [];
    session.setStickyModifiers({ ctrl: "once", alt: "off", shift: "off" });
    session.sendSoftKey("arrowLeft", undefined, {
      focus: false,
      chord: { code: "ArrowLeft", modifiers: [] },
    });
    session.setStickyModifiers({ ctrl: "off", alt: "once", shift: "off" });
    session.sendSoftKey("enter", "\x03", {
      focus: false,
      chord: { code: "KeyC", modifiers: ["control"] },
    });
    session.setStickyModifiers({ ctrl: "once", alt: "off", shift: "off" });
    session.sendSoftKey("tab", undefined, {
      focus: false,
      chord: { code: "Tab", modifiers: [] },
    });
    session.sendSoftKey("enter", "r");
    expect(socket.sent.map((frame) => new TextDecoder().decode(frame as Uint8Array))).toEqual([
      "\x1b[1;5D",
      "\x1b\x03",
      "r",
    ]);
    session.dispose();
  });

  it("sends nothing for unsupported Alt+Tab and retains Alt for the next input", () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    socket.open();
    socket.sent = [];
    session.setStickyModifiers({ ctrl: "off", alt: "once", shift: "off" });
    session.sendSoftKey("tab", undefined, {
      focus: false,
      chord: { code: "Tab", modifiers: [] },
    });
    expect(socket.sent).toEqual([]);
    expect(session.getStickyModifiers()).toEqual({ ctrl: "off", alt: "once", shift: "off" });
    term.input("p", true);
    expect(socket.sent.map((frame) => new TextDecoder().decode(frame as Uint8Array))).toEqual([
      "\x1bp",
    ]);
    session.dispose();
  });

  it("passes explicit text unchanged while retaining the modifier for the next keyboard input", () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    socket.open();
    socket.sent = [];
    session.setStickyModifiers({ ctrl: "once", alt: "off", shift: "off" });
    session.sendSoftKey("enter", "q", { focus: false });
    term.input("r", true);
    expect(socket.sent.map((frame) => new TextDecoder().decode(frame as Uint8Array))).toEqual([
      "q",
      "\x12",
    ]);
    session.dispose();
  });

  it("enables OSC 8 file links while keeping activation in the app handler", () => {
    const { session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;

    expect(term.options.linkHandler?.allowNonHttpProtocols).toBe(true);
    expect(term.options.linkHandler?.activate).toBeTypeOf("function");
    session.dispose();
  });

  describe("pasteCommand", () => {
    function inputFrames(socket: FakeWebSocket) {
      return socket.sent.flatMap((frame) =>
        typeof frame === "string" ? [] : [new TextDecoder().decode(frame)],
      );
    }

    it("pastes one line without Enter and refuses a disconnected socket", () => {
      const { socket, session } = makeSession();
      const onResult = vi.fn();
      session.pasteCommand("pwd", onResult);
      expect(onResult).toHaveBeenCalledExactlyOnceWith(
        "The shell is not connected. Nothing was sent.",
      );
      expect(inputFrames(socket)).toEqual([]);
      onResult.mockClear();
      socket.open();
      const cancel = session.pasteCommand("printf 'hello λ'\n", onResult);
      expect(inputFrames(socket)).toEqual(["printf 'hello λ'"]);
      expect(onResult).toHaveBeenCalledExactlyOnceWith(null);
      cancel();
      socket.close();
      session.pasteCommand("pwd", onResult);
      expect(inputFrames(socket)).toHaveLength(1);
      session.dispose();
    });

    it.each(["printf hello\npwd\n", "printf hello\r\npwd\r\n", "printf\t'hello'\n"])(
      "waits for bracketed paste and sends %j once without Enter",
      async (command) => {
        const { socket, session } = makeSession();
        const term = (session as unknown as { term: Terminal }).term;
        const onResult = vi.fn();
        socket.open();
        session.pasteCommand(command, onResult);
        expect(inputFrames(socket)).toEqual([]);
        expect(onResult).not.toHaveBeenCalled();
        await new Promise<void>((resolve) => {
          term.write("\x1b[?2004h", resolve);
        });
        const pasted = command.replace(/\r\n/g, "\n").replace(/\n$/, "").replaceAll("\n", "\r");
        expect(inputFrames(socket)).toEqual([`\x1b[200~${pasted}\x1b[201~`]);
        expect(onResult).toHaveBeenCalledExactlyOnceWith(null);
        await new Promise<void>((resolve) => {
          term.write("\x1b[?2004l\x1b[?2004h", resolve);
        });
        expect(inputFrames(socket)).toHaveLength(1);
        expect(onResult).toHaveBeenCalledOnce();
        session.dispose();
      },
    );

    it.each(["timeout", "cancel", "dispose"])(
      "cleans up pending input after %s without sending or replaying",
      async (outcome) => {
        vi.useFakeTimers();
        const { socket, session } = makeSession();
        const term = (session as unknown as { term: Terminal }).term;
        const onResult = vi.fn();
        try {
          socket.open();
          const cancel = session.pasteCommand("printf hello\npwd", onResult);
          if (outcome === "cancel") cancel();
          if (outcome === "dispose") session.dispose();
          await vi.advanceTimersByTimeAsync(4999);
          expect(onResult).not.toHaveBeenCalled();
          await vi.advanceTimersByTimeAsync(1);
          if (outcome === "timeout")
            expect(onResult).toHaveBeenCalledExactlyOnceWith(
              "The shell is not ready to safely paste this command. Nothing was sent.",
            );
          else expect(onResult).not.toHaveBeenCalled();
          if (outcome !== "dispose") {
            term.write("\x1b[?2004h");
            await vi.advanceTimersByTimeAsync(20);
          }
          expect(inputFrames(socket)).toEqual([]);
          expect(onResult).toHaveBeenCalledTimes(outcome === "timeout" ? 1 : 0);
        } finally {
          session.dispose();
          vi.useRealTimers();
        }
      },
    );

    it.each(["echo \x1b[201~\npwd", "pwd\r", "echo \x7f", "echo \x85"])(
      "rejects control characters in %j without sending",
      (command) => {
        const { socket, session } = makeSession();
        const onResult = vi.fn();
        socket.open();
        session.pasteCommand(command, onResult)();
        expect(onResult).toHaveBeenCalledExactlyOnceWith(
          "This command contains terminal control characters.",
        );
        expect(inputFrames(socket)).toEqual([]);
        session.dispose();
      },
    );
  });

  it("grabs keyboard focus on open when focusOnConnect is set", () => {
    // WHY: a foreground surface should claim the keyboard as it comes up.
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const focusSpy = vi.spyOn(term, "focus");

    socket.open();

    expect(focusSpy).toHaveBeenCalled();
    session.dispose();
  });

  it.each([false, true])(
    "updates cached Codex input and scrollback in both theme directions (starts dark: %s)",
    async (startsDark) => {
      const { socket, session } = makeSession(undefined, undefined, true, undefined, true, true);
      const term = (session as unknown as { term: Terminal }).term;
      session.setTheme(startsDark);
      socket.open();
      const bytes = new TextEncoder().encode(
        "\x1b[48;2;244;244;244mhistory\x1b[0m\r\n" +
          "output\r\n".repeat(30) +
          "\x1b[48;2;30;30;30munsent input\x1b[0m",
      );
      const data = new ArrayBuffer(bytes.length);
      new Uint8Array(data).set(bytes);
      socket.emit("message", { data });
      await new Promise<void>((resolve) => {
        term.write("", resolve);
      });
      const writes = vi.spyOn(term, "write");
      const frames = [...socket.sent];
      for (const isDark of [!startsDark, startsDark, !startsDark]) {
        session.setTheme(isDark);
        expect(term.options.theme?.extendedAnsi?.[239]).toBe(isDark ? "#2f3132" : "#f4f4f4");
        expect(term.buffer.active.getLine(0)?.getCell(0)?.isBgPalette()).toBe(true);
        expect(term.buffer.active.getLine(0)?.getCell(0)?.getBgColor()).toBe(255);
        expect(term.buffer.active.getLine(0)?.translateToString(true)).toBe("history");
        const input = term.buffer.active.getLine(
          term.buffer.active.baseY + term.buffer.active.cursorY,
        );
        expect(input?.translateToString(true)).toBe("unsent input");
        expect(input?.getCell(0)?.getBgColor()).toBe(255);
        expect(socket.sent).toEqual(frames);
        expect(socket.closed).toBe(false);
      }
      expect(writes).not.toHaveBeenCalled();
      expect(FakeWebSocket.instances).toHaveLength(1);
      session.dispose();
    },
  );

  it.each([
    {
      name: "light truecolor",
      startsDark: false,
      stripe: "48;2;244;244;244",
      selected: "48;2;224;224;224",
      stripeIndex: 255,
      selectedIndex: 254,
    },
    {
      name: "light 256-color",
      startsDark: false,
      stripe: "48;5;255",
      selected: "48;5;254",
      stripeIndex: 255,
      selectedIndex: 254,
    },
    {
      name: "dark truecolor",
      startsDark: true,
      stripe: "48;2;31;33;35",
      selected: "48;2;47;49;50",
      stripeIndex: 253,
      selectedIndex: 255,
    },
    {
      name: "dark 256-color",
      startsDark: true,
      stripe: "48;5;234",
      selected: "48;5;236",
      stripeIndex: 253,
      selectedIndex: 255,
    },
  ])("recolors cached $name picker rows without merging their shades", async (fixture) => {
    const { socket, session } = makeSession(undefined, undefined, true, undefined, true, true);
    const term = (session as unknown as { term: Terminal }).term;
    session.setTheme(fixture.startsDark);
    socket.open();
    const bytes = new TextEncoder().encode(
      `\x1b[${fixture.stripe}mother session\x1b[0m\r\n` +
        `\x1b[${fixture.selected}mselected session\x1b[0m`,
    );
    const data = new ArrayBuffer(bytes.length);
    new Uint8Array(data).set(bytes);
    socket.emit("message", { data });
    await new Promise<void>((resolve) => {
      term.write("", resolve);
    });
    const writes = vi.spyOn(term, "write");
    const frames = [...socket.sent];
    const expectedColors: Record<number, { light: string; dark: string }> = {
      253: { light: "#fafafa", dark: "#1f2123" },
      254: { light: "#e0e0e0", dark: "#464849" },
      255: { light: "#f4f4f4", dark: "#2f3132" },
    };
    for (const isDark of [fixture.startsDark, !fixture.startsDark, fixture.startsDark]) {
      session.setTheme(isDark);
      const stripe = term.buffer.active.getLine(0);
      const selected = term.buffer.active.getLine(1);
      expect(stripe?.translateToString(true)).toBe("other session");
      expect(selected?.translateToString(true)).toBe("selected session");
      expect(stripe?.getCell(0)?.isBgPalette()).toBe(true);
      expect(selected?.getCell(0)?.isBgPalette()).toBe(true);
      expect(stripe?.getCell(0)?.getBgColor()).toBe(fixture.stripeIndex);
      expect(selected?.getCell(0)?.getBgColor()).toBe(fixture.selectedIndex);
      const stripeColor = term.options.theme?.extendedAnsi?.[fixture.stripeIndex - 16];
      const selectedColor = term.options.theme?.extendedAnsi?.[fixture.selectedIndex - 16];
      expect(stripeColor).toBe(expectedColors[fixture.stripeIndex][isDark ? "dark" : "light"]);
      expect(selectedColor).toBe(expectedColors[fixture.selectedIndex][isDark ? "dark" : "light"]);
      expect(stripeColor).not.toBe(selectedColor);
    }
    expect(writes).not.toHaveBeenCalled();
    expect(socket.sent).toEqual(frames);
    expect(socket.closed).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(1);
    session.dispose();
  });

  it("leaves non-Codex terminal colors unchanged", async () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const bytes = new TextEncoder().encode("\x1b[48;2;244;244;244mtext");
    const data = new ArrayBuffer(bytes.length);
    new Uint8Array(data).set(bytes);
    socket.emit("message", { data });
    await new Promise<void>((resolve) => {
      term.write("", resolve);
    });
    session.setTheme(true);
    expect(term.buffer.active.getLine(0)?.getCell(0)?.isBgRGB()).toBe(true);
    expect(term.buffer.active.getLine(0)?.getCell(0)?.getBgColor()).toBe(0xf4f4f4);
    expect(term.options.theme?.extendedAnsi).toBeUndefined();
    session.dispose();
  });

  it("does not grab focus on open when focusOnConnect is false", () => {
    // WHY: the workspace-rail shell connects in the background on a session
    // switch — it must not yank focus off the chat composer.
    const { socket, session } = makeSession(undefined, undefined, true, undefined, false);
    const term = (session as unknown as { term: Terminal }).term;
    const focusSpy = vi.spyOn(term, "focus");

    socket.open();

    expect(focusSpy).not.toHaveBeenCalled();
    session.dispose();
  });

  it("turns a vertical finger drag into local xterm scrollback", () => {
    const { session, container } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const screen = {
      left: 0,
      top: 0,
      cellWidth: 8,
      cellHeight: 16,
      cols: 80,
      rows: 24,
    };
    vi.spyOn(
      session as unknown as { screenMetrics: () => WheelScreenMetrics | null },
      "screenMetrics",
    ).mockReturnValue(screen);
    const scrollSpy = vi.spyOn(term, "scrollLines");

    expect(term.element?.style.touchAction).toBe("pan-x pinch-zoom");
    dispatchTouch(container, "touchstart", [testTouch(1, 100, 100)]);
    const move = dispatchTouch(container, "touchmove", [testTouch(1, 102, 132)]);

    expect(move.defaultPrevented).toBe(true);
    expect(scrollSpy).toHaveBeenCalledWith(-2);
    session.dispose();
  });

  it("sends a tracked TUI finger drag through xterm's websocket input path", async () => {
    const onInput = vi.fn();
    const { session, container, socket } = makeSession(undefined, onInput);
    const term = (session as unknown as { term: Terminal }).term;
    vi.spyOn(
      session as unknown as { screenMetrics: () => WheelScreenMetrics | null },
      "screenMetrics",
    ).mockReturnValue({
      left: 0,
      top: 0,
      cellWidth: 8,
      cellHeight: 16,
      cols: 80,
      rows: 24,
    });
    await new Promise<void>((resolve) => {
      term.write("\x1b[?1002h\x1b[?1006h", resolve);
    });
    socket.open();
    socket.sent = [];

    dispatchTouch(container, "touchstart", [testTouch(4, 100, 100)]);
    const move = dispatchTouch(container, "touchmove", [testTouch(4, 100, 132)]);

    expect(move.defaultPrevented).toBe(true);
    expect(onInput).toHaveBeenCalledOnce();
    expect(socket.sent).toHaveLength(1);
    expect(new TextDecoder().decode(socket.sent[0] as Uint8Array)).toBe(
      "\x1b[<64;13;9M\x1b[<64;13;9M",
    );
    session.dispose();
  });

  it("leaves a horizontal finger drag unclaimed", () => {
    const { session, container } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    vi.spyOn(
      session as unknown as { screenMetrics: () => WheelScreenMetrics | null },
      "screenMetrics",
    ).mockReturnValue({
      left: 0,
      top: 0,
      cellWidth: 8,
      cellHeight: 16,
      cols: 80,
      rows: 24,
    });
    const scrollSpy = vi.spyOn(term, "scrollLines");

    dispatchTouch(container, "touchstart", [testTouch(2, 100, 100)]);
    const move = dispatchTouch(container, "touchmove", [testTouch(2, 132, 104)]);

    expect(move.defaultPrevented).toBe(false);
    expect(scrollSpy).not.toHaveBeenCalled();
    session.dispose();
  });

  async function touchSelectionSession(text: string) {
    const fixture = makeSession();
    const term = (fixture.session as unknown as { term: Terminal }).term;
    vi.spyOn(
      fixture.session as unknown as { screenMetrics: () => WheelScreenMetrics | null },
      "screenMetrics",
    ).mockImplementation(() => ({
      left: 0,
      top: 0,
      cellWidth: 8,
      cellHeight: 16,
      cols: term.cols,
      rows: term.rows,
    }));
    await new Promise<void>((resolve) => {
      term.write(text, resolve);
    });
    vi.useFakeTimers();
    const copy = vi.fn();
    const handles = vi.fn();
    fixture.session.setTouchSelection({ copy, handles });
    return { ...fixture, term, copy, handles };
  }

  it("selects a whole path after a jittered hold, switches drag direction, and copies on release", async () => {
    const { container, term, session, copy, handles } = await touchSelectionSession(
      "above\r\n/opt/work/omnigent/fork/wt\r\n中文路径 below",
    );
    try {
      expect(term.element?.style.touchAction).toBe("pinch-zoom");
      dispatchTouch(container, "touchstart", [testTouch(1, 20, 24)]);
      dispatchTouch(container, "touchmove", [testTouch(1, 26, 24)]);
      vi.advanceTimersByTime(499);
      expect(session.selectedText()).toBe("");
      vi.advanceTimersByTime(1);
      expect(session.selectedText()).toBe("/opt/work/omnigent/fork/wt");
      dispatchTouch(container, "touchmove", [testTouch(1, 4, 8)]);
      expect(session.selectedText()).toBe("above\n/opt/work/omnigent/fork/wt");
      dispatchTouch(container, "touchmove", [testTouch(1, 13, 40)]);
      expect(session.selectedText()).toBe("/opt/work/omnigent/fork/wt\n中");
      expect(copy).not.toHaveBeenCalled();
      expect(
        dispatchTouch(container, "touchend", [], [testTouch(1, 13, 40)]).defaultPrevented,
      ).toBe(true);
      expect(copy).toHaveBeenCalledExactlyOnceWith("/opt/work/omnigent/fork/wt\n中");
      expect(handles).toHaveBeenLastCalledWith({
        start: expect.any(Object),
        end: expect.any(Object),
      });

      dispatchTouch(container, "touchstart", [testTouch(2, 13, 40)]);
      vi.advanceTimersByTime(500);
      expect(session.selectedText()).toBe("中文路径");
      dispatchTouch(container, "touchend", [], [testTouch(2, 13, 40)]);
      session.setStickyModifiers({ ctrl: "once", alt: "off", shift: "off" });
      expect(session.selectedText()).toBe("中文路径");
      session.sendBarChord({ code: "KeyC", modifiers: [] });
      expect(session.selectedText()).toBe("");
      expect(handles).toHaveBeenLastCalledWith(null);
    } finally {
      session.dispose();
      vi.useRealTimers();
    }
  });

  it("leaves vertical swipes with scroll, drops horizontal swipes, and cancels on pinch or touchcancel", async () => {
    const { container, term, session, copy, handles } = await touchSelectionSession("example");
    try {
      const scroll = vi.spyOn(term, "scrollLines");
      const origin = testTouch(1, 20, 8);
      dispatchTouch(container, "touchstart", [origin]);
      dispatchTouch(container, "touchmove", [testTouch(1, 29, 8)]);
      vi.advanceTimersByTime(500);
      expect(scroll).not.toHaveBeenCalled();
      expect(session.selectedText()).toBe("");
      dispatchTouch(container, "touchend", [], [origin]);

      dispatchTouch(container, "touchstart", [origin]);
      dispatchTouch(container, "touchmove", [testTouch(1, 20, 48)]);
      vi.advanceTimersByTime(500);
      expect(scroll).toHaveBeenCalledWith(-2);
      expect(session.selectedText()).toBe("");
      dispatchTouch(container, "touchend", [], [origin]);

      dispatchTouch(container, "touchstart", [origin]);
      vi.advanceTimersByTime(500);
      dispatchTouch(document.body, "touchstart", [origin, testTouch(2, 80, 80)]);
      dispatchTouch(container, "touchend", [], [origin]);
      expect(session.selectedText()).toBe("");
      expect(handles).toHaveBeenLastCalledWith(null);

      dispatchTouch(container, "touchstart", [origin]);
      vi.advanceTimersByTime(500);
      dispatchTouch(container, "touchcancel", [], [origin]);
      expect(session.selectedText()).toBe("");
      expect(copy).not.toHaveBeenCalled();
    } finally {
      session.dispose();
      vi.useRealTimers();
    }
  });

  it.each([20, 160])("keeps xterm's tap-to-focus path after copying, at x=%d", async (x) => {
    const { container, term, session, copy } = await touchSelectionSession("example");
    try {
      const hold = testTouch(1, 20, 8);
      dispatchTouch(container, "touchstart", [hold]);
      vi.advanceTimersByTime(500);
      dispatchTouch(container, "touchend", [], [hold]);
      expect(copy).toHaveBeenCalledExactlyOnceWith("example");
      expect(session.selectedText()).toBe("example");
      expect(term.textarea).not.toHaveFocus();

      const tap = testTouch(2, x, 8);
      dispatchTouch(container, "touchstart", [tap]);
      expect(dispatchTouch(container, "touchend", [], [tap]).defaultPrevented).toBe(false);
      // jsdom does not synthesize compatibility mouse events after a touch.
      term.element!.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true }));
      expect(term.textarea).toHaveFocus();
      expect(session.selectedText()).toBe("");
      expect(copy).toHaveBeenCalledOnce();
    } finally {
      session.dispose();
      vi.useRealTimers();
    }
  });

  it("cancels pre-hold jitter on phone layouts while preserving tap focus and pinch", async () => {
    const { container, term, session, copy } = await touchSelectionSession("example");
    try {
      const first = testTouch(1, 20, 8);
      const jitter = testTouch(1, 26, 8);
      dispatchTouch(container, "touchstart", [first]);
      expect(dispatchTouch(container, "touchmove", [jitter]).defaultPrevented).toBe(true);
      expect(dispatchTouch(container, "touchend", [], [jitter]).defaultPrevented).toBe(false);
      expect(term.textarea).toHaveFocus();
      expect(session.selectedText()).toBe("");

      term.blur();
      dispatchTouch(container, "touchstart", [first]);
      dispatchTouch(container, "touchmove", [jitter]);
      const pinch = [jitter, testTouch(2, 80, 80)];
      expect(dispatchTouch(container, "touchstart", pinch).defaultPrevented).toBe(false);
      expect(dispatchTouch(container, "touchmove", pinch).defaultPrevented).toBe(false);
      vi.advanceTimersByTime(500);
      dispatchTouch(container, "touchend", [], pinch);
      expect(term.textarea).not.toHaveFocus();
      expect(copy).not.toHaveBeenCalled();

      session.setTouchSelection(null);
      dispatchTouch(container, "touchstart", [first]);
      expect(dispatchTouch(container, "touchmove", [jitter]).defaultPrevented).toBe(false);
    } finally {
      session.dispose();
      vi.useRealTimers();
    }
  });

  it("cancels edge scrolling and window listeners when just the dragged handle unmounts", async () => {
    const { container, term, session, copy, handles } = await touchSelectionSession("example");
    try {
      const scroll = vi.spyOn(term, "scrollLines");
      const hold = testTouch(1, 20, 8);
      dispatchTouch(container, "touchstart", [hold]);
      vi.advanceTimersByTime(500);
      dispatchTouch(container, "touchend", [], [hold]);
      copy.mockClear();

      const positions = handles.mock.lastCall?.[0];
      const onStart = session.startTouchSelectionHandle.bind(session);
      const view = render(createElement(TerminalSelectionHandles, { positions, onStart }));
      const end = view.getByTestId("terminal-selection-end");
      const finger = testTouch(2, positions.end.x, positions.end.y);
      dispatchTouch(end, "touchstart", [finger]);
      const edge = testTouch(2, finger.clientX, term.rows * 16 - 2);
      dispatchTouch(end, "touchmove", [edge]);
      vi.advanceTimersByTime(60);
      expect(scroll).toHaveBeenCalledExactlyOnceWith(1);

      view.rerender(
        createElement(TerminalSelectionHandles, {
          positions: { ...positions, end: null },
          onStart,
        }),
      );
      expect(end.isConnected).toBe(false);
      expect(container.isConnected).toBe(true);
      expect(handles).toHaveBeenLastCalledWith(null);
      expect(session.selectedText()).toBe("");
      expect(dispatchTouch(document.body, "touchmove", [edge]).defaultPrevented).toBe(false);
      dispatchTouch(document.body, "touchend", [], [edge]);
      vi.advanceTimersByTime(180);
      expect(scroll).toHaveBeenCalledTimes(1);
      expect(copy).not.toHaveBeenCalled();
      view.unmount();
    } finally {
      session.dispose();
      vi.useRealTimers();
    }
  });

  it("extends through the scrollback and removes handle drag listeners on cancel or dispose", async () => {
    const { container, term, session, copy, handles } = await touchSelectionSession(
      Array.from({ length: 44 }, (_, index) => `line-${index}`).join("\r\n"),
    );
    try {
      const scroll = vi.spyOn(term, "scrollLines");
      const hold = testTouch(1, 20, 56);
      dispatchTouch(container, "touchstart", [hold]);
      vi.advanceTimersByTime(500);
      dispatchTouch(container, "touchmove", [testTouch(1, 20, 4)]);
      vi.advanceTimersByTime(180);
      expect(scroll.mock.calls).toEqual([[-1], [-1], [-1]]);
      dispatchTouch(container, "touchend", [], [hold]);
      expect(copy).toHaveBeenCalledOnce();

      const end = handles.mock.lastCall?.[0].end;
      const handle = testTouch(2, end.x, end.y);
      session.startTouchSelectionHandle(
        "end",
        dispatchTouch(document.body, "touchstart", [handle]) as TouchEvent,
      );
      dispatchTouch(document.body, "touchmove", [testTouch(2, end.x, term.rows * 16 - 2)]);
      vi.advanceTimersByTime(120);
      expect(scroll.mock.calls.slice(-2)).toEqual([[1], [1]]);
      dispatchTouch(document.body, "touchend", [], [handle]);
      expect(copy).toHaveBeenCalledTimes(2);

      const start = handles.mock.lastCall?.[0].start;
      const startTouch = testTouch(3, start.x, start.y);
      session.startTouchSelectionHandle(
        "start",
        dispatchTouch(document.body, "touchstart", [startTouch]) as TouchEvent,
      );
      dispatchTouch(document.body, "touchcancel", [], [startTouch]);
      expect(handles).toHaveBeenLastCalledWith(null);
      expect(copy).toHaveBeenCalledTimes(2);

      dispatchTouch(container, "touchstart", [hold]);
      vi.advanceTimersByTime(500);
      const newEnd = handles.mock.lastCall?.[0].end;
      const lastTouch = testTouch(4, newEnd.x, newEnd.y);
      session.startTouchSelectionHandle(
        "end",
        dispatchTouch(document.body, "touchstart", [lastTouch]) as TouchEvent,
      );
      session.dispose();
      dispatchTouch(document.body, "touchend", [], [lastTouch]);
      expect(handles).toHaveBeenLastCalledWith(null);
      expect(copy).toHaveBeenCalledTimes(2);
    } finally {
      session.dispose();
      vi.useRealTimers();
    }
  });

  it("does not re-send a resize when the fitted size is unchanged", () => {
    // WHY: the WS-open handler and the ResizeObserver both drive sendResize on
    // mount, and jsdom's fit() yields a stable size, so without deduping the
    // control transport would receive a redundant refresh-client -C. Drive the
    // observer callback (the real re-fit path) after open and assert exactly
    // one resize frame total.
    const { socket, session } = makeSession();
    const observer = FakeResizeObserver.instances[0];

    socket.open(); // first (and only distinct) resize
    observer.cb(); // same size → must be deduped
    observer.cb();

    const resizeFrames = socket.sent.filter(
      (m) => typeof m === "string" && m.includes('"type":"resize"'),
    );
    expect(resizeFrames).toHaveLength(1);
    session.dispose();
  });

  it("does not send a resize while the container has no layout box", () => {
    // WHY: under a display:none ancestor the fit addon measures ~100px and reports a
    // few columns; forwarding that would shrink the shared tmux pane under a TUI
    // mid-boot. The send must wait until the surface is laid out, then send once.
    const { socket, session, container } = makeSession();
    const observer = FakeResizeObserver.instances[0];
    const fitSpy = vi.spyOn((session as unknown as { fit: { fit: () => void } }).fit, "fit");
    let laidOut = false;
    container.checkVisibility = () => laidOut;
    const resizeFrames = () =>
      socket.sent.filter((m) => typeof m === "string" && m.includes('"type":"resize"'));

    socket.open();
    observer.cb();
    expect(fitSpy).not.toHaveBeenCalled();
    expect(resizeFrames()).toHaveLength(0);

    laidOut = true;
    observer.cb();
    expect(fitSpy).toHaveBeenCalledTimes(1);
    expect(resizeFrames()).toHaveLength(1);
    session.dispose();
  });

  it("falls back to client rects when checkVisibility is unavailable", () => {
    // WHY: older WebKit lacks checkVisibility; a display:none container still has
    // no client rects there, so the hidden guard must keep working.
    const { socket, session, container } = makeSession();
    const observer = FakeResizeObserver.instances[0];
    (container as { checkVisibility?: unknown }).checkVisibility = undefined;
    let rects: DOMRect[] = [];
    container.getClientRects = () => rects as unknown as DOMRectList;
    const resizeFrames = () =>
      socket.sent.filter((m) => typeof m === "string" && m.includes('"type":"resize"'));

    socket.open();
    observer.cb();
    expect(resizeFrames()).toHaveLength(0);

    rects = [{ width: 800, height: 600 } as DOMRect];
    observer.cb();
    expect(resizeFrames()).toHaveLength(1);
    session.dispose();
  });

  it("keeps the cursor at the tmux grid floor during a narrower panel fit", async () => {
    // WHY: the bridge drops resizes under 20x5, so a visible container that fits
    // smaller would otherwise render a grid narrower than the pane it shows.
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const proposeDimensions = vi
      .spyOn(FitAddon.prototype, "proposeDimensions")
      .mockReturnValue({ cols: 16, rows: 5 });

    socket.open();
    socket.emit("message", { data: JSON.stringify({ type: "tmux-replies", queries: [] }) });

    expect([term.cols, term.rows]).toEqual([20, 5]);
    const frame = socket.sent
      .filter((m) => typeof m === "string" && m.includes('"type":"resize"'))
      .at(-1);
    expect(frame).toBe(JSON.stringify({ type: "resize", cols: 20, rows: 5 }));

    const bytes = new TextEncoder().encode("\x1b[5;19H");
    const data = new ArrayBuffer(bytes.length);
    new Uint8Array(data).set(bytes);
    socket.emit("message", { data });
    await new Promise<void>((resolve) => {
      term.write("", resolve);
    });
    expect(term.buffer.active.cursorX).toBe(18);

    proposeDimensions.mockReturnValue({ cols: 15, rows: 4 });
    FakeResizeObserver.instances[0].cb();

    expect([term.buffer.active.cursorX, term.buffer.active.cursorY]).toEqual([18, 4]);
    expect([term.cols, term.rows]).toEqual([20, 5]);
    expect(socket.sent.filter((message) => message === frame)).toHaveLength(1);
    session.dispose();
  });

  it("keeps a narrow ConPTY grid before and after receiving PTY info", () => {
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    const fit = (session as unknown as { fit: { fit: () => void } }).fit;
    let fittedCols = 18;
    vi.spyOn(fit, "fit").mockImplementation(() => term.resize(fittedCols, 4));

    socket.open();
    expect([term.cols, term.rows]).toEqual([18, 4]);
    socket.emit("message", {
      data: JSON.stringify({ type: "pty_info", windows_pty: { backend: "conpty", build: 26300 } }),
    });
    fittedCols = 17;
    FakeResizeObserver.instances[0].cb();

    expect([term.cols, term.rows]).toEqual([17, 4]);
    expect(
      socket.sent.filter((m) => typeof m === "string" && m.includes('"type":"resize"')),
    ).toEqual([18, 17].map((cols) => JSON.stringify({ type: "resize", cols, rows: 4 })));
    session.dispose();
  });

  it("surfaces close code + reason and error transitions", () => {
    // WHY: the closed variant carries the WS code so consumers can tell a
    // deliberate close from a transport drop; the error handler maps to
    // kind:"error".
    const { states, socket, session } = makeSession();

    socket.emit("close", { reason: "", code: 1006 });
    expect(states.at(-1)).toEqual({ kind: "closed", reason: "code 1006", code: 1006 });

    socket.emit("error", {});
    expect(states.at(-1)).toEqual({ kind: "error" });
    session.dispose();
  });

  it("scrolls the scrollback when a finger drags down over the terminal", () => {
    // WHY: xterm has no touch handling of its own, so on a phone the
    // scrollback used to be unreachable by touch — the view stayed pinned to
    // the live bottom. The session must translate a one-finger downward drag
    // into scrollLines and claim the gesture from the browser.
    const { session, container } = makeSession();
    // jsdom has no layout, so feed the grid geometry the handler measures.
    (session as unknown as { screenMetrics: () => WheelScreenMetrics }).screenMetrics = () => ({
      left: 0,
      top: 0,
      cellWidth: 8,
      cellHeight: 16,
      cols: 80,
      rows: 24,
    });
    const term = (session as unknown as { term: Terminal }).term;
    const scrollSpy = vi.spyOn(term, "scrollLines");

    const touchEvent = (type: string, points: { clientX: number; clientY: number }[]) => {
      // jsdom lacks a TouchEvent constructor; a plain Event with a touches
      // list exercises the same listener path.
      const ev = new Event(type, { bubbles: true, cancelable: true });
      Object.defineProperty(ev, "touches", { value: points });
      container.dispatchEvent(ev);
      return ev;
    };

    touchEvent("touchstart", [{ clientX: 100, clientY: 100 }]);
    // Finger moves down 64px (past the slop gate) over 16px cells = 4 lines
    // of older content, including the pre-slop travel.
    const move = touchEvent("touchmove", [{ clientX: 100, clientY: 164 }]);

    expect(scrollSpy).toHaveBeenCalledWith(-4);
    expect(move.defaultPrevented).toBe(true);

    // Lifting the finger resets the drag: a later move without a start is
    // ignored rather than jumping the view.
    touchEvent("touchend", []);
    scrollSpy.mockClear();
    touchEvent("touchmove", [{ clientX: 100, clientY: 300 }]);
    expect(scrollSpy).not.toHaveBeenCalled();

    // Sub-slop jitter (a tap or the start of a long-press) stays with the
    // browser: nothing scrolls and the default isn't prevented.
    touchEvent("touchstart", [{ clientX: 100, clientY: 100 }]);
    const jitter = touchEvent("touchmove", [{ clientX: 102, clientY: 103 }]);
    expect(scrollSpy).not.toHaveBeenCalled();
    expect(jitter.defaultPrevented).toBe(false);
    touchEvent("touchend", []);

    // A dominantly horizontal drag is abandoned to the browser — even when
    // the finger later moves vertically in the same gesture.
    touchEvent("touchstart", [{ clientX: 100, clientY: 100 }]);
    touchEvent("touchmove", [{ clientX: 160, clientY: 110 }]);
    touchEvent("touchmove", [{ clientX: 160, clientY: 200 }]);
    expect(scrollSpy).not.toHaveBeenCalled();
    session.dispose();
  });

  it("writes inbound binary frames through xterm's ordered queue and fires onActivity", () => {
    // WHY: ArrayBuffer message frames are raw pane bytes — they must reach the
    // terminal through xterm's ordered public write queue and trigger the
    // best-effort activity signal. Bypassing that queue can replay already-
    // parsed ANSI chunks and corrupt cursor state.
    vi.spyOn(performance, "now").mockReturnValue(10_000);
    const onActivity = vi.fn();
    const { socket, session } = makeSession(onActivity);
    const term = (session as unknown as { term: Terminal }).term;
    const writeSpy = vi.spyOn(term, "write");

    // Build the buffer from the global ArrayBuffer the source's
    // `instanceof ArrayBuffer` check sees — a TextEncoder's buffer comes from
    // Node's realm and fails that check under jsdom.
    const data = new ArrayBuffer(5);
    new Uint8Array(data).set([104, 101, 108, 108, 111]); // "hello"
    socket.emit("message", { data });
    expect(writeSpy).toHaveBeenCalledWith(expect.any(Uint8Array));
    expect(onActivity).toHaveBeenCalledTimes(1);

    socket.emit("message", { data: "text frame" });
    expect(onActivity).toHaveBeenCalledTimes(1); // unchanged — text ignored
    session.dispose();
  });

  it("does not trust raw pane OSC 52 clipboard writes", async () => {
    vi.spyOn(performance, "now").mockReturnValue(10_000);
    const onClipboardRequest = vi.fn();
    const { session } = makeSession(undefined, undefined, true, onClipboardRequest);
    (session as unknown as { lastUserInputAt: number }).lastUserInputAt = 9000;
    const term = (session as unknown as { term: Terminal }).term;

    await new Promise<void>((resolve) => {
      term.write(`\x1b]52;;${btoa("pane output")}\x07`, resolve);
    });

    expect(onClipboardRequest).not.toHaveBeenCalled();
    session.dispose();
  });

  it.each([true, false])(
    "routes browser selections through consent without a recent-input requirement (bridge enabled: %s)",
    (clipboardEnabled) => {
      const onClipboardRequest = vi.fn();
      const { container, session } = makeSession(
        undefined,
        undefined,
        clipboardEnabled,
        onClipboardRequest,
      );
      const term = (session as unknown as { term: Terminal }).term;
      vi.spyOn(term, "getSelection").mockReturnValue("selected text");
      const setData = vi.fn();
      const copy = new Event("copy", { bubbles: true, cancelable: true });
      Object.defineProperty(copy, "clipboardData", { value: { setData } });
      const textarea = container.querySelector("textarea")!;
      const bypassConsent = vi.fn();
      textarea.addEventListener("copy", bypassConsent);

      textarea.dispatchEvent(copy);

      expect(copy.defaultPrevented).toBe(true);
      expect(bypassConsent).not.toHaveBeenCalled();
      expect(setData).not.toHaveBeenCalled();
      expect(onClipboardRequest).toHaveBeenCalledWith("selected text", copy);
      session.dispose();
    },
  );

  it("does not copy a browser selection without a consent handler", () => {
    const { container, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    vi.spyOn(term, "getSelection").mockReturnValue("selected text");
    const setData = vi.fn();
    const copy = new Event("copy", { bubbles: true, cancelable: true });
    Object.defineProperty(copy, "clipboardData", { value: { setData } });

    container.querySelector("textarea")!.dispatchEvent(copy);

    expect(copy.defaultPrevented).toBe(true);
    expect(setData).not.toHaveBeenCalled();
    session.dispose();
  });

  it("leaves copying outside a terminal selection alone", () => {
    const onClipboardRequest = vi.fn();
    const { container, session } = makeSession(undefined, undefined, true, onClipboardRequest);
    const copy = new Event("copy", { bubbles: true, cancelable: true });

    container.dispatchEvent(copy);

    expect(copy.defaultPrevented).toBe(false);
    expect(onClipboardRequest).not.toHaveBeenCalled();
    session.dispose();
  });

  it("forwards validated clipboard frames only after recent input", () => {
    vi.spyOn(performance, "now").mockReturnValue(10_000);
    const onClipboardRequest = vi.fn();
    const { socket, session } = makeSession(undefined, undefined, true, onClipboardRequest);
    (session as unknown as { lastUserInputAt: number }).lastUserInputAt = 9000;
    const encoded = btoa("copied text");

    socket.emit("message", {
      data: JSON.stringify({ type: "clipboard-write", encoding: "base64", data: encoded }),
    });
    expect(onClipboardRequest).toHaveBeenCalledWith("copied text");

    (session as unknown as { lastUserInputAt: number }).lastUserInputAt = 1000;
    socket.emit("message", {
      data: JSON.stringify({ type: "clipboard-write", encoding: "base64", data: encoded }),
    });
    socket.emit("message", { data: '{"type":"unknown"}' });
    expect(onClipboardRequest).toHaveBeenCalledTimes(1);
    session.dispose();
  });

  it("does not forward clipboard frames when the surface is disabled", () => {
    vi.spyOn(performance, "now").mockReturnValue(10_000);
    const onClipboardRequest = vi.fn();
    const { socket, session } = makeSession(undefined, undefined, false, onClipboardRequest);
    (session as unknown as { lastUserInputAt: number }).lastUserInputAt = 9000;
    (session as unknown as { term: Terminal }).term.focus();

    socket.emit("message", {
      data: JSON.stringify({
        type: "clipboard-write",
        encoding: "base64",
        data: btoa("secret"),
      }),
    });
    expect(onClipboardRequest).not.toHaveBeenCalled();
    session.dispose();
  });

  it("stops answering the queries the runner lists as answered by tmux", async () => {
    // WHY: control mode forwards a pane's query after tmux has answered it, so
    // a second reply from here would reach the program as typed input.
    const { socket, session } = makeSession();
    const term = (session as unknown as { term: Terminal }).term;
    socket.open();
    const replies = () =>
      socket.sent.flatMap((frame) =>
        typeof frame === "string" ? [] : [new TextDecoder().decode(frame)],
      );
    const writePane = async (text: string) => {
      const bytes = new TextEncoder().encode(text);
      const data = new ArrayBuffer(bytes.length);
      new Uint8Array(data).set(bytes);
      socket.emit("message", { data });
      await new Promise<void>((resolve) => {
        term.write("", resolve);
      });
    };

    await writePane("\x1b[6n");
    expect(replies()).toEqual(["\x1b[1;1R"]);

    socket.emit("message", { data: JSON.stringify({ type: "tmux-replies", queries: ["dsr:6"] }) });
    await writePane("\x1b[6n\x1b[?6n");
    expect(replies()).toEqual(["\x1b[1;1R", "\x1b[?1;1R"]);
    session.dispose();
  });

  it("setTheme swaps the terminal theme without reconnecting", () => {
    // WHY: theme changes must not tear down the live WebSocket; the socket
    // stays the same instance after setTheme(true).
    const { socket, session } = makeSession();
    const before = socket;
    session.setTheme(true);
    expect(socket).toBe(before);
    expect(socket.closed).toBe(false);
    session.dispose();
  });

  it("setFont re-fonts + refits in place, tolerating a down socket, no reconnect", () => {
    // WHY: a code-font change (Settings → Appearance) must re-font the LIVE
    // terminal — mutating options in place like setTheme, never tearing down the
    // WebSocket (xterm is a fixed-pixel widget that can't follow a CSS variable).
    const { socket, session } = makeSession();
    const { term } = session as unknown as { term: Terminal };

    // Socket-down (pre-open): setFont still applies the options and must not
    // throw or send — sendResize no-ops until the WS opens.
    session.setFont({ sizePx: 16, family: "", weight: 500 });
    expect(term.options.fontSize).toBe(16);
    expect(term.options.fontWeight).toBe(500);
    expect(socket.sent).toHaveLength(0);

    // Once open, setFont refits the grid (sendResize) so the new glyph cell size
    // reflows cols×rows, and applies a custom family with the mono fallback
    // appended (an uninstalled name degrades to mono, not a serif).
    socket.open();
    const before = socket;
    const sendResize = vi.spyOn(session as unknown as { sendResize: () => void }, "sendResize");
    session.setFont({ sizePx: 18, family: "Fira Code", weight: 500 });
    expect(sendResize).toHaveBeenCalledTimes(1);
    expect(term.options.fontSize).toBe(18);
    expect(term.options.fontFamily).toContain("Fira Code");
    expect(term.options.fontWeight).toBe(500);
    expect(term.options.fontWeightBold).toBe(800);
    // Same socket instance, still open — a re-font never reconnects.
    expect(socket).toBe(before);
    expect(socket.closed).toBe(false);
    session.dispose();
  });

  it("dispose is idempotent and tears down observer + socket once", () => {
    // WHY: the view disposes explicitly on every re-dial and a future React
    // upgrade would call the ref cleanup again — a second dispose must be a
    // safe no-op, not a double close.
    const { socket, session } = makeSession();
    const observer = FakeResizeObserver.instances[0];

    session.dispose();
    expect(socket.closed).toBe(true);
    expect(observer.disconnected).toBe(true);

    // Second call: no throw, socket already closed.
    socket.closed = false; // prove the second close() isn't invoked
    session.dispose();
    expect(socket.closed).toBe(false);
  });

  it("disposes the terminal core before the WebGL addon", () => {
    // WHY: disposing the addon while the terminal is alive makes xterm
    // rebuild a DOM renderer that re-measures every glyph with forced
    // layouts, freezing session switches for seconds.
    const coreDisposedAtAddonDispose: boolean[] = [];
    let activatedTerminal: Terminal | null = null;
    const activateSpy = vi
      .spyOn(WebglAddon.prototype, "activate")
      .mockImplementation((terminal) => {
        activatedTerminal = terminal;
      });
    const disposeSpy = vi.spyOn(WebglAddon.prototype, "dispose").mockImplementation(() => {
      const core = (activatedTerminal as unknown as { _core: { _store: { _isDisposed: boolean } } })
        ._core;
      // The real addon checks this same private predicate to decide whether
      // to rebuild the DOM renderer; record it as the addon is disposed.
      coreDisposedAtAddonDispose.push(core._store._isDisposed);
    });
    try {
      const { session } = makeSession();
      session.dispose();
      expect(coreDisposedAtAddonDispose).toEqual([true]);
    } finally {
      activateSpy.mockRestore();
      disposeSpy.mockRestore();
    }
  });

  it("observes the container for resize", () => {
    // WHY: layout changes (window resize, font load) must propagate a resize
    // frame, so the session must register a ResizeObserver on its container.
    const { container, session } = makeSession();
    const observer = FakeResizeObserver.instances[0];
    expect(observer.observed).toContain(container);
    session.dispose();
  });

  describe("mobile IME input", () => {
    function enableTouchInput(): () => void {
      if ("maxTouchPoints" in navigator) {
        const spy = vi.spyOn(navigator, "maxTouchPoints", "get").mockReturnValue(1);
        return () => spy.mockRestore();
      }

      Object.defineProperty(navigator, "maxTouchPoints", {
        configurable: true,
        value: 1,
      });
      return () => {
        Reflect.deleteProperty(navigator, "maxTouchPoints");
      };
    }

    function terminalTextarea(container: HTMLElement): HTMLTextAreaElement {
      const textarea = container.querySelector<HTMLTextAreaElement>(".xterm-helper-textarea");
      if (!textarea) throw new Error("xterm helper textarea was not mounted");
      return textarea;
    }

    function processKey(type: "keydown" | "keyup"): KeyboardEvent {
      return new KeyboardEvent(type, {
        key: "Process",
        keyCode: 229,
        bubbles: true,
        cancelable: true,
        composed: true,
      });
    }

    function setTextareaState(
      textarea: HTMLTextAreaElement,
      value: string,
      selectionStart: number,
      selectionEnd = selectionStart,
    ): void {
      textarea.value = value;
      textarea.setSelectionRange(selectionStart, selectionEnd);
    }

    function inputEvent(inputType: string, data: string, composed = true): InputEvent {
      return new InputEvent("input", {
        inputType,
        data,
        bubbles: true,
        cancelable: true,
        composed,
      });
    }

    function sentInput(socket: FakeWebSocket): string[] {
      const decoder = new TextDecoder();
      return socket.sent
        .filter((frame): frame is Uint8Array => typeof frame !== "string")
        .map((frame) => decoder.decode(frame));
    }

    describe("native input semantics", () => {
      let session: TerminalSession;
      let socket: FakeWebSocket;
      let textarea: HTMLTextAreaElement;
      let restoreTouchInput: () => void;

      beforeEach(() => {
        vi.useFakeTimers();
        restoreTouchInput = enableTouchInput();
        const fixture = makeSession();
        ({ session, socket } = fixture);
        textarea = terminalTextarea(fixture.container);
        socket.open();
        socket.sent = [];
      });

      afterEach(() => {
        session.dispose();
        restoreTouchInput();
        vi.useRealTimers();
      });

      function key(type: "keydown" | "keyup", value = "Process", keyCode = 229): void {
        textarea.dispatchEvent(
          new KeyboardEvent(type, {
            key: value,
            keyCode,
            bubbles: true,
            cancelable: true,
          }),
        );
      }

      function setText(value: string, cursor: number, end = cursor): void {
        textarea.value = value;
        textarea.setSelectionRange(cursor, end);
      }

      function input(value: string, cursor: number, data: string, inputType = "insertText"): void {
        setText(value, cursor);
        textarea.dispatchEvent(
          new InputEvent("input", { inputType, data, bubbles: true, composed: true }),
        );
      }

      function composition(type: "start" | "update" | "end", data = ""): void {
        textarea.dispatchEvent(new CompositionEvent(`composition${type}`, { data, bubbles: true }));
      }

      function sent(): string[] {
        return socket.sent
          .filter((frame): frame is Uint8Array => typeof frame !== "string")
          .map((frame) => new TextDecoder().decode(frame));
      }

      it("preserves xterm finalization when Enter precedes compositionend", async () => {
        composition("start");
        setText("你", 1);
        composition("update", "你");
        await vi.advanceTimersByTimeAsync(0);
        key("keydown", "Enter", 13);
        expect(sent()).toEqual(["你", "\r"]);
      });

      it("honors disabled input and removes its listener on disposal", () => {
        const term = (session as unknown as { term: Terminal }).term;
        term.options.disableStdin = true;
        input("！", 1, "！");
        expect(sent()).toEqual([]);
        term.options.disableStdin = false;
        session.dispose();
        input("！！", 2, "！");
        expect(sent()).toEqual([]);
      });

      it("ignores an unchanged replacement and cancels unfinished edits on disposal", async () => {
        setText("abc", 1, 3);
        key("keydown");
        input("abc", 3, "bc", "insertReplacementText");
        key("keyup");
        await vi.advanceTimersByTimeAsync(80);
        expect(sent()).toEqual([]);
        key("keydown");
        input("abc。", 4, "。");
        session.dispose();
        await vi.advanceTimersByTimeAsync(80);
        expect(sent()).toEqual([]);
      });
    });

    it("reconciles auto-pairs and a following Chinese composition", async () => {
      vi.useFakeTimers();
      const restoreTouchInput = enableTouchInput();
      const { container, session, socket } = makeSession();
      try {
        socket.open();
        socket.sent = [];
        const textarea = terminalTextarea(container);

        textarea.dispatchEvent(processKey("keydown"));
        setTextareaState(textarea, "()", 1);
        textarea.dispatchEvent(inputEvent("insertText", "("));
        textarea.dispatchEvent(processKey("keyup"));

        expect(sentInput(socket)).toEqual([`()\x1b[D`]);

        textarea.dispatchEvent(
          new CompositionEvent("compositionstart", {
            bubbles: true,
            composed: true,
          }),
        );
        setTextareaState(textarea, "(ni)", 3);
        textarea.dispatchEvent(
          new CompositionEvent("compositionupdate", {
            data: "ni",
            bubbles: true,
            composed: true,
          }),
        );
        await vi.advanceTimersByTimeAsync(80);
        expect(sentInput(socket)).toEqual([`()\x1b[D`]);

        setTextareaState(textarea, "(你)", 2);
        textarea.dispatchEvent(
          new CompositionEvent("compositionend", {
            data: "你",
            bubbles: true,
            composed: true,
          }),
        );
        textarea.dispatchEvent(inputEvent("insertCompositionText", "你"));
        await vi.advanceTimersByTimeAsync(80);

        expect(sentInput(socket)).toEqual([`()\x1b[D`, "你"]);
      } finally {
        session.dispose();
        restoreTouchInput();
        vi.useRealTimers();
      }
    });

    it.each(["key", "composition"])(
      "commits a pending %s edit before blur clears the textarea",
      async (kind) => {
        vi.useFakeTimers();
        const restoreTouchInput = enableTouchInput();
        const { container, session, socket } = makeSession();
        try {
          socket.open();
          socket.sent = [];
          const textarea = terminalTextarea(container);
          setTextareaState(textarea, "abc", 3);
          textarea.dispatchEvent(
            kind === "key"
              ? processKey("keydown")
              : new CompositionEvent("compositionstart", { bubbles: true }),
          );
          setTextareaState(textarea, "abc，", 4);
          if (kind === "composition") {
            textarea.dispatchEvent(
              new CompositionEvent("compositionend", { data: "，", bubbles: true }),
            );
          }
          textarea.dispatchEvent(
            inputEvent(kind === "key" ? "insertText" : "insertCompositionText", "，"),
          );
          textarea.blur();
          await vi.advanceTimersByTimeAsync(80);
          expect(sentInput(socket)).toEqual(["，"]);
        } finally {
          session.dispose();
          restoreTouchInput();
          vi.useRealTimers();
        }
      },
    );

    it("reconciles a selected Unicode tail replacement", async () => {
      vi.useFakeTimers();
      const restoreTouchInput = enableTouchInput();
      const { container, session, socket } = makeSession();
      try {
        socket.open();
        socket.sent = [];
        const textarea = terminalTextarea(container);

        textarea.dispatchEvent(processKey("keydown"));
        setTextareaState(textarea, "A😀B", 4);
        textarea.dispatchEvent(inputEvent("insertText", "A😀B"));
        textarea.dispatchEvent(processKey("keyup"));
        expect(sentInput(socket)).toEqual(["A😀B"]);

        socket.sent = [];
        setTextareaState(textarea, "A😀B", 1, 4);
        textarea.dispatchEvent(
          new InputEvent("beforeinput", {
            inputType: "insertReplacementText",
            data: "你",
            bubbles: true,
            cancelable: true,
            composed: true,
          }),
        );
        setTextareaState(textarea, "A你", 2);
        textarea.dispatchEvent(inputEvent("insertReplacementText", "你"));
        await vi.advanceTimersByTimeAsync(80);

        expect(sentInput(socket)).toEqual(["\x7f\x7f你"]);
      } finally {
        session.dispose();
        restoreTouchInput();
        vi.useRealTimers();
      }
    });

    it("sends a completed composition before an immediate Enter", async () => {
      vi.useFakeTimers();
      const restoreTouchInput = enableTouchInput();
      const { container, session, socket } = makeSession();
      try {
        socket.open();
        socket.sent = [];
        const textarea = terminalTextarea(container);

        textarea.dispatchEvent(
          new CompositionEvent("compositionstart", {
            bubbles: true,
            composed: true,
          }),
        );
        setTextareaState(textarea, "ni", 2);
        textarea.dispatchEvent(
          new CompositionEvent("compositionupdate", {
            data: "ni",
            bubbles: true,
            composed: true,
          }),
        );
        await vi.advanceTimersByTimeAsync(0);

        setTextareaState(textarea, "你", 1);
        textarea.dispatchEvent(
          new CompositionEvent("compositionend", {
            data: "你",
            bubbles: true,
            composed: true,
          }),
        );
        textarea.dispatchEvent(inputEvent("insertCompositionText", "你"));
        textarea.dispatchEvent(
          new KeyboardEvent("keydown", {
            key: "Enter",
            code: "Enter",
            keyCode: 13,
            bubbles: true,
            cancelable: true,
            composed: true,
          }),
        );
        textarea.dispatchEvent(
          new KeyboardEvent("keyup", {
            key: "Enter",
            code: "Enter",
            keyCode: 13,
            bubbles: true,
            cancelable: true,
            composed: true,
          }),
        );
        await vi.advanceTimersByTimeAsync(80);

        expect(sentInput(socket)).toEqual(["你", "\r"]);
      } finally {
        session.dispose();
        restoreTouchInput();
        vi.useRealTimers();
      }
    });

    it("ignores a late 229 key after compositionend", async () => {
      vi.useFakeTimers();
      const restoreTouchInput = enableTouchInput();
      const { container, session, socket } = makeSession();
      try {
        socket.open();
        socket.sent = [];
        const textarea = terminalTextarea(container);

        textarea.dispatchEvent(
          new CompositionEvent("compositionstart", {
            bubbles: true,
            composed: true,
          }),
        );
        setTextareaState(textarea, "ni", 2);
        textarea.dispatchEvent(
          new CompositionEvent("compositionupdate", {
            data: "ni",
            bubbles: true,
            composed: true,
          }),
        );
        await vi.advanceTimersByTimeAsync(0);

        setTextareaState(textarea, "你", 1);
        textarea.dispatchEvent(
          new CompositionEvent("compositionend", {
            data: "你",
            bubbles: true,
            composed: true,
          }),
        );
        textarea.dispatchEvent(inputEvent("insertCompositionText", "你"));
        textarea.dispatchEvent(processKey("keydown"));
        textarea.dispatchEvent(processKey("keyup"));
        await vi.advanceTimersByTimeAsync(80);

        expect(sentInput(socket)).toEqual(["你"]);
      } finally {
        session.dispose();
        restoreTouchInput();
        vi.useRealTimers();
      }
    });

    it("commits a 229 edit after 80ms when keyup is missing", async () => {
      vi.useFakeTimers();
      const restoreTouchInput = enableTouchInput();
      const { container, session, socket } = makeSession();
      try {
        socket.open();
        socket.sent = [];
        const textarea = terminalTextarea(container);

        textarea.dispatchEvent(processKey("keydown"));
        setTextareaState(textarea, "，", 1);
        textarea.dispatchEvent(inputEvent("insertText", "，"));

        await vi.advanceTimersByTimeAsync(79);
        expect(sentInput(socket)).toEqual([]);
        await vi.advanceTimersByTimeAsync(1);
        expect(sentInput(socket)).toEqual(["，"]);
      } finally {
        session.dispose();
        restoreTouchInput();
        vi.useRealTimers();
      }
    });

    it("cancels a pending 229 commit when the session is disposed", async () => {
      vi.useFakeTimers();
      const restoreTouchInput = enableTouchInput();
      const { container, session, socket } = makeSession();
      try {
        socket.open();
        socket.sent = [];
        const textarea = terminalTextarea(container);

        textarea.dispatchEvent(processKey("keydown"));
        setTextareaState(textarea, "。", 1);
        textarea.dispatchEvent(inputEvent("insertText", "。"));
        session.dispose();
        await vi.advanceTimersByTimeAsync(80);

        expect(sentInput(socket)).toEqual([]);
      } finally {
        session.dispose();
        restoreTouchInput();
        vi.useRealTimers();
      }
    });

    it("sends every repeated input-only punctuation mark exactly once", () => {
      const restoreTouchInput = enableTouchInput();
      const { container, session, socket } = makeSession();
      try {
        socket.open();
        socket.sent = [];
        const textarea = terminalTextarea(container);

        setTextareaState(textarea, "！", 1);
        textarea.dispatchEvent(inputEvent("insertText", "！"));
        setTextareaState(textarea, "！！", 2);
        textarea.dispatchEvent(inputEvent("insertText", "！"));

        expect(sentInput(socket)).toEqual(["！", "！"]);
      } finally {
        session.dispose();
        restoreTouchInput();
      }
    });

    it("forwards mobile assistant phrase and control payloads after an IME composition", async () => {
      vi.useFakeTimers();
      const restoreTouchInput = enableTouchInput();
      const { container, session, socket } = makeSession();
      try {
        socket.open();
        socket.sent = [];
        const textarea = terminalTextarea(container);

        textarea.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true }));
        setTextareaState(textarea, "你", 1);
        textarea.dispatchEvent(
          new CompositionEvent("compositionend", { data: "你", bubbles: true }),
        );
        textarea.dispatchEvent(inputEvent("insertCompositionText", "你"));

        session.sendSoftKey("enter", "/compact");
        session.sendSoftKey("enter");
        session.sendSoftKey("enter", "\x03");
        await vi.advanceTimersByTimeAsync(0);

        expect(sentInput(socket)).toEqual(["你", "/compact", "\r", "\x03"]);
      } finally {
        session.dispose();
        restoreTouchInput();
        vi.useRealTimers();
      }
    });
  });

  describe("liveness probe", () => {
    it("sends an init ping on open, answers alive on matching pong, and coalesces concurrent probes", async () => {
      vi.useFakeTimers();
      const onActivity = vi.fn();
      const onInput = vi.fn();
      const { session, socket } = makeSession(onActivity, onInput);
      try {
        socket.open();
        expect(socket.sent).toContain(JSON.stringify({ type: "ping", id: "init" }));
        socket.sent = [];

        // Endpoint proves liveness support by answering the init ping.
        socket.emit("message", { data: JSON.stringify({ type: "pong", id: "init" }) });
        expect(onActivity).not.toHaveBeenCalled();
        expect(onInput).not.toHaveBeenCalled();

        const p1 = session.probeLiveness(3000);
        const p2 = session.probeLiveness(3000);
        expect(p2).toBe(p1);
        expect(socket.sent).toHaveLength(1);
        const ping = JSON.parse(socket.sent[0] as string) as { type: string; id: string };
        expect(ping.type).toBe("ping");

        // Mismatched pong does not resolve the probe.
        socket.emit("message", { data: JSON.stringify({ type: "pong", id: "other" }) });
        socket.emit("message", { data: JSON.stringify({ type: "pong", id: ping.id }) });
        await expect(p1).resolves.toBe("alive");
        expect(onActivity).not.toHaveBeenCalled();
        expect(onInput).not.toHaveBeenCalled();
      } finally {
        session.dispose();
        vi.useRealTimers();
      }
    });

    it("resolves dead only on open-socket timeout and closed when close/closing owns the socket", async () => {
      vi.useFakeTimers();
      const { session, socket } = makeSession();
      try {
        socket.open();
        socket.emit("message", { data: JSON.stringify({ type: "pong", id: "init" }) });
        socket.sent = [];

        const timedOut = session.probeLiveness(3000);
        await vi.advanceTimersByTimeAsync(3000);
        await expect(timedOut).resolves.toBe("dead");

        // Closing or already-closed socket defers to the close event rather than racing it.
        socket.readyState = 2; // WebSocket.CLOSING
        await expect(session.probeLiveness(3000)).resolves.toBe("closed");

        socket.readyState = 3; // WebSocket.CLOSED before close event delivery
        await expect(session.probeLiveness(3000)).resolves.toBe("closed");

        socket.readyState = 1; // WebSocket.OPEN
        const closedDuringProbe = session.probeLiveness(3000);
        socket.close();
        socket.emit("close", { code: 4404, reason: "terminal session ended" });
        await expect(closedDuringProbe).resolves.toBe("closed");

        // Close already delivered -> still "closed" so the close code remains authoritative.
        await expect(session.probeLiveness(3000)).resolves.toBe("closed");
      } finally {
        session.dispose();
        vi.useRealTimers();
      }
    });

    it("preserves open sockets on older endpoints that never answered a ping, while relay endpoints always probe", async () => {
      vi.useFakeTimers();
      const { session, socket } = makeSession();
      const container = document.createElement("div");
      const relaySession = new TerminalSession(
        container,
        "ws://example.test/v1/sessions/s1/resources/terminals/t1/attach",
        () => {},
        false,
        undefined,
        undefined,
        true,
        undefined,
        true,
        false,
        undefined,
        undefined,
        true,
      );
      const relaySocket = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
      try {
        socket.open();
        socket.sent = [];
        await expect(session.probeLiveness(3000)).resolves.toBe("alive");
        expect(socket.sent).toEqual([]);

        // Relay socket probes even if stalled before its init pong arrives.
        relaySocket.open();
        relaySocket.sent = [];
        const probe = relaySession.probeLiveness(3000);
        expect(relaySocket.sent).toHaveLength(1);
        await vi.advanceTimersByTimeAsync(3000);
        await expect(probe).resolves.toBe("dead");
      } finally {
        session.dispose();
        relaySession.dispose();
        vi.useRealTimers();
      }
    });
  });
});
