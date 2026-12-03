// Pure-JS session that bridges an xterm.js terminal to an agent's
// tmux WebSocket. Lives outside React so the wire protocol, listener
// wiring, and resource cleanup don't have to ride the render cycle.
// `TerminalView` mounts a session via a callback ref and tears it
// down on the matching detach.
//
// Wire protocol (mirrors `omnigent/server/routes/terminal_attach.py`):
//   - Server → client: binary pane output → `term.write`; text frames for
//     JSON control messages (tmux clipboard writes and the queries tmux
//     answers itself).
//   - Client → server: binary frames for keystrokes (`term.onData`);
//     text frames for JSON control messages (currently only resize).

import { FitAddon } from "@xterm/addon-fit";
import { WebglAddon } from "@xterm/addon-webgl";
import {
  type FontWeight,
  type IBuffer,
  type ITheme,
  type IWindowsPty,
  Terminal,
} from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { withBasePath } from "@/lib/basePath";
import { type CodeFont, codeFontFamilyForEditor, readCodeFont } from "@/lib/codeFontPreferences";
import {
  terminalDataForChord,
  MOBILE_ASSISTANT_CHANGED_EVENT,
  type MobileAssistantSoftKey,
  type TerminalStickyState,
  type TerminalStickyModifiers,
} from "@/lib/mobileAssistantPreferences";
import { currentShortcutPlatform, type ShortcutChord } from "@/lib/keyboardShortcutPreferences";
import { registerTerminalKeydown } from "@/lib/terminalHardwareInput";
import {
  readTerminalKeyboardPreferences,
  terminalHardwareKeyAction,
} from "@/lib/terminalKeyboardPreferences";
import {
  applyTerminalTextModifiers,
  isArmedModifier,
  chordForSequence,
  encodeChord,
  encodeTerminalData,
  resolveSend,
  SPLIT_LONE_ESC_MS,
  splitTerminalWrites,
} from "@/lib/terminalKeys";
import { HostClipboardConnection, type TerminalClipboardAction } from "@/lib/terminalPaste";
import {
  TerminalTouchSelection,
  type SelectionHandle,
  type TerminalTouchSelectionOptions,
} from "@/lib/terminalTouchSelection";
import { TerminalImeInput } from "./TerminalImeInput";
import { parseHttpUrl } from "@/lib/openLinkInApp";
import { terminalSurfaceColors } from "@/lib/terminalPalette";
import { splitWorkspaceFileCitation } from "@/components/ai-elements/streamdown-security";
import { resolveChatFilePath } from "@/hooks/useWorkspaceChangedFiles";
import { CodexTerminalPalette, codexTerminalTheme } from "./CodexTerminalPalette";
import { TerminalLinkProvider } from "./TerminalLinkProvider";
import { attachTerminalScrollPastEnd } from "./terminalScrollPastEnd";
import { attachImeHeuristic, type Detached } from "./imeAnchor";
import { parseTmuxRepliesMessage, suppressRepliesTmuxSends } from "./TerminalQueryReplies";
import {
  type ConnectionState,
  isTerminalProcessExitedClose,
  isUnexpectedTerminalClose,
  WS_CLOSE_TERMINAL_NOT_FOUND,
  WS_CLOSE_WRONG_REPLICA,
} from "@/lib/terminalCloseCodes";

export {
  type ConnectionState,
  isTerminalProcessExitedClose,
  isUnexpectedTerminalClose,
  WS_CLOSE_TERMINAL_NOT_FOUND,
  WS_CLOSE_WRONG_REPLICA,
};

const TERMINAL_BOLD_WEIGHT_OFFSET = 300;
// Smallest grid the tmux bridge forwards (control_bridge.MIN_FORWARDED_COLS/ROWS).
// The rendered grid is kept at least this large so it cannot diverge from the pane.
const MIN_FORWARDED_COLS = 20;
const MIN_FORWARDED_ROWS = 5;

export type StickyState = TerminalStickyState;
export type StickyModifiers = TerminalStickyModifiers;

export function terminalSoftKeyPayload(
  action: MobileAssistantSoftKey,
  applicationCursor: boolean,
): string {
  const prefix = applicationCursor ? "\u001bO" : "\u001b[";
  const payloads: Record<MobileAssistantSoftKey, string> = {
    escape: "\u001b",
    tab: "\t",
    enter: "\r",
    arrowUp: `${prefix}A`,
    arrowDown: `${prefix}B`,
    arrowRight: `${prefix}C`,
    arrowLeft: `${prefix}D`,
    home: `${prefix}H`,
    end: `${prefix}F`,
  };
  return payloads[action];
}

function terminalFontOptions({ sizePx, family, weight }: CodeFont) {
  return {
    fontFamily: codeFontFamilyForEditor(family),
    fontSize: sizePx,
    fontWeight: weight as FontWeight,
    fontWeightBold: (weight + TERMINAL_BOLD_WEIGHT_OFFSET) as FontWeight,
  };
}

/** Default timeout waiting for a liveness ``pong`` after returning to foreground. */
export const LIVENESS_PROBE_TIMEOUT_MS = 3_000;

/**
 * Outcome of {@link TerminalSession.probeLiveness}:
 * - ``"alive"``: matching ``pong`` arrived (or legacy endpoint without ping support).
 * - ``"dead"``: an OPEN socket timed out or failed to send — half-open drop, safe to redial.
 * - ``"closed"``: the socket is closing/closed/disposed so its close event is authoritative.
 */
export type LivenessProbeResult = "alive" | "dead" | "closed";

/**
 * Return an xterm `ITheme` object matched to the app's light or dark palette.
 */
export function terminalTheme(isDark: boolean): ITheme {
  const { background: bg, foreground, selection } = terminalSurfaceColors(isDark);
  return isDark
    ? {
        background: bg,
        foreground,
        cursor: "#22d3ee",
        cursorAccent: bg,
        selectionBackground: selection,
        black: "#09090b",
        brightBlack: "#71717a",
      }
    : {
        background: bg,
        foreground,
        cursor: "#0891b2",
        cursorAccent: bg,
        selectionBackground: selection,
        black: "#18181b",
        brightBlack: "#e4e4e7",
        // CLIs that assume a dark terminal paint primary text with ANSI
        // white / bright-white. On the white card background those slots
        // must be dark tones, or the text renders white-on-white and
        // vanishes. brightWhite is the most emphasized text, so it maps to
        // the strongest (darkest) tone; white is a slightly muted gray.
        white: "#3f3f46",
        brightWhite: "#18181b",
      };
}

/**
 * Activation handler for clickable links in terminal output.
 *
 * Wired into {@link TerminalLinkProvider}. Suppresses the default
 * navigation (which would replace the SPA — and the live terminal
 * session — with the link target) and opens the URL in a new tab
 * instead. ``noopener,noreferrer`` denies the opened page a handle
 * back to this window and strips the ``Referer`` header.
 *
 * Exported for direct unit testing; production code passes it to the
 * link provider rather than calling it directly.
 *
 * :param event: The DOM mouse event from the link click. Its default
 *     navigation is prevented.
 * :param uri: The URL detected in the terminal output,
 *     e.g. ``"https://example.com/foo"``.
 */
export type TerminalFileLinkListener = (uri: string) => boolean;

export interface TerminalWorkspaceFileTarget {
  path: string;
  line: number | null;
  endLine?: number;
}

/** Resolve an OSC 8 local-file URI to a workspace-relative viewer target. */
export function resolveTerminalWorkspaceFileLink(
  uri: string,
  root: string | null,
  home: string | null,
): TerminalWorkspaceFileTarget | null {
  let url: URL;
  try {
    url = new URL(uri);
  } catch {
    return null;
  }
  if (url.protocol !== "file:" || url.hostname || url.search) return null;
  let decodedPath: string;
  try {
    decodedPath = decodeURIComponent(url.pathname);
  } catch {
    return null;
  }
  const citation = splitWorkspaceFileCitation(`${decodedPath}${url.hash}`);
  if (url.hash && !citation.hasPosition) return null;
  const path = resolveChatFilePath(citation.path, root, home)?.path ?? null;
  if (path === null || path.startsWith("/")) return null;
  return { path, line: citation.line, ...(citation.endLine ? { endLine: citation.endLine } : {}) };
}

export function openTerminalLink(
  event: MouseEvent,
  uri: string,
  onFileLink?: TerminalFileLinkListener,
): void {
  event.preventDefault();
  if (onFileLink?.(uri)) return;
  const sameOriginSessionPath = sameOriginSessionLink(uri);
  if (sameOriginSessionPath) {
    // A terminal-printed session link may be unprefixed (`/c/<id>`); rebase it
    // so client-side navigation stays under the router basename. withBasePath
    // is idempotent, so an already-prefixed link is left unchanged.
    const target = withBasePath(sameOriginSessionPath);
    const currentPath = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (target !== currentPath) {
      window.history.pushState(nextRouterHistoryState(), "", target);
      window.dispatchEvent(new PopStateEvent("popstate", { state: window.history.state }));
    }
    return;
  }
  if (!parseHttpUrl(uri)) return;
  window.open(uri, "_blank", "noopener,noreferrer");
}

/**
 * A history entry in React Router's format, one past the current one, so the router
 * (and Back's first-entry boundary) still know where this entry sits.
 */
function nextRouterHistoryState(): { usr: null; key: string; idx: number } | null {
  const index = (window.history.state as { idx?: unknown } | null)?.idx;
  if (typeof index !== "number") return null;
  return { usr: null, key: Math.random().toString(36).slice(2, 10), idx: index + 1 };
}

function sameOriginSessionLink(uri: string): string | null {
  let url: URL;
  try {
    url = new URL(uri, window.location.href);
  } catch {
    return null;
  }
  if (url.origin !== window.location.origin) return null;
  if (!/(^|\/)c\/[^/]+\/?$/.test(url.pathname)) return null;
  return `${url.pathname}${url.search}${url.hash}`;
}

/** Parse a server/bridge liveness ``pong`` reply and return its ping id. */
export function parseTerminalPongMessage(message: string): string | null {
  if (!message.includes('"pong"')) return null;
  let value: unknown;
  try {
    value = JSON.parse(message);
  } catch {
    return null;
  }
  if (
    typeof value !== "object" ||
    value === null ||
    (value as { type?: unknown }).type !== "pong" ||
    typeof (value as { id?: unknown }).id !== "string" ||
    (value as { id: string }).id.length === 0
  ) {
    return null;
  }
  return (value as { id: string }).id;
}

/** Listener for `ConnectionState` transitions. */
export type ConnectionStateListener = (state: ConnectionState) => void;

/** Listener for terminal output activity from the server. */
export type TerminalActivityListener = () => void;
/** Listener for user keyboard input sent to the terminal. */
export type TerminalInputListener = () => void;

// Reused across keystrokes — allocating a fresh TextEncoder per keypress
// is needless churn on the input hot path.
const INPUT_ENCODER = new TextEncoder();

/**
 * Structural view of xterm's internal mouse service. The public modes API
 * exposes tracking but not the active encoding.
 */
interface TerminalCore {
  _core?: {
    coreMouseService?: { activeEncoding?: string };
  };
}

/**
 * Load the WebGL renderer onto *term*, returning the addon or ``null``
 * when WebGL is unavailable and the DOM renderer stays in use.
 *
 * xterm's default DOM renderer rebuilds spans on every paint, which
 * dominates the main thread on heavy output (large ``cat``, build logs,
 * a redrawing TUI); the WebGL renderer rasterizes glyphs on the GPU and
 * is dramatically faster for those bursts. Loaded *after*
 * {@link Terminal.open} because it needs the mounted ``<canvas>``. Both
 * the no-GPU and context-lost paths fall back to the DOM renderer rather
 * than freezing the canvas — see the inline comments below.
 */
export function loadWebglRenderer(term: Terminal): WebglAddon | null {
  let addon: WebglAddon;
  try {
    addon = new WebglAddon();
  } catch {
    return null;
  }
  // Dispose on context loss so xterm reverts to the DOM renderer; a
  // disposed WebGL addon left attached would freeze on its last frame.
  addon.onContextLoss(() => addon.dispose());
  try {
    term.loadAddon(addon);
  } catch {
    // WebGL unsupported in this environment (no GPU context, jsdom).
    // The DOM renderer stays active; correctness is unaffected.
    addon.dispose();
    return null;
  }
  return addon;
}

/**
 * Populate the clipboard from a terminal text selection on a browser
 * ``copy`` event.
 *
 * xterm renders terminal selections in its own layer rather than a DOM range,
 * so the browser's default copy is unreliable — we feed
 * ``term.getSelection()`` into the event's ``clipboardData`` ourselves.
 * ``getSelection()`` already
 * rejoins soft-wrapped rows, so a paragraph the terminal wrapped across
 * several rows copies back as one logical line.
 *
 * We never remap Ctrl+C — in a terminal it must stay SIGINT — so on
 * Linux/Windows this fires via right-click → Copy (and Edit → Copy); on
 * macOS ⌘C also dispatches a browser ``copy`` event.
 *
 * Called only after the terminal view authorizes the copy gesture.
 *
 * :param event: The browser ``copy`` event.
 * :param selection: The current terminal selection text ("" if none).
 * :returns: ``true`` if the clipboard was populated, ``false`` when there
 *     was no selection to copy (the event is left untouched so the
 *     browser's default copy behavior still applies elsewhere).
 */
export function applyTerminalCopy(
  event: Pick<ClipboardEvent, "clipboardData" | "preventDefault">,
  selection: string,
): boolean {
  if (!selection) return false;
  event.clipboardData?.setData("text/plain", selection);
  event.preventDefault();
  return true;
}

/** Newest logical lines offered when copying terminal text by touch. */
export const TERMINAL_COPY_MAX_LINES = 5000;

/**
 * Plain text of a terminal buffer for touch copying.
 *
 * Rejoins soft-wrapped rows into one logical line, trims trailing blanks, and
 * reads only the newest `maxLines` lines so a full scrollback stays light.
 */
export function terminalBufferText(
  buffer: Pick<IBuffer, "length" | "getLine">,
  maxLines = TERMINAL_COPY_MAX_LINES,
): string {
  const newestFirst: string[] = [];
  let logicalLine = "";
  for (let index = buffer.length - 1; index >= 0 && newestFirst.length < maxLines; index -= 1) {
    const line = buffer.getLine(index);
    if (!line) continue;
    // A row that continues on the next keeps its trailing spaces.
    const continues = buffer.getLine(index + 1)?.isWrapped === true;
    const text = continues ? line.translateToString(false) : line.translateToString(true).trimEnd();
    logicalLine = text + logicalLine;
    if (line.isWrapped && index > 0) continue;
    if (newestFirst.length > 0 || logicalLine.trim() !== "") newestFirst.push(logicalLine);
    logicalLine = "";
  }
  return newestFirst.reverse().join("\n");
}

/** Largest tmux selection accepted for a browser clipboard write. */
export const TERMINAL_CLIPBOARD_MAX_BYTES = 1024 * 1024;
/** A tmux copy notification must closely follow input on this attachment. */
export const TERMINAL_CLIPBOARD_INPUT_WINDOW_MS = 5000;

const STRICT_BASE64_RE = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;

/** Decode one bounded, canonical base64 terminal clipboard payload. */
export function decodeTerminalClipboardBase64(encoded: string): string | null {
  if (
    encoded.length === 0 ||
    encoded.length > Math.ceil(TERMINAL_CLIPBOARD_MAX_BYTES / 3) * 4 ||
    encoded.length % 4 !== 0 ||
    !STRICT_BASE64_RE.test(encoded)
  ) {
    return null;
  }
  let binary: string;
  try {
    binary = atob(encoded);
  } catch {
    return null;
  }
  if (binary.length === 0 || binary.length > TERMINAL_CLIPBOARD_MAX_BYTES) return null;
  const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
  return new TextDecoder().decode(bytes);
}

/** Parse the strict server→browser clipboard control-message schema. */
export function parseTerminalClipboardMessage(message: string): string | null {
  let value: unknown;
  try {
    value = JSON.parse(message);
  } catch {
    return null;
  }
  if (
    typeof value !== "object" ||
    value === null ||
    (value as { type?: unknown }).type !== "clipboard-write" ||
    (value as { encoding?: unknown }).encoding !== "base64" ||
    typeof (value as { data?: unknown }).data !== "string"
  ) {
    return null;
  }
  return decodeTerminalClipboardBase64((value as { data: string }).data);
}

function parseWindowsPtyMessage(message: string): IWindowsPty | null {
  let value: { type?: unknown; windows_pty?: { backend?: unknown; build?: unknown } } | null;
  try {
    value = JSON.parse(message);
  } catch {
    return null;
  }
  const pty = value?.type === "pty_info" ? value.windows_pty : null;
  if (
    pty?.backend !== "conpty" ||
    typeof pty.build !== "number" ||
    !Number.isSafeInteger(pty.build) ||
    pty.build < 0
  ) {
    return null;
  }
  return { backend: "conpty", buildNumber: pty.build };
}

interface ReplayPosition {
  epoch: string;
  received: number;
  parsed: number;
  through: number;
}

function parseReplayMeta(
  message: string,
): { epoch: string; offset: number; through: number; prelude: string | null } | null {
  if (!message.includes('"replay_meta"')) return null;
  try {
    const frame: {
      type?: unknown;
      epoch?: unknown;
      offset?: unknown;
      through?: unknown;
      prelude?: unknown;
    } | null = JSON.parse(message);
    if (
      frame?.type === "replay_meta" &&
      typeof frame.epoch === "string" &&
      /^[0-9a-f]{32}$/.test(frame.epoch) &&
      typeof frame.offset === "number" &&
      Number.isSafeInteger(frame.offset) &&
      frame.offset >= 0 &&
      typeof frame.through === "number" &&
      Number.isSafeInteger(frame.through) &&
      frame.through >= frame.offset &&
      (frame.prelude === null || typeof frame.prelude === "string")
    ) {
      return {
        epoch: frame.epoch,
        offset: frame.offset,
        through: frame.through,
        prelude: frame.prelude,
      };
    }
  } catch {
    // Unknown or malformed text frames are ignored.
  }
  return null;
}

function terminalSocket(url: string, position: ReplayPosition | null): WebSocket {
  const endpoint = new URL(url);
  endpoint.searchParams.set("conpty_replay", "2");
  if (position) {
    endpoint.searchParams.set("replay_epoch", position.epoch);
    endpoint.searchParams.set("since_offset", String(position.parsed));
  }
  const socket = new WebSocket(endpoint.href);
  socket.binaryType = "arraybuffer";
  return socket;
}

/** Whether a clipboard event is attributable to recent input on this attach. */
export function hadRecentTerminalInput(lastInputAt: number, now: number): boolean {
  return (
    lastInputAt > 0 && now >= lastInputAt && now - lastInputAt <= TERMINAL_CLIPBOARD_INPUT_WINDOW_MS
  );
}

/** Browser selection gestures carry their native event; program requests do not. */
export type TerminalClipboardListener = (text: string, copyEvent?: ClipboardEvent) => void;

/**
 * Ceiling on synthesized wheel reports for a single DOM wheel event, so a
 * page-mode or pathological delta can't flood the input channel.
 */
export const WHEEL_REPORTS_MAX_PER_EVENT = 50;

/**
 * Mouse state consulted by {@link wheelReportPayload}. ``mouseTrackingMode``
 * comes from the public ``term.modes``; ``sgrEncoding`` is whether the pane
 * program requested SGR mouse encoding (``?1006h``) — the public ``IModes``
 * does not expose the encoding, so the session feature-detects it from
 * xterm's core mouse service (see ``TerminalSession.sgrMouseEncodingActive``).
 */
export interface WheelMouseState {
  mouseTrackingMode: "none" | "x10" | "vt200" | "drag" | "any";
  sgrEncoding: boolean;
}

/** Screen geometry needed to place and scale a wheel report. */
export interface WheelScreenMetrics {
  /** Viewport coordinates of the character grid's top-left corner. */
  left: number;
  top: number;
  /** Size of one character cell in CSS pixels. */
  cellWidth: number;
  cellHeight: number;
  cols: number;
  rows: number;
}

/**
 * Build SGR mouse-wheel reports for *lines* scroll steps at cell
 * (*col*, *row*), 1-based. Negative lines scroll up (button 64),
 * positive down (button 65); 0 yields "".
 */
export function sgrWheelReports(lines: number, col: number, row: number): string {
  if (lines === 0) return "";
  const button = lines < 0 ? 64 : 65;
  return `\x1b[<${button};${col};${row}M`.repeat(Math.abs(lines));
}

/**
 * Decide how one DOM wheel event over the terminal becomes SGR mouse-wheel
 * reports, carrying fractional scroll across events.
 *
 * xterm's built-in wheel→report conversion is unusable with macOS
 * trackpads: it damps sub-50px pixel deltas by ×0.3 and emits at most one
 * report per DOM event regardless of magnitude, so two-finger scrolling
 * over a mouse-tracking TUI (such as Claude Code) barely moves. This helper
 * replaces that path: deltas convert to lines at face
 * value, the fractional remainder accumulates in *partial* so a run of
 * small trackpad deltas still adds up, and one report is emitted per whole
 * line (capped at {@link WHEEL_REPORTS_MAX_PER_EVENT}; the excess is
 * discarded rather than banked so a giant delta can't keep scrolling long
 * after the gesture).
 *
 * The event is only consumed when the pane program is tracking the mouse
 * with SGR encoding, such as Claude Code on the control transport. Otherwise
 * the caller must let xterm handle the wheel natively so, e.g., a plain shell
 * scrolls xterm's own scrollback. Shift-wheel is
 * also left to xterm, mirroring its built-in escape hatch.
 *
 * Pure helper — exported for direct unit testing; production code calls it
 * from the session's custom wheel handler.
 *
 * :param event: The DOM wheel event fields consulted.
 * :param mouse: Current mouse tracking mode + SGR-encoding flag.
 * :param screen: Character-grid geometry, or ``null`` when layout isn't
 *     measurable yet (event is left to xterm).
 * :param partial: Fractional lines carried over from previous events.
 * :returns: ``consume`` — whether the caller owns the event (prevent
 *     default, return ``false`` to xterm); ``data`` — SGR reports to feed
 *     to the terminal ("" when the accumulator hasn't reached a whole
 *     line); ``partial`` — the new carry.
 */
export function wheelReportPayload(
  event: Pick<WheelEvent, "deltaY" | "deltaMode" | "shiftKey" | "clientX" | "clientY">,
  mouse: WheelMouseState,
  screen: WheelScreenMetrics | null,
  partial: number,
): { consume: boolean; data: string; partial: number } {
  if (mouse.mouseTrackingMode === "none" || !mouse.sgrEncoding) {
    // Tracking off (or an encoding we don't synthesize): xterm's native
    // handling is correct. Drop the carry so a stale fraction can't leak
    // into the next tracking-on scroll.
    return { consume: false, data: "", partial: 0 };
  }
  if (event.shiftKey || event.deltaY === 0 || screen === null) {
    return { consume: false, data: "", partial };
  }
  let lines: number;
  switch (event.deltaMode) {
    case WheelEvent.DOM_DELTA_LINE:
      lines = event.deltaY;
      break;
    case WheelEvent.DOM_DELTA_PAGE:
      lines = event.deltaY * screen.rows;
      break;
    default:
      lines = event.deltaY / screen.cellHeight;
  }
  const total = partial + lines;
  const whole = Math.trunc(total);
  const capped = Math.max(
    -WHEEL_REPORTS_MAX_PER_EVENT,
    Math.min(WHEEL_REPORTS_MAX_PER_EVENT, whole),
  );
  const clamp = (v: number, max: number) => Math.min(Math.max(v, 1), max);
  const col = clamp(Math.floor((event.clientX - screen.left) / screen.cellWidth) + 1, screen.cols);
  const row = clamp(Math.floor((event.clientY - screen.top) / screen.cellHeight) + 1, screen.rows);
  return {
    consume: true,
    data: sgrWheelReports(capped, col, row),
    partial: capped === whole ? total - whole : 0,
  };
}

/**
 * Decide how one step of a one-finger vertical drag over the terminal
 * becomes scrollback movement or SGR mouse-wheel reports, carrying the
 * fractional-line remainder across steps.
 *
 * xterm has no built-in touch handling, so without this a finger drag on a
 * phone leaves the view pinned to the live bottom — the scrollback is
 * unreachable by touch even though wheel scrolling works. Dragging the
 * finger *down* reveals older content (the native scroll gesture), which
 * maps to negative lines: xterm's ``scrollLines`` scrolls up for negative
 * amounts, and {@link sgrWheelReports} emits wheel-up (button 64) reports.
 *
 * When the pane program is tracking the mouse with SGR encoding (for
 * example Claude Code on the control transport), the drag synthesizes
 * wheel reports at the touched cell — mirroring {@link wheelReportPayload}
 * — capped at {@link WHEEL_REPORTS_MAX_PER_EVENT} per step. Otherwise the
 * drag moves xterm's own scrollback via ``lines``.
 *
 * Pure helper — exported for direct unit testing; production code calls it
 * from the session's touch listeners.
 *
 * :param move: Finger positions — previous and current Y, and the X used
 *     to place a report column.
 * :param mouse: Current mouse tracking mode + SGR-encoding flag.
 * :param screen: Character-grid geometry, or ``null`` when layout isn't
 *     measurable yet (the drag is left to the browser).
 * :param partial: Fractional lines carried over from previous steps.
 * :returns: ``consume`` — whether the caller owns the gesture step
 *     (prevent default so the browser doesn't pan); ``lines`` — whole
 *     lines to feed ``term.scrollLines`` (0 when reports are emitted
 *     instead); ``data`` — SGR reports to feed to the terminal ("" on the
 *     scrollback path); ``partial`` — the new carry.
 */
/**
 * Finger travel (CSS px) that distinguishes a one-finger drag from a tap or hold.
 * Past this threshold, the dominant axis decides whether the terminal scrolls.
 */
export const TOUCH_SCROLL_SLOP_PX = 8;

export function touchScrollPayload(
  move: { previousY: number; currentY: number; clientX: number },
  mouse: WheelMouseState,
  screen: WheelScreenMetrics | null,
  partial: number,
): { consume: boolean; lines: number; data: string; partial: number } {
  if (screen === null || screen.cellHeight <= 0) {
    return { consume: false, lines: 0, data: "", partial };
  }
  const total = partial + (move.previousY - move.currentY) / screen.cellHeight;
  const whole = Math.trunc(total);
  if (mouse.mouseTrackingMode === "none" || !mouse.sgrEncoding) {
    // Unlike the wheel path (which defers non-SGR tracking to xterm's
    // native handler), touch has no native fallback — scroll the buffer,
    // a harmless no-op on an alt-screen TUI with empty scrollback.
    return { consume: true, lines: whole, data: "", partial: total - whole };
  }
  const capped = Math.max(
    -WHEEL_REPORTS_MAX_PER_EVENT,
    Math.min(WHEEL_REPORTS_MAX_PER_EVENT, whole),
  );
  const clamp = (v: number, max: number) => Math.min(Math.max(v, 1), max);
  const col = clamp(Math.floor((move.clientX - screen.left) / screen.cellWidth) + 1, screen.cols);
  const row = clamp(Math.floor((move.currentY - screen.top) / screen.cellHeight) + 1, screen.rows);
  return {
    consume: true,
    lines: 0,
    data: sgrWheelReports(capped, col, row),
    // Discard the over-cap excess (like the wheel path) so a giant drag
    // step can't keep scrolling long after the gesture.
    partial: capped === whole ? total - whole : 0,
  };
}

class TerminalFitAddon extends FitAddon {
  tmuxBacked = false;
  private readonly terminal: Terminal;

  constructor(terminal: Terminal) {
    super();
    this.terminal = terminal;
  }

  override proposeDimensions() {
    const proposed = super.proposeDimensions();
    if (!this.tmuxBacked) return proposed;
    const { cols, rows } =
      proposed && Number.isFinite(proposed.cols) && Number.isFinite(proposed.rows)
        ? proposed
        : this.terminal;
    // A transient resize below the tmux floor would clamp xterm's cursor and
    // reflow its buffer even when the effective grid never changes.
    return { cols: Math.max(cols, MIN_FORWARDED_COLS), rows: Math.max(rows, MIN_FORWARDED_ROWS) };
  }
}

/**
 * The width the fit holds back for the scrollbar, as xterm's fit addon reckons it: none without
 * scrollback, else the overview ruler's width or 14px.
 */
export function terminalFitReserveWidth(term: Pick<Terminal, "options">): number {
  if (term.options.scrollback === 0) return 0;
  return term.options.overviewRuler?.width || 14;
}

/**
 * One xterm ↔ tmux WebSocket bridge tied to a single DOM container.
 *
 * The constructor performs all the setup synchronously — open the
 * terminal on the container, open the WebSocket, wire up listeners,
 * attach a ResizeObserver. {@link dispose} tears them all down in
 * the same order callers expect: abort listeners first (so the
 * close event doesn't fire stale state into a remounted view),
 * disconnect the observer, dispose the xterm data subscription,
 * close the WS, dispose the terminal.
 */
export class TerminalSession {
  private readonly container: HTMLElement;
  private readonly term: Terminal;
  private readonly fit: TerminalFitAddon;
  private ws: WebSocket;
  private socketCtl = new AbortController();
  private readonly listenerCtl: AbortController;
  private readonly resizeObserver: ResizeObserver;
  private readonly dataDispose: { dispose: () => void };
  private readonly osc52Dispose: { dispose: () => void };
  private readonly onState: ConnectionStateListener;
  private readonly onActivity?: TerminalActivityListener;
  /** Drops xterm's replies to the queries tmux answers, once the runner lists them. */
  private queryReplies: { dispose: () => void } | null = null;
  private codexPalette: CodexTerminalPalette | null;
  private readonly onClipboardRequest?: TerminalClipboardListener;
  private readonly onClipboardAction?: TerminalClipboardAction;
  private hostClipboard: HostClipboardConnection;
  private replayPosition: ReplayPosition | null = null;
  private awaitingAttach = true;
  private catchingUp = false;
  private outputDrain: Promise<void> = Promise.resolve();
  /** Whether this visible, interactive attach may write the local clipboard. */
  private clipboardEnabled: boolean;
  /**
   * Whether to grab keyboard focus when the WS opens. True for a primary
   * interactive surface the user is looking at; false for a secondary attach
   * (the workspace-rail shell) so a background connect never yanks focus off
   * the chat composer. See {@link focus} for the explicit-focus path.
   */
  private focusOnConnect: boolean;
  /** ``performance.now()`` of the last keystroke; gates clipboard writes. */
  private lastUserInputAt = 0;
  /** Guards {@link dispose} so calling it twice is a safe no-op. */
  private disposed = false;
  /**
   * Last ``cols×rows`` actually sent to the server, or ``null`` before the
   * first resize. {@link sendResize} skips a send when the fitted dimensions
   * are unchanged so the WS-open + ResizeObserver double-fire on mount (and a
   * transient re-fit) don't emit a redundant resize — which, on the tmux
   * control transport, would otherwise be an avoidable ``refresh-client -C``.
   */
  private lastSentSize: { cols: number; rows: number } | null = null;
  /** Fractional wheel lines carried across events (see {@link wheelReportPayload}). */
  private wheelPartialLines = 0;
  private readonly imeInput: TerminalImeInput;
  private stickyModifiers: StickyModifiers = { ctrl: "off", alt: "off", shift: "off" };
  private readonly stickyListeners = new Set<(next: StickyModifiers) => void>();
  private readonly queuedBarKeys: (() => void)[] = [];
  private barWriteTimer: ReturnType<typeof setTimeout> | null = null;
  private sendingSoftKey = false;
  private imeAnchor: Detached | null = null;
  /** Start of the tracked one-finger touch, or ``null`` when none is active. */
  private touchStart: { x: number; y: number; canceledMove: boolean } | null = null;
  /** Whether the tracked touch passed the slop gate and owns scrolling. */
  private touchScrolling = false;
  /** Y of the last processed drag step (valid while {@link touchScrolling}). */
  private touchLastY = 0;
  /** Fractional touch lines carried across moves (see {@link touchScrollPayload}). */
  private touchPartialLines = 0;
  private touchSelection: TerminalTouchSelection | null = null;
  /** True for relay endpoints (server always answers ping) or once a pong arrives. */
  private livenessSupported: boolean;
  private livenessProbeSeq = 0;
  private pendingLivenessProbe: {
    id: string;
    promise: Promise<LivenessProbeResult>;
    finish: (result: LivenessProbeResult) => void;
  } | null = null;

  /**
   * Construct, attach to the DOM, and open the WebSocket.
   *
   * :param container: DOM node to mount the xterm Terminal under.
   * :param url: Fully-qualified ``ws(s)://`` URL for the
   *     ``.../resources/terminals/{id}/attach`` endpoint.
   * :param onState: Called with each state transition so React can
   *     render the connecting / closed / error overlay. Invoked
   *     synchronously from WS event handlers.
   * :param onActivity: Called whenever terminal output arrives from the
   *     server. This is a best-effort UI activity signal, not a shell
   *     job-state oracle.
   * :param onInput: Called when user input is sent to the terminal.
   * :param clipboardEnabled: Whether tmux copies may write the local clipboard.
   * :param onClipboardRequest: Authorizes browser selections and validated tmux copies.
   * :param focusOnConnect: Whether to grab keyboard focus on WS-open.
   * :param onFileLink: Handles OSC 8 local-file links inside the app.
   * :param scrollPastEnd: Allow the Shell wheel to raise the live prompt.
   */
  constructor(
    container: HTMLElement,
    url: string,
    onState: ConnectionStateListener,
    isDark = false,
    onActivity?: TerminalActivityListener,
    onInput?: TerminalInputListener,
    clipboardEnabled = true,
    onClipboardRequest?: TerminalClipboardListener,
    focusOnConnect = true,
    adaptCodexPalette = false,
    onFileLink?: TerminalFileLinkListener,
    onClipboardAction?: TerminalClipboardAction,
    assumeLivenessSupport = false,
    scrollPastEnd = false,
  ) {
    this.container = container;
    this.onState = onState;
    this.onActivity = onActivity;
    this.onClipboardAction = onClipboardAction;
    this.livenessSupported = assumeLivenessSupport;
    this.codexPalette = adaptCodexPalette ? new CodexTerminalPalette() : null;
    this.clipboardEnabled = clipboardEnabled;
    this.focusOnConnect = focusOnConnect;
    this.onClipboardRequest = onClipboardRequest;
    // Read the user's code-font preference (Settings → Appearance) at
    // construction; a mid-session change is applied live via setFont(). The
    // xterm.js defaults (15px, no theme) feel out of place inside the app
    // chrome, so an unset family falls back to the shared mono stack.
    const activateLink = (event: MouseEvent, uri: string) =>
      openTerminalLink(event, uri, onFileLink);
    this.term = new Terminal({
      ...terminalFontOptions(readCodeFont()),
      scrollback: 20000,
      cursorBlink: true,
      theme: this.theme(isDark),
      // Keep fixed-color CLI text readable against each cell's background
      // without replacing its syntax palette.
      minimumContrastRatio: 4.5,
      // Opt into xterm's proposed APIs, matching openui's terminal setup.
      allowProposedApi: true,
      // xterm ignores OSC 8 file:// links unless non-HTTP protocols are
      // enabled. openTerminalLink keeps activation safe by consuming local
      // workspace files and refusing every non-HTTP fallback.
      linkHandler: { activate: activateLink, allowNonHttpProtocols: true },
    });
    // Control mode forwards raw pane output. Consume pane OSC 52 so clipboard
    // writes can only arrive through validated tmux `clipboard-write` frames.
    this.osc52Dispose = this.term.parser.registerOscHandler(52, () => true);
    this.fit = new TerminalFitAddon(this.term);
    this.term.loadAddon(this.fit);
    // Turn bare URLs in terminal output into clickable links; xterm alone
    // renders them as plain text.
    this.term.registerLinkProvider(new TerminalLinkProvider(this.term, activateLink));
    this.term.open(container);
    // Load the GPU renderer after open() (it needs the mounted canvas).
    // Falls back to the DOM renderer when WebGL is unavailable.
    loadWebglRenderer(this.term);
    try {
      this.fit.fit();
    } catch (err) {
      console.warn("[terminal-attach] initial fit failed, falling back to 80x24", err);
      this.term.resize(80, 24);
    }

    this.ws = terminalSocket(url, null);
    this.hostClipboard = new HostClipboardConnection(this.ws);

    // AbortController-scoped listeners so the cleanup's ws.close()
    // can't fire stale `close`/`error` events into the next mount —
    // under React StrictMode this otherwise flickers a "Bridge
    // closed" overlay on top of the freshly-connecting terminal.
    this.listenerCtl = new AbortController();
    const { signal } = this.listenerCtl;
    if (scrollPastEnd) attachTerminalScrollPastEnd(container, this.term, signal);

    // Capture browser copy gestures before xterm's own listener can write.
    // Selections and program requests share consent; Ctrl+C stays SIGINT.
    container.addEventListener(
      "copy",
      (event) => {
        const selection = this.term.getSelection();
        if (!selection) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        this.onClipboardRequest?.(selection, event);
      },
      { capture: true, signal },
    );

    container.addEventListener(
      "paste",
      (event) => {
        if (!this.onClipboardAction || !event.clipboardData) return;
        // The browser already supplied the text. Keep xterm from sending a second copy.
        event.preventDefault();
        event.stopImmediatePropagation();
        this.runClipboardAction(
          "paste",
          { enter: false },
          event.clipboardData.getData("text/plain"),
        );
      },
      { capture: true, signal },
    );

    // Fork-only: xterm never sets touch-action, so a vertical finger drag can
    // start a browser pan before the touchmove listener below can claim it.
    // Declaring pan-x pinch-zoom leaves horizontal navigation and pinch zoom
    // to the browser while reserving vertical panning for the terminal's own
    // touch listeners further down.
    if (this.term.element) this.term.element.style.touchAction = "pan-x pinch-zoom";
    container.addEventListener(
      "contextmenu",
      (event) => {
        if (!this.touchSelection?.shouldSuppressContextMenu()) return;
        event.preventDefault();
        event.stopPropagation();
      },
      { capture: true, signal },
    );

    this.listenToSocket();

    const sendInput = (d: string) => {
      onInput?.();
      // Stamp before the readyState guard so clipboard trust still reflects
      // local input during a momentary WebSocket hiccup.
      this.lastUserInputAt = performance.now();
      if (!this.canPaste()) return;
      this.ws.send(INPUT_ENCODER.encode(d));
    };
    this.imeInput = new TerminalImeInput(this.term);
    this.dataDispose = this.term.onData((d) => {
      if (!this.imeInput.consumeData(d)) {
        const input = this.sendingSoftKey ? d : this.applyStickyModifiers(d);
        if (input) sendInput(input);
      }
    });

    const platform = currentShortcutPlatform();
    let keyboardPreferences = readTerminalKeyboardPreferences();
    const refreshKeyboardPreferences = () => {
      keyboardPreferences = readTerminalKeyboardPreferences();
    };
    window.addEventListener(MOBILE_ASSISTANT_CHANGED_EVENT, refreshKeyboardPreferences, { signal });
    window.addEventListener("storage", refreshKeyboardPreferences, { signal });

    const claimedKeys = new Set<string>();
    let claimedKeypress: string | null = null;
    const claimHardwareKeydown = (e: KeyboardEvent, fromWindowCapture = false): boolean => {
      claimedKeypress = null;
      if (this.imeInput.isComposing) return false;
      const action = terminalHardwareKeyAction(
        e,
        keyboardPreferences,
        platform,
        this.onClipboardAction ? { hasSelection: () => Boolean(this.selectedText()) } : undefined,
      );
      if (!action || (fromWindowCapture && !this.imeInput.handleKeyEvent(e))) return false;
      const key = e.code || e.key;
      claimedKeys.add(key);
      claimedKeypress = key;
      e.preventDefault();
      if ("clipboard" in action) {
        if (!e.repeat) this.runClipboardAction(action.clipboard, { enter: false });
      } else if (action.bytes && this.imeInput.beforeSoftKey()) {
        this.touchSelection?.cancel();
        sendInput(action.bytes);
      }
      return true;
    };
    const textarea = this.term.textarea;
    if (textarea) {
      registerTerminalKeydown(textarea, (e) => claimHardwareKeydown(e, true), signal);
      textarea.addEventListener(
        "blur",
        () => {
          claimedKeys.clear();
          claimedKeypress = null;
        },
        { signal },
      );
    }
    this.term.attachCustomKeyEventHandler((e) => {
      const key = e.code || e.key;
      if (e.type === "keyup" && claimedKeys.delete(key)) {
        if (claimedKeypress === key) claimedKeypress = null;
        return false;
      }
      if (e.type === "keypress" && claimedKeypress && (!e.code || e.code === claimedKeypress))
        return false;
      if (!this.imeInput.handleKeyEvent(e)) return false;
      return e.type !== "keydown" || !claimHardwareKeydown(e);
    });

    // Replace xterm's lossy wheel→mouse-report conversion (trackpad deltas
    // are damped and capped to one report per event, which reads as
    // "scrolling doesn't work" on macOS trackpads) with the accumulating
    // synthesis in wheelReportPayload. term.input routes the reports
    // through the normal onData path above, so they hit the WS send and
    // the input-activity bookkeeping like any keystroke.
    this.term.attachCustomWheelEventHandler((e) => {
      const result = wheelReportPayload(
        e,
        {
          mouseTrackingMode: this.term.modes.mouseTrackingMode,
          sgrEncoding: this.sgrMouseEncodingActive(),
        },
        this.screenMetrics(),
        this.wheelPartialLines,
      );
      this.wheelPartialLines = result.partial;
      if (!result.consume) return true;
      if (result.data) this.term.input(result.data, true);
      e.preventDefault();
      return false;
    });

    // xterm has no touch support, so on a phone a finger drag would
    // otherwise leave the view pinned to the live bottom with the
    // scrollback unreachable. Translate one-finger vertical drags into
    // scrollback movement (or SGR wheel reports when the pane program is
    // tracking the mouse), mirroring the wheel path above. Multi-touch
    // (pinch) is left to the browser.
    container.addEventListener(
      "touchstart",
      (e) => {
        if (e.touches.length !== 1) {
          this.resetTouchScroll();
          return;
        }
        this.touchStart = { x: e.touches[0].clientX, y: e.touches[0].clientY, canceledMove: false };
        this.touchScrolling = false;
        this.touchPartialLines = 0;
        this.touchSelection?.start(e.touches[0]);
      },
      { signal },
    );
    container.addEventListener(
      "touchmove",
      (e) => {
        if (this.touchSelection?.move(e)) return;
        if (this.touchStart === null || e.touches.length !== 1) return;
        const touch = e.touches[0];
        if (!this.touchScrolling) {
          // Below slop, the touch can still be a tap or a hold. Past it, the dominant axis wins.
          const dx = Math.abs(touch.clientX - this.touchStart.x);
          const dy = Math.abs(touch.clientY - this.touchStart.y);
          if (Math.max(dx, dy) < TOUCH_SCROLL_SLOP_PX) {
            if (this.touchSelection && e.cancelable) {
              e.preventDefault();
              this.touchStart.canceledMove = true;
            }
            return;
          }
          this.touchSelection?.cancelHold();
          if (dx > dy) {
            this.touchStart = null;
            if (this.touchSelection && e.cancelable) e.preventDefault();
            return;
          }
          // Lock in: the pre-slop travel feeds the first step so the view
          // doesn't visibly "jump the gate".
          this.touchScrolling = true;
          this.touchLastY = this.touchStart.y;
        }
        const result = touchScrollPayload(
          { previousY: this.touchLastY, currentY: touch.clientY, clientX: touch.clientX },
          {
            mouseTrackingMode: this.term.modes.mouseTrackingMode,
            sgrEncoding: this.sgrMouseEncodingActive(),
          },
          this.screenMetrics(),
          this.touchPartialLines,
        );
        // Advance even on an unmeasurable (non-consumed) step so the next
        // measurable one resumes from the current finger position.
        this.touchLastY = touch.clientY;
        this.touchPartialLines = result.partial;
        if (!result.consume) return;
        // The drag is ours — stop the browser from panning ancestors.
        if (e.cancelable) e.preventDefault();
        if (result.data) this.term.input(result.data, true);
        if (result.lines !== 0) this.term.scrollLines(result.lines);
      },
      // Explicitly non-passive so preventDefault() above is honored.
      { passive: false, signal },
    );
    container.addEventListener(
      "touchend",
      (e) => {
        const start = this.touchStart;
        const wasTap = start !== null && !this.touchScrolling && e.touches.length === 0;
        this.touchSelection?.end(e, wasTap);
        // Canceling a small move can suppress xterm's compatibility mousedown.
        if (wasTap && start.canceledMove) this.term.focus();
        this.resetTouchScroll();
      },
      { passive: false, signal },
    );
    container.addEventListener(
      "touchcancel",
      () => {
        this.touchSelection?.cancel();
        this.resetTouchScroll();
      },
      { signal },
    );

    // ResizeObserver fires on any layout-affecting change (window
    // resize, font load, CSS class change). tmux deduplicates same-
    // size events server-side, so no throttle needed here.
    this.resizeObserver = new ResizeObserver(() => this.sendResize());
    this.resizeObserver.observe(container);
  }

  /**
   * Update the terminal's color theme without reconnecting the WebSocket.
   * Safe to call at any point after construction.
   */
  setTheme(isDark: boolean): void {
    this.term.options.theme = this.theme(isDark);
  }

  private theme(isDark: boolean): ITheme {
    const theme = terminalTheme(isDark);
    return this.codexPalette ? codexTerminalTheme(theme, isDark) : theme;
  }

  /** Feed a mobile assistant key or text payload through xterm's normal onData path. */
  sendSoftKey(
    action: MobileAssistantSoftKey,
    data?: string,
    options?: { focus?: boolean; chord?: ShortcutChord },
  ): void {
    if (!this.imeInput.beforeSoftKey()) return;
    let payload = data;
    if (options?.chord) {
      if (
        isArmedModifier(this.stickyModifiers, "cmd") ||
        isArmedModifier(this.stickyModifiers, "win")
      ) {
        this.sendBarChord(options.chord);
        return;
      }
      const modifiers = [...options.chord.modifiers];
      if (this.stickyModifiers.ctrl !== "off") modifiers.push("control");
      if (this.stickyModifiers.alt !== "off" || isArmedModifier(this.stickyModifiers, "opt"))
        modifiers.push("alt");
      if (this.stickyModifiers.shift !== "off") modifiers.push("shift");
      const encoded = terminalDataForChord(
        { ...options.chord, modifiers },
        this.term.modes.applicationCursorKeysMode,
      );
      if (encoded === null && modifiers.length > 0) return;
      payload = encoded ?? payload;
    }
    // Explicit payloads are final; only keyboard data needs the sticky transform.
    this.sendingSoftKey = true;
    try {
      if (payload !== undefined) {
        this.imeInput.sendSoftInput(payload);
      } else {
        this.term.input(
          terminalSoftKeyPayload(action, this.term.modes.applicationCursorKeysMode),
          true,
        );
      }
    } finally {
      this.sendingSoftKey = false;
    }
    if (options?.chord) this.consumeStickyModifiers();
    if (options?.focus !== false) {
      this.term.focus();
    }
  }

  runBarKey(send: () => void, repeat: boolean): void {
    if (this.barWriteTimer === null) send();
    else if (!repeat) this.queuedBarKeys.push(send);
  }

  cancelBarWrites(): void {
    if (this.barWriteTimer !== null) clearTimeout(this.barWriteTimer);
    this.barWriteTimer = null;
    this.queuedBarKeys.length = 0;
  }

  sendBarSequence(send: string, autoEnter: boolean): void {
    this.sendBarOutput(
      resolveSend(send, autoEnter, this.stickyModifiers, this.term.modes.applicationCursorKeysMode),
    );
  }

  sendBarChord(chord: ShortcutChord): void {
    this.sendBarOutput(
      encodeChord(chord, this.stickyModifiers, this.term.modes.applicationCursorKeysMode),
    );
  }

  private sendBarOutput(output: ReturnType<typeof encodeChord>): void {
    if (!this.imeInput.beforeSoftKey()) return;
    this.consumeStickyModifiers();
    if ("clipboard" in output) this.runClipboardAction(output.clipboard, { enter: false });
    if (!("bytes" in output)) return;
    const writes = splitTerminalWrites(output.bytes);
    const writeNext = (index: number) => {
      this.barWriteTimer =
        index + 1 < writes.length
          ? setTimeout(() => writeNext(index + 1), SPLIT_LONE_ESC_MS)
          : null;
      this.sendSoftKey("enter", writes[index], { focus: false });
      while (this.barWriteTimer === null && this.queuedBarKeys.length)
        this.queuedBarKeys.shift()?.();
    };
    writeNext(0);
  }

  setStickyModifiers(next: StickyModifiers): void {
    this.stickyModifiers = next;
    for (const listener of this.stickyListeners) listener(next);
  }

  getStickyModifiers(): StickyModifiers {
    return this.stickyModifiers;
  }

  onStickyConsumed(listener: (next: StickyModifiers) => void): () => void {
    this.stickyListeners.add(listener);
    return () => this.stickyListeners.delete(listener);
  }

  private consumeStickyModifiers(): void {
    const entries = Object.entries(this.stickyModifiers);
    if (!entries.some(([, state]) => state === "once")) return;
    this.setStickyModifiers(
      Object.fromEntries(
        entries.map(([modifier, state]) => [modifier, state === "once" ? "off" : state]),
      ) as StickyModifiers,
    );
  }

  private applyStickyModifiers(data: string): string {
    if (
      !Object.values(this.stickyModifiers).some((state) => state !== "off") ||
      this.imeInput.isComposing ||
      !data
    )
      return data;
    const hasCommand =
      isArmedModifier(this.stickyModifiers, "cmd") || isArmedModifier(this.stickyModifiers, "win");
    const isEscapeOrDelete = data.includes("\x1b") || data.includes("\x7f");
    if (isEscapeOrDelete && (!hasCommand || !chordForSequence(data))) return data;
    const isAsciiCharacter = data.length === 1 && data.charCodeAt(0) < 128;
    const result =
      hasCommand && (isEscapeOrDelete || Array.from(data).length === 1)
        ? encodeTerminalData(data, this.stickyModifiers, this.term.modes.applicationCursorKeysMode)
        : {
            bytes: isAsciiCharacter ? applyTerminalTextModifiers(data, this.stickyModifiers) : data,
          };
    this.consumeStickyModifiers();
    if ("clipboard" in result) this.runClipboardAction(result.clipboard, { enter: false });
    return "bytes" in result ? result.bytes : "";
  }

  runClipboardAction(...args: Parameters<TerminalClipboardAction>): void {
    this.onClipboardAction?.(...args);
  }

  selectedText(): string {
    return this.term.getSelection();
  }

  setTouchSelection(options: TerminalTouchSelectionOptions | null): void {
    const element = this.term.element;
    if (this.disposed || !element || Boolean(options) === Boolean(this.touchSelection)) return;
    this.touchSelection?.dispose();
    this.resetTouchScroll();
    this.touchSelection = options
      ? new TerminalTouchSelection(
          this.term,
          this.container,
          () => this.screenMetrics(),
          () => this.resetTouchScroll(),
          options,
        )
      : null;
    element.style.touchAction = options ? "pinch-zoom" : "pan-x pinch-zoom";
    element.style.setProperty("-webkit-touch-callout", options ? "none" : "");
    element.style.userSelect = options ? "none" : "";
  }

  startTouchSelectionHandle(handle: SelectionHandle, event: TouchEvent): (() => void) | undefined {
    return this.touchSelection?.startHandle(handle, event);
  }

  private resetTouchScroll(): void {
    this.touchStart = null;
    this.touchScrolling = false;
    this.touchPartialLines = 0;
  }

  bufferText(): string {
    return terminalBufferText(this.term.buffer.active);
  }

  canPaste(): boolean {
    return (
      !this.disposed &&
      !this.awaitingAttach &&
      !this.catchingUp &&
      this.ws.readyState === WebSocket.OPEN
    );
  }

  pastesBracketed(): boolean {
    return this.term.modes.bracketedPasteMode;
  }

  paste(text: string, enter: boolean): boolean {
    if (!this.canPaste() || !this.imeInput.beforeSoftKey()) return false;
    this.sendingSoftKey = true;
    try {
      this.term.paste(text);
      if (enter) this.term.input("\r", true);
    } finally {
      this.sendingSoftKey = false;
    }
    return true;
  }

  readHostClipboard(signal: AbortSignal) {
    return this.hostClipboard.read(signal);
  }

  /** Enable clipboard bridging only for the visible, interactive surface. */
  setClipboardEnabled(enabled: boolean): void {
    this.clipboardEnabled = enabled;
  }

  /**
   * Give the terminal keyboard focus. The WS-open handler focuses
   * automatically, but that call is a browser no-op while the surface is
   * hidden (a pre-warmed attach behind the chat view), so the view calls
   * this when the surface is revealed.
   */
  focus(): void {
    this.term.focus();
  }

  /** Remove keyboard focus from the terminal so the system keyboard closes. */
  blur(): void {
    this.term.blur();
  }

  /** Whether the terminal's helper textarea currently owns DOM focus. */
  isFocused(): boolean {
    const active = document.activeElement;
    return Boolean(active && this.term.element?.contains(active));
  }

  /** Paste without Enter, waiting briefly for safe multiline input support. */
  pasteCommand(text: string, onResult: (error: string | null) => void): () => void {
    const command = text.replace(/\r\n/g, "\n").replace(/\n$/, "");
    const hasControlCharacters = Array.from(command).some((char) => {
      const code = char.charCodeAt(0);
      return (code < 32 && code !== 9 && code !== 10) || (code >= 127 && code <= 159);
    });
    if (hasControlCharacters || !this.canPaste()) {
      onResult(
        hasControlCharacters
          ? "This command contains terminal control characters."
          : "The shell is not connected. Nothing was sent.",
      );
      return () => {};
    }
    let finished = false;
    let listener: { dispose: () => void } | undefined;
    let timer: number | undefined;
    const { signal } = this.socketCtl;
    const cancel = () => {
      finished = true;
      listener?.dispose();
      window.clearTimeout(timer);
      signal.removeEventListener("abort", cancel);
    };
    const tryPaste = () => {
      if (
        finished ||
        this.catchingUp ||
        (/[\n\t]/.test(command) && !this.term.modes.bracketedPasteMode)
      )
        return;
      cancel();
      if (!this.canPaste()) {
        onResult("The shell disconnected. Nothing was sent.");
        return;
      }
      this.term.paste(command);
      onResult(null);
    };
    listener = this.term.onWriteParsed(tryPaste);
    timer = window.setTimeout(() => {
      cancel();
      onResult("The shell is not ready to safely paste this command. Nothing was sent.");
    }, 5000);
    signal.addEventListener("abort", cancel, { once: true });
    tryPaste();
    return cancel;
  }

  /**
   * Update the terminal's code font without reconnecting —
   * mirrors {@link setTheme}, mutating options in place. A new glyph size
   * changes the character-cell dimensions, so this re-fits the grid to the
   * container and pushes the resulting cols×rows to tmux via {@link sendResize}
   * (which no-ops the send while the socket is down; the reconnect re-fits on
   * open). An empty family falls back to the shared mono stack. Safe to call at
   * any point after construction.
   */
  setFont(font: CodeFont): void {
    Object.assign(this.term.options, terminalFontOptions(font));
    this.sendResize();
  }

  /**
   * Verify that an open WebSocket still reaches the server/bridge.
   *
   * Resolves ``"closed"`` whenever the socket is disposed or no longer OPEN so
   * the close event's code remains authoritative (never racing a deliberate
   * 4404/4405/4403/1000 close). Resolves ``"dead"`` only when an OPEN socket
   * fails to send or times out waiting for a matching ``pong`` while still
   * OPEN. Concurrent calls coalesce onto one probe. Older direct-attach
   * runners that ignore ``ping`` leave ``livenessSupported`` false so healthy
   * connections are never churned.
   */
  probeLiveness(timeoutMs = LIVENESS_PROBE_TIMEOUT_MS): Promise<LivenessProbeResult> {
    if (this.disposed || this.ws.readyState !== WebSocket.OPEN) {
      return Promise.resolve("closed");
    }
    if (!this.livenessSupported) {
      return Promise.resolve("alive");
    }
    if (this.pendingLivenessProbe !== null) {
      return this.pendingLivenessProbe.promise;
    }
    const id = `probe-${++this.livenessProbeSeq}`;
    let finishProbe: (result: LivenessProbeResult) => void = () => {};
    const promise = new Promise<LivenessProbeResult>((resolve) => {
      let settled = false;
      const timer = setTimeout(
        () =>
          finishProbe(!this.disposed && this.ws.readyState === WebSocket.OPEN ? "dead" : "closed"),
        timeoutMs,
      );
      finishProbe = (result: LivenessProbeResult) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (this.pendingLivenessProbe?.id === id) {
          this.pendingLivenessProbe = null;
        }
        resolve(result);
      };
    });
    this.pendingLivenessProbe = { id, promise, finish: finishProbe };
    try {
      this.ws.send(JSON.stringify({ type: "ping", id }));
    } catch {
      finishProbe(!this.disposed && this.ws.readyState === WebSocket.OPEN ? "dead" : "closed");
    }
    return promise;
  }

  private sendLivenessInitPing(): void {
    if (this.ws.readyState !== WebSocket.OPEN) return;
    try {
      this.ws.send(JSON.stringify({ type: "ping", id: "init" }));
    } catch {
      /* noop */
    }
  }

  private finishLivenessProbe(result: LivenessProbeResult): void {
    this.pendingLivenessProbe?.finish(result);
  }

  /** Move a replay-capable ConPTY attach to a new transport without replacing xterm. */
  reconnect(resolve: () => Promise<{ url: string; isRelay: boolean }>): boolean {
    if (this.disposed || !this.replayPosition) return false;
    this.socketCtl.abort();
    this.finishLivenessProbe("closed");
    this.touchSelection?.cancel();
    this.cancelBarWrites();
    this.hostClipboard.close();
    this.lastUserInputAt = 0;
    this.ws.close();
    const controller = new AbortController();
    this.socketCtl = controller;
    this.awaitingAttach = true;
    this.catchingUp = false;
    this.lastSentSize = null;
    // Messages on the old transport are detached. Drain what xterm already
    // accepted so the new transport starts at the last parsed byte.
    void Promise.all([resolve(), this.outputDrain])
      .then(([{ url, isRelay }]) => {
        if (controller.signal.aborted) return;
        this.ws = terminalSocket(url, this.replayPosition);
        this.hostClipboard = new HostClipboardConnection(this.ws);
        this.livenessSupported = isRelay;
        this.listenToSocket();
      })
      .catch(() => {
        if (!controller.signal.aborted)
          this.onState({ kind: "closed", reason: "Reconnect failed", code: 1006 });
      });
    return true;
  }

  private listenToSocket(): void {
    const socket = this.ws;
    const { signal } = this.socketCtl;
    let legacyConpty = false;
    socket.addEventListener(
      "open",
      () => {
        if (signal.aborted) return;
        this.sendLivenessInitPing();
      },
      { signal },
    );

    // Throttle activity notifications so rapid output (e.g. `yes`, large
    // `cat`) doesn't re-arm the 1.5 s idle timer on every WS frame.
    let lastActivityTs = 0;
    socket.addEventListener(
      "message",
      (ev) => {
        if (signal.aborted) return;
        if (ev.data instanceof ArrayBuffer) {
          const bytes = new Uint8Array(ev.data);
          if (this.awaitingAttach && !this.catchingUp && !legacyConpty && !this.replayPosition) {
            // Legacy tmux can omit the capability frame before its first output.
            this.finishAttach();
          }
          if (!bytes.length) return;
          this.writeSocketOutput(socket, signal, bytes);
          const now = performance.now();
          if (now - lastActivityTs > 300) {
            lastActivityTs = now;
            this.onActivity?.();
          }
        } else if (typeof ev.data === "string") {
          const replay = parseReplayMeta(ev.data);
          if (replay) {
            this.catchingUp = true;
            if (replay.prelude !== null) this.resetOutput(replay.prelude);
            const { epoch, offset, through } = replay;
            const position = { epoch, received: offset, parsed: offset, through };
            this.replayPosition = position;
            if (offset === through) {
              void this.outputDrain.then(() => {
                if (this.replayPosition === position) this.finishReplay(signal);
              });
            }
            return;
          }
          const pongId = parseTerminalPongMessage(ev.data);
          if (pongId !== null) {
            this.livenessSupported = true;
            if (this.pendingLivenessProbe?.id === pongId) {
              this.pendingLivenessProbe.finish("alive");
            }
            return;
          }
          if (this.hostClipboard.receive(ev.data)) return;
          const windowsPty = parseWindowsPtyMessage(ev.data);
          if (windowsPty) {
            legacyConpty = true;
            // ConPTY's resize/reflow contract differs from a POSIX PTY.
            this.term.options.windowsPty = windowsPty;
            this.imeAnchor ??= attachImeHeuristic(this.term);
          } else {
            const text = parseTerminalClipboardMessage(ev.data);
            if (text !== null) this.requestClipboardWrite(text);
          }
          const tmuxAnswers = parseTmuxRepliesMessage(ev.data);
          if (tmuxAnswers !== null) {
            if (this.awaitingAttach && this.replayPosition) {
              this.replayPosition = null;
              this.resetOutput();
            }
            this.queryReplies?.dispose();
            this.queryReplies =
              tmuxAnswers.size > 0 ? suppressRepliesTmuxSends(this.term, tmuxAnswers) : null;
            if (!this.fit.tmuxBacked) {
              this.fit.tmuxBacked = true;
              this.sendResize();
            }
            this.finishAttach();
          }
          // Unknown text frames stay ignored for protocol forward compatibility.
        }
      },
      { signal },
    );

    socket.addEventListener(
      "close",
      (ev) => {
        if (signal.aborted) return;
        this.finishLivenessProbe("closed");
        this.touchSelection?.cancel();
        this.hostClipboard.close();
        this.clearFittedSize();
        this.onState({ kind: "closed", reason: ev.reason || `code ${ev.code}`, code: ev.code });
      },
      { signal },
    );

    socket.addEventListener(
      "error",
      () => {
        if (signal.aborted) return;
        this.finishLivenessProbe("closed");
        this.touchSelection?.cancel();
        this.hostClipboard.close();
        this.onState({ kind: "error" });
      },
      { signal },
    );
  }

  private resetOutput(prelude = ""): void {
    if (this.codexPalette) this.codexPalette = new CodexTerminalPalette();
    // Cancel a partial escape and reset both the screen and parser before replay.
    this.outputDrain = new Promise((resolve) => {
      this.term.write(INPUT_ENCODER.encode(`\x18\x1bc${prelude}`), resolve);
    });
  }

  private finishAttach(): void {
    if (!this.awaitingAttach) return;
    this.awaitingAttach = false;
    this.sendResize();
    if (this.focusOnConnect) this.term.focus();
    this.onState({ kind: "connected" });
  }

  private finishReplay(signal: AbortSignal): void {
    if (signal.aborted || !this.catchingUp || this.ws.readyState !== WebSocket.OPEN) return;
    this.catchingUp = false;
    if (this.awaitingAttach) this.finishAttach();
    else this.sendResize();
  }

  private writeSocketOutput(socket: WebSocket, signal: AbortSignal, bytes: Uint8Array): void {
    if (this.awaitingAttach && !this.catchingUp) {
      // An older runner can ignore the negotiation and send a new full seed.
      this.catchingUp = true;
      if (this.replayPosition) this.resetOutput();
      this.replayPosition = null;
      const output = this.codexPalette?.write(bytes) ?? bytes;
      this.outputDrain = new Promise((resolve) => {
        this.term.write(output, () => {
          resolve();
          this.finishReplay(signal);
        });
      });
      return;
    }
    const output = this.codexPalette?.write(bytes) ?? bytes;
    const replay = this.replayPosition;
    if (!replay) {
      this.term.write(output);
      return;
    }
    const offset = replay.received + bytes.byteLength;
    replay.received = offset;
    this.outputDrain = new Promise((resolve) => {
      this.term.write(output, () => {
        replay.parsed = offset;
        resolve();
        if (!signal.aborted && socket.readyState === WebSocket.OPEN) {
          socket.send(JSON.stringify({ type: "output_ack", offset }));
          if (this.replayPosition === replay && offset >= replay.through) this.finishReplay(signal);
        }
      });
    });
  }

  /**
   * Tear down the bridge. Order matters: abort listeners FIRST so
   * the cleanup's ``ws.close()`` can't fire a stale ``close``
   * event into the next mount.
   *
   * Idempotent: the view disposes the outgoing session explicitly on
   * every re-dial (React 18 ignores callback-ref cleanups), and a
   * future React upgrade would have the ref cleanup call this again.
   */
  dispose(): void {
    if (this.disposed) return;
    this.finishLivenessProbe("closed");
    this.hostClipboard.close();
    this.disposed = true;
    this.touchSelection?.dispose();
    this.cancelBarWrites();
    this.listenerCtl.abort();
    this.socketCtl.abort();
    this.resizeObserver.disconnect();
    this.imeInput.dispose();
    this.imeAnchor?.detach();
    this.clearFittedSize();
    this.dataDispose.dispose();
    this.stickyListeners.clear();
    this.osc52Dispose.dispose();
    this.queryReplies?.dispose();
    try {
      this.ws.close();
    } catch {
      /* noop */
    }
    // term.dispose() tears down the core before its addons, so the WebGL
    // addon skips rebuilding a DOM renderer (which would re-measure every
    // glyph with a forced layout) on the way out.
    this.term.dispose();
  }

  private requestClipboardWrite(text: string): void {
    if (
      !this.clipboardEnabled ||
      !hadRecentTerminalInput(this.lastUserInputAt, performance.now())
    ) {
      return;
    }
    this.onClipboardRequest?.(text);
  }

  /**
   * Whether the pane program requested SGR mouse encoding (``?1006h``).
   *
   * The public ``IModes`` exposes the tracking mode but not the encoding,
   * so this feature-detects xterm's core mouse service. When a pane program
   * requests SGR tracking (for example Claude Code on the control transport),
   * reports are synthesized; otherwise the wheel handler defers to xterm.
   */
  private sgrMouseEncodingActive(): boolean {
    // eslint-disable-next-line no-underscore-dangle
    const core = (this.term as unknown as TerminalCore)._core;
    return core?.coreMouseService?.activeEncoding === "SGR";
  }

  /**
   * Measure the character grid for wheel-report placement, or ``null``
   * when layout isn't available (pre-mount, jsdom). Reads the
   * ``.xterm-screen`` element because the outer container includes
   * padding that would skew the per-cell math.
   */
  private screenMetrics(): WheelScreenMetrics | null {
    const { cols, rows } = this.term;
    const rect = this.term.element?.querySelector(".xterm-screen")?.getBoundingClientRect();
    if (!rect || rect.width <= 0 || rect.height <= 0 || cols <= 0 || rows <= 0) return null;
    return {
      left: rect.left,
      top: rect.top,
      cellWidth: rect.width / cols,
      cellHeight: rect.height / rows,
      cols,
      rows,
    };
  }

  /**
   * Whether the container is laid out. Under a `display:none` ancestor it has no
   * box and the fit addon measures its `100%` width as 100px — a few bogus columns.
   * Browsers without `checkVisibility` fall back to the element's client rects.
   */
  private hasLayoutBox(): boolean {
    if (typeof this.container.checkVisibility === "function") {
      return this.container.checkVisibility();
    }
    return this.container.getClientRects().length > 0;
  }

  /** A closed or disposed session has no fitted size to say. */
  private clearFittedSize(): void {
    delete this.container.dataset.terminalCols;
    delete this.container.dataset.terminalRows;
    delete this.container.dataset.terminalFitReserveWidth;
  }

  private sendResize(): void {
    if (!this.canPaste()) return;
    // Keep the last real size while hidden; the ResizeObserver re-fits once
    // the surface is laid out again.
    if (!this.hasLayoutBox()) return;
    try {
      if (this.touchSelection) this.touchSelection.refit(() => this.fit.fit());
      else this.fit.fit();
    } catch {
      return;
    }
    const { cols, rows } = this.term;
    // The container says its fitted size in cells, so a layout around it can measure in cells.
    this.container.dataset.terminalCols = String(cols);
    this.container.dataset.terminalRows = String(rows);
    this.container.dataset.terminalFitReserveWidth = String(terminalFitReserveWidth(this.term));
    // Skip a no-op resize: the WS-open handler and the ResizeObserver both
    // call this on mount, and a transient re-fit can land the same size. On
    // the control transport an unchanged size is a wasted round-trip (tmux
    // recomputes layout for the new value regardless), so dedupe here.
    if (this.lastSentSize && this.lastSentSize.cols === cols && this.lastSentSize.rows === rows) {
      return;
    }
    this.lastSentSize = { cols, rows };
    this.ws.send(JSON.stringify({ type: "resize", cols, rows }));
  }
}
