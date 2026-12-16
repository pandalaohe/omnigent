import type { CSSProperties } from "react";

export const ADD_COMMENT_BUTTON_CLASS_NAME =
  "flex items-center gap-1.5 rounded-md border border-neutral-900 bg-neutral-900 px-2.5 py-1 text-sm font-medium text-white shadow-md hover:bg-neutral-800 dark:backdrop-blur-xl dark:backdrop-saturate-150 dark:border-border dark:bg-popover dark:text-foreground dark:hover:bg-secondary transition-colors";

/** A fixed selection control stays eight pixels from either viewport edge.
 * The percentage in translateX resolves against the rendered control's width.
 */
export function commentControlPosition(left: number, top: number): CSSProperties {
  return {
    left: 8,
    top,
    transform: `translate(min(${Math.max(0, left - 8)}px, max(0px, calc(100vw - 16px - 100%))), -100%)`,
  };
}
