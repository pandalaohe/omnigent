import { BookmarkIcon } from "lucide-react";

import { CompactShortcutKeys, useShortcutHint } from "@/components/KeyboardShortcut";
import { ComposerMenuTooltip } from "@/components/composer/ComposerControls";
import { Button } from "@/components/ui/button";

export function ComposerPromptSnippetsButton({
  open,
  onOpen,
  disabled = false,
  testIdPrefix = "composer",
}: {
  open: boolean;
  onOpen: () => void;
  disabled?: boolean;
  testIdPrefix?: string;
}) {
  const shortcutHint = useShortcutHint("openPromptSnippets");

  return (
    <ComposerMenuTooltip
      menuOpen={open}
      content={
        <span className="flex items-center gap-2">
          <span>Saved prompts</span>
          {shortcutHint.keys.length > 0 && <CompactShortcutKeys keys={shortcutHint.keys} />}
        </span>
      }
    >
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        className="size-8 mobile-touch-target rounded-lg text-muted-foreground hover:text-foreground data-[state=open]:bg-muted data-[state=open]:text-foreground md:size-7"
        disabled={disabled}
        aria-label="Saved prompts"
        aria-haspopup="dialog"
        aria-expanded={open}
        data-state={open ? "open" : "closed"}
        data-composer-action="snippets"
        data-testid={`${testIdPrefix}-snippets`}
        // Keep the composer's caret/selection intact when opening from the toolbar.
        onMouseDown={(event) => event.preventDefault()}
        onClick={onOpen}
      >
        <BookmarkIcon className="size-4" data-icon-size="16" aria-hidden />
      </Button>
    </ComposerMenuTooltip>
  );
}
