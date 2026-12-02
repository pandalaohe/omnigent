/**
 * Compact composer chip surfacing the active Files place (`Viewing: <path>`)
 * with an explicit one-message dismiss control (`✕`).
 */

import { EyeIcon, XIcon } from "lucide-react";

import { formatViewingTargetPath, type ViewingTarget } from "@/lib/activeViewingTarget";
import { cn } from "@/lib/utils";

export interface ComposerViewingChipProps {
  /** Active viewing target; renders nothing when null or disabled. */
  target: ViewingTarget | null;
  /** Exclude the viewing marker from the next outgoing message only. */
  onDismiss: () => void;
  className?: string;
}

export function ComposerViewingChip({ target, onDismiss, className }: ComposerViewingChipProps) {
  if (!target) return null;
  const path = formatViewingTargetPath(target);
  return (
    <div
      data-testid="composer-viewing-chip-row"
      className={cn("mx-3 mb-2 flex min-w-0 items-center", className)}
    >
      <span
        data-testid="composer-viewing-chip"
        className="inline-flex max-w-full min-w-0 items-center gap-1.5 rounded-full border border-border/80 bg-muted/80 px-2.5 py-0.5 text-xs leading-5 text-muted-foreground shadow-2xs"
      >
        <EyeIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span className="min-w-0 truncate" title={path}>
          <span>Viewing: </span>
          <span className="font-medium text-foreground">{path}</span>
        </span>
        <button
          type="button"
          onClick={onDismiss}
          data-testid="composer-viewing-dismiss"
          aria-label={`Remove Viewing: ${path} for this message`}
          title="Don't include for this message"
          className="ml-0.5 inline-flex size-4 shrink-0 cursor-pointer items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-background/80 hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring"
        >
          <XIcon className="size-3" aria-hidden="true" />
        </button>
      </span>
    </div>
  );
}
