import { useId } from "react";
import { AlertTriangleIcon } from "lucide-react";
import { HelpTip } from "@/components/HelpTip";
import { cn } from "@/lib/utils";
import type { ArchiveWorktreeMode } from "@/lib/archiveWorktreePreferences";
import {
  ARCHIVE_WORKTREE_TIER_LABELS,
  type DELETE_WORKTREES_ON_ARCHIVE_ENTRY,
} from "@/pages/settings/search/catalog/git";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

const TIER_DESCRIPTIONS = {
  never: "Keep every worktree directory.",
  green_only: "Remove clean worktrees and their rebuildable local files.",
  yellow_too: "Also remove other ignored local files. These files will be lost.",
} satisfies Record<ArchiveWorktreeMode, string>;
const TIERS = ["never", "green_only", "yellow_too"] as const;

export function ArchiveWorktreeTierChoices({
  mode,
  onChange,
  disabled = false,
  name,
  settingsEntry,
}: {
  mode: ArchiveWorktreeMode;
  onChange: (mode: ArchiveWorktreeMode) => void;
  disabled?: boolean;
  name?: string;
  settingsEntry?: typeof DELETE_WORKTREES_ON_ARCHIVE_ENTRY;
}) {
  const id = useId();
  return (
    <div className="flex flex-wrap gap-2" role="radiogroup" aria-label="Worktrees on archive">
      {TIERS.map((value) => (
        <div
          key={value}
          className={cn(
            "flex min-h-11 cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 text-ui md:min-h-9",
            mode === value ? "border-foreground bg-primary/5" : "border-border",
            value === "yellow_too" && "text-destructive",
            disabled && "cursor-not-allowed opacity-60",
          )}
        >
          <input
            id={`${id}-${value}`}
            type="radio"
            name={name ?? id}
            value={value}
            checked={mode === value}
            disabled={disabled}
            onChange={() => onChange(value)}
            className="accent-primary"
            {...(settingsEntry ? settingsControlProps(settingsEntry, value) : {})}
          />
          {value === "yellow_too" && (
            <AlertTriangleIcon aria-hidden="true" className="size-4 shrink-0" />
          )}
          <label htmlFor={`${id}-${value}`} className="cursor-inherit">
            {ARCHIVE_WORKTREE_TIER_LABELS[value]}
          </label>
          <HelpTip label={`About ${ARCHIVE_WORKTREE_TIER_LABELS[value]}`}>
            {TIER_DESCRIPTIONS[value]}
          </HelpTip>
        </div>
      ))}
    </div>
  );
}
