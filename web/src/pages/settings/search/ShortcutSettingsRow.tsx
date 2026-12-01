import { type ComponentPropsWithoutRef, type ReactNode, useRef } from "react";

import type { ShortcutPageGroup, ShortcutPageRow } from "@/lib/shortcuts/shortcutPage";
import { cn } from "@/lib/utils";

import { useSettingsRowReveal } from "./SettingsItem";
import { SETTINGS_HIGHLIGHT_CLASS } from "./settingsReveal";
import { shortcutSettingsEntry } from "./shortcutEntries";

interface ShortcutSettingsRowProps extends Omit<ComponentPropsWithoutRef<"li">, "children"> {
  row: ShortcutPageRow;
  group: Pick<ShortcutPageGroup, "title">;
  children: ReactNode;
}

/** A Keyboard shortcuts row in Settings, which search can reveal and highlight. */
export function ShortcutSettingsRow({
  row,
  group,
  className,
  children,
  ...rest
}: ShortcutSettingsRowProps) {
  const entry = shortcutSettingsEntry(row, group);
  const rowRef = useRef<HTMLLIElement | null>(null);
  useSettingsRowReveal(entry, rowRef);
  return (
    <li
      ref={rowRef}
      data-settings-item={entry.id}
      className={cn(SETTINGS_HIGHLIGHT_CLASS, className)}
      {...rest}
    >
      {children}
    </li>
  );
}
