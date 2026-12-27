import { CheckIcon } from "lucide-react";

import { formatViewingTargetPath, type ViewingTarget } from "@/lib/activeViewingTarget";
import { cn } from "@/lib/utils";

export interface ComposerViewingChipProps {
  /** Active viewing target; renders nothing when null or disabled. */
  target: ViewingTarget | null;
  included: boolean;
  onToggle: () => void;
  className?: string;
}

export function ComposerViewingChip({
  target,
  included,
  onToggle,
  className,
}: ComposerViewingChipProps) {
  if (!target) return null;
  const path = formatViewingTargetPath(target);
  return (
    <div
      data-testid="composer-viewing-chip-row"
      className={cn("mx-3 mb-2 flex min-w-0 items-center", className)}
    >
      <button
        type="button"
        role="checkbox"
        aria-checked={included}
        aria-label={`Include Viewing: ${path}`}
        title={path}
        onClick={onToggle}
        data-testid="composer-viewing-chip"
        className={cn(
          "inline-flex min-h-6 max-w-full min-w-0 cursor-pointer items-center gap-1.5 rounded-full border border-border/80 px-2.5 py-0.5 text-left text-xs leading-5 shadow-2xs transition-colors hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring",
          included ? "bg-muted/80 text-foreground" : "bg-muted/30 text-muted-foreground",
        )}
      >
        <span
          aria-hidden="true"
          className={cn(
            "flex size-3.5 shrink-0 items-center justify-center rounded-[3px] border",
            included
              ? "border-primary bg-primary text-primary-foreground"
              : "border-muted-foreground",
          )}
        >
          {included && <CheckIcon className="size-3" />}
        </span>
        <span className="min-w-0 wrap-anywhere whitespace-normal">
          <span>Viewing: </span>
          <span className="font-medium">{path}</span>
        </span>
      </button>
    </div>
  );
}
