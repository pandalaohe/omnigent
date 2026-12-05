import { useEffect } from "react";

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
    editing ||
    Array.from(document.querySelectorAll("dialog[open],[role=dialog],[role=alertdialog]")).some(
      (dialog) =>
        dialog.getClientRects().length > 0 && !dialog.closest("[aria-hidden=true],[inert]"),
    )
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
    document.addEventListener("keydown", listener);
    return () => document.removeEventListener("keydown", listener);
  }, [enabled, shortcuts]);
}
