import { useEffect } from "react";

const escapeLayers = "[role=menu],[role=listbox],[data-slot=popover-content]";
const visibleLayer = (layer: Element) =>
  layer.getClientRects().length > 0 && !layer.closest("[aria-hidden=true],[inert]");

export function ignoreBoardKey(event: KeyboardEvent): boolean {
  const editing = event
    .composedPath()
    .some(
      (node) =>
        node instanceof Element &&
        (node.matches(
          "input,textarea,select,[role=textbox],[contenteditable]:not([contenteditable=false])",
        ) ||
          (node instanceof HTMLElement && node.isContentEditable)),
    );
  return (
    event.defaultPrevented ||
    event.isComposing ||
    event.altKey ||
    event.ctrlKey ||
    event.metaKey ||
    (editing && event.key !== "Escape") ||
    Array.from(document.querySelectorAll("dialog[open],[role=dialog],[role=alertdialog]")).some(
      visibleLayer,
    ) ||
    (event.key === "Escape" &&
      (event.composedPath().some((node) => node instanceof Element && node.matches(escapeLayers)) ||
        Array.from(document.querySelectorAll(escapeLayers)).some(visibleLayer)))
  );
}

export function useBoardKeyboard(
  shortcuts: Record<string, (() => void) | undefined>,
  enabled = true,
) {
  useEffect(() => {
    if (!enabled) return;
    const listener = (event: KeyboardEvent) => {
      const action = Object.hasOwn(shortcuts, event.key) ? shortcuts[event.key] : undefined;
      if (!action || ignoreBoardKey(event)) return;
      event.preventDefault();
      action();
    };
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, [enabled, shortcuts]);
}
