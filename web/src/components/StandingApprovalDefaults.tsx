import { useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { HelpTip } from "@/components/HelpTip";
import { Input } from "@/components/ui/input";
import { useSessionCollabPreferences } from "@/hooks/useSessionCollabPreferences";
import {
  readSessionCollabPreferences,
  STANDING_APPROVAL_ITEM_MAX_CHARS,
  STANDING_APPROVAL_MAX_KINDS,
  writeSessionCollabPreferences,
} from "@/lib/sessionCollabPreferences";
import { STANDING_APPROVAL_DEFAULTS_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

const KINDS = [
  { key: "install", label: "Install", part: "presetInstall" },
  { key: "merge", label: "Merge", part: "presetMerge" },
  { key: "release", label: "Release", part: "presetRelease" },
  { key: "answer-child-approvals", label: "Answer child approvals", part: "presetChildApprovals" },
] as const;

export function StandingApprovalDefaults() {
  const actionId = useId();
  const preferences = useSessionCollabPreferences();
  const [extra, setExtra] = useState("");
  const [error, setError] = useState<string | null>(null);
  const kinds = preferences.standingPassDefault;
  const update = (next: string[]) => {
    writeSessionCollabPreferences({ ...readSessionCollabPreferences(), standingPassDefault: next });
    setError(null);
  };
  const add = () => {
    const kind = extra.trim().replace(/\s+/g, " ");
    if (!kind || [...extra].length > STANDING_APPROVAL_ITEM_MAX_CHARS) {
      setError(`Enter a kind with 1–${STANDING_APPROVAL_ITEM_MAX_CHARS} characters.`);
      return;
    }
    if (!kinds.includes(kind) && kinds.length >= STANDING_APPROVAL_MAX_KINDS) {
      setError(`Use at most ${STANDING_APPROVAL_MAX_KINDS} kinds.`);
      return;
    }
    update([...new Set([...kinds, kind])]);
    setExtra("");
  };
  return (
    <div className="space-y-3" data-testid="standing-approval-defaults">
      <div className="flex items-center gap-1.5 text-ui font-medium">
        Standing approval
        <HelpTip label="About Standing approval" className="size-11 md:size-4">
          Omnigent adds the selected actions to a new parent session&apos;s instructions as plain
          text, and its children read them. The agent decides by that text: it answers no Claude or
          Codex permission prompt and no policy. A project can remove an action, and a parent can
          lose or gain one for itself. Changes affect new sessions only.
        </HelpTip>
      </div>
      <p className="text-sm text-muted-foreground">
        Selected: the parent goes ahead. Others: it asks first.
      </p>
      <div className="flex flex-wrap gap-2">
        {KINDS.map(({ key, label, part }) => (
          <Button
            key={key}
            type="button"
            size="sm"
            variant={kinds.includes(key) ? "secondary" : "outline"}
            aria-pressed={kinds.includes(key)}
            disabled={!kinds.includes(key) && kinds.length >= 32}
            {...settingsControlProps(STANDING_APPROVAL_DEFAULTS_ENTRY, part)}
            onClick={() =>
              update(kinds.includes(key) ? kinds.filter((kind) => kind !== key) : [...kinds, key])
            }
          >
            {label}
          </Button>
        ))}
      </div>
      {kinds
        .filter((kind) => !KINDS.some((entry) => entry.key === kind))
        .map((kind) => (
          <div
            key={kind}
            className="flex min-w-0 items-center justify-between gap-2 rounded-md bg-muted px-3 py-2 text-sm"
          >
            <span className="min-w-0 break-words">{kind}</span>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              {...settingsControlProps(STANDING_APPROVAL_DEFAULTS_ENTRY, "removeCustom", {
                runtime: kind,
              })}
              onClick={() => update(kinds.filter((value) => value !== kind))}
            >
              Remove this approval kind
            </Button>
          </div>
        ))}
      <div className="flex flex-wrap items-end gap-2">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5">
            <label htmlFor={actionId} className="text-ui font-medium">
              Another action
            </label>
            <HelpTip label="About Another action" className="size-11 md:size-4">
              <table className="w-full table-fixed text-left">
                <colgroup>
                  <col style={{ width: "40%" }} />
                  <col style={{ width: "60%" }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>Write</th>
                    <th>The agent reads</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td className="pr-2 align-top">run local checks</td>
                    <td>Go ahead with local checks.</td>
                  </tr>
                  <tr>
                    <td className="pr-2 align-top">update docs</td>
                    <td>Go ahead with documentation updates.</td>
                  </tr>
                </tbody>
              </table>
              <p className="mt-2">
                Use an action your agent understands, up to {STANDING_APPROVAL_ITEM_MAX_CHARS}{" "}
                characters. Select at most {STANDING_APPROVAL_MAX_KINDS} actions.
              </p>
            </HelpTip>
          </div>
          <Input
            id={actionId}
            className="mt-1"
            {...settingsControlProps(STANDING_APPROVAL_DEFAULTS_ENTRY, "anotherAction")}
            value={extra}
            onChange={(event) => setExtra(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                add();
              }
            }}
            placeholder="e.g. run local checks"
          />
        </div>
        <Button
          type="button"
          variant="outline"
          {...settingsControlProps(STANDING_APPROVAL_DEFAULTS_ENTRY, "addKind")}
          onClick={add}
        >
          Add kind
        </Button>
      </div>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}
