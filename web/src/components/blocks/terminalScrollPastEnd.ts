import type { Terminal } from "@xterm/xterm";

/** Attach to an opened terminal in a clipped, fitted container. */
export function attachTerminalScrollPastEnd(
  container: HTMLElement,
  term: Terminal,
  signal: AbortSignal,
): void {
  const screen = term.element?.querySelector<HTMLElement>(".xterm-screen");
  if (!screen) return;

  let offset = 0;
  const setOffset = (next: number) => {
    if (next === offset) return;
    offset = next;
    screen.style.translate = next === 0 ? "" : `0 ${-next}px`;
  };
  const atLiveBottom = () => {
    const buffer = term.buffer.active;
    return (
      buffer.type === "normal" &&
      buffer.viewportY === buffer.baseY &&
      term.modes.mouseTrackingMode === "none"
    );
  };
  const rowHeight = () => screen.getBoundingClientRect().height / term.rows;
  // Cursor Y is zero-based. Keep one complete row above it when space allows.
  const maxOffset = (height: number) => Math.max(0, term.buffer.active.cursorY - 1) * height;
  const keepCursorVisible = () => {
    if (offset > 0) setOffset(atLiveBottom() ? Math.min(offset, maxOffset(rowHeight())) : 0);
  };
  term.onScroll(keepCursorVisible);
  term.onWriteParsed(keepCursorVisible);
  term.onResize(keepCursorVisible);
  // Font metrics can change the screen size without a terminal grid resize.
  const screenObserver = new ResizeObserver(keepCursorVisible);
  screenObserver.observe(screen);
  signal.addEventListener("abort", () => screenObserver.disconnect(), { once: true });

  container.addEventListener(
    "wheel",
    (event) => {
      const { deltaMode, deltaX, deltaY } = event;
      if (
        deltaY === 0 ||
        Math.abs(deltaX) > Math.abs(deltaY) ||
        event.shiftKey ||
        event.ctrlKey ||
        event.metaKey ||
        !atLiveBottom() ||
        (deltaY < 0 && offset === 0)
      )
        return;

      const height = rowHeight();
      const step =
        deltaMode === WheelEvent.DOM_DELTA_PAGE
          ? height * term.rows
          : deltaMode === WheelEvent.DOM_DELTA_LINE
            ? height
            : 1;
      const next = Math.min(maxOffset(height), Math.max(0, offset + deltaY * step));
      if (next === 0 && offset === 0) return;

      // Move the screen and its caret helpers inside the original xterm
      // root so the exposed area still focuses xterm and the scrollbar stays put.
      setOffset(next);
      event.preventDefault();
      event.stopPropagation();
    },
    { capture: true, passive: false, signal },
  );
}
