import { PlusIcon, Trash2Icon } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { interfaceText } from "@/lib/interfaceText";
import type { WorktreeSetupStep } from "@/lib/worktreeSetup";

export type WorktreeSetupDraft = WorktreeSetupStep & { key: number };

interface WorktreeSetupFieldsProps {
  value: WorktreeSetupDraft[];
  onChange: (steps: WorktreeSetupDraft[]) => void;
  disabled: boolean;
}

export function WorktreeSetupFields({ value, onChange, disabled }: WorktreeSetupFieldsProps) {
  return (
    <fieldset disabled={disabled} className="grid min-w-0 gap-2">
      <legend className="mb-2 font-medium text-ui">{interfaceText("worktreeSetupTitle")}</legend>
      <p className="text-muted-foreground text-ui">{interfaceText("worktreeSetupHint")}</p>
      {value.map((step) => (
        <div key={step.key} className="grid min-w-0 grid-cols-[1fr_auto] items-end gap-2">
          <div className="grid min-w-0 gap-2 sm:grid-cols-2">
            <label className="grid min-w-0 gap-1 text-ui">
              {interfaceText("worktreeSetupMarker")}
              <Input
                className="font-mono"
                value={step.marker}
                placeholder="web/node_modules"
                onChange={(event) =>
                  onChange(
                    value.map((row) =>
                      row.key === step.key ? { ...row, marker: event.target.value } : row,
                    ),
                  )
                }
              />
            </label>
            <label className="grid min-w-0 gap-1 text-ui">
              {interfaceText("worktreeSetupCommand")}
              <Input
                className="font-mono"
                value={step.command}
                placeholder="pnpm install"
                onChange={(event) =>
                  onChange(
                    value.map((row) =>
                      row.key === step.key ? { ...row, command: event.target.value } : row,
                    ),
                  )
                }
              />
            </label>
          </div>
          <Button
            type="button"
            size="icon"
            variant="ghost"
            aria-label={interfaceText("worktreeSetupRemove")}
            onClick={() => onChange(value.filter((row) => row.key !== step.key))}
          >
            <Trash2Icon />
          </Button>
        </div>
      ))}
      <Button
        type="button"
        size="sm"
        variant="outline"
        className="justify-self-start"
        onClick={() =>
          onChange([...value, { key: (value.at(-1)?.key ?? -1) + 1, marker: "", command: "" }])
        }
      >
        <PlusIcon />
        {interfaceText("worktreeSetupAdd")}
      </Button>
    </fieldset>
  );
}
