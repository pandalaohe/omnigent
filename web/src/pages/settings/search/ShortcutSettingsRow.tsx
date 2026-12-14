import { type ComponentPropsWithoutRef, type ReactNode, useRef } from "react";

import type { SettingsEntry } from "./catalog/types";
import type { ShortcutPageGroup, ShortcutPageRow } from "@/lib/shortcuts/shortcutPage";
import { cn } from "@/lib/utils";

import { useSettingsRowReveal } from "./SettingsItem";
import { SETTINGS_HIGHLIGHT_CLASS } from "./settingsReveal";
import { shortcutSettingsEntry } from "./shortcutEntries";

interface ShortcutSettingsRowProps extends Omit<ComponentPropsWithoutRef<"li">, "children"> {
  row?: ShortcutPageRow;
  entry?: SettingsEntry;
  group: Pick<ShortcutPageGroup, "title">;
  children: ReactNode;
}

/** A Keyboard shortcuts row in Settings, which search can reveal and highlight. */
export function ShortcutSettingsRow({
  row,
  entry: suppliedEntry,
  group,
  className,
  children,
  ...rest
}: ShortcutSettingsRowProps) {
  const entry = suppliedEntry ?? shortcutSettingsEntry(row!, group);
  const rowRef = useRef<HTMLLIElement | null>(null);
  useSettingsRowReveal(entry, rowRef);
  return (
    <li
      ref={rowRef}
      data-settings-item={entry.id}
      tabIndex={-1}
      className={cn(
        SETTINGS_HIGHLIGHT_CLASS,
        "focus-visible:outline-2 focus-visible:outline-ring",
        className,
      )}
      {...rest}
    >
      {children}
    </li>
  );
}
