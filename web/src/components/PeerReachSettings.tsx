import { useId } from "react";

import { SettingsFormGrid, SettingsFormRow } from "@/components/SettingsFields";
import type { PeerReachPreferences } from "@/lib/peerReach";

const selectClass =
  "min-h-11 w-full rounded-md border border-input bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50 @[40rem]/settings:w-64";

export function PeerReachSettings({
  preferences,
  disabled,
  onChange,
  ordinaryOnly = false,
}: {
  preferences: PeerReachPreferences;
  disabled: boolean;
  onChange: (patch: Partial<PeerReachPreferences>) => void;
  ordinaryOnly?: boolean;
}) {
  const childId = useId();
  const directionId = useId();
  const childNoteId = useId();
  const directionNoteId = useId();

  return (
    <div className="@container/settings">
      <SettingsFormGrid className="gap-y-4">
        <SettingsFormRow
          kind="block"
          label="Between child sessions"
          htmlFor={childId}
          description="A top-level session includes child sessions at every level below it."
          descriptionId={childNoteId}
        >
          <select
            id={childId}
            aria-describedby={childNoteId}
            className={selectClass}
            value={preferences.childPeerReach}
            disabled={disabled}
            onChange={(event) => {
              const value = event.target.value;
              if (
                value === "none" ||
                value === "tree" ||
                value === "project" ||
                value === "owner"
              ) {
                onChange({ childPeerReach: value });
              }
            }}
          >
            <option value="none">Don’t allow</option>
            <option value="tree">Under the same top-level session</option>
            <option value="project">In the same project</option>
            <option value="owner">All child sessions with the same owner</option>
          </select>
        </SettingsFormRow>
        <SettingsFormRow
          kind="block"
          label="Parent and child sessions in different trees"
          htmlFor={directionId}
          description="The two sessions belong to different top-level sessions. Recipients can reply in the original conversation."
          descriptionId={directionNoteId}
        >
          <select
            id={directionId}
            aria-describedby={directionNoteId}
            className={selectClass}
            value={preferences.crossTreeInitiator}
            disabled={disabled}
            onChange={(event) => {
              const value = event.target.value;
              if (value === "none" || value === "parent" || value === "child" || value === "both") {
                onChange({ crossTreeInitiator: value });
              }
            }}
          >
            <option value="none">Don’t allow</option>
            <option value="parent">Only the parent can start</option>
            <option value="child">Only the child can start</option>
            <option value="both">Either can start</option>
          </select>
        </SettingsFormRow>
      </SettingsFormGrid>
      {ordinaryOnly && (
        <p className="mt-3 text-sm text-muted-foreground">
          Ordinary messages can start conversations. With one-way messaging, you can reply only
          where replies can be linked to the original message.
        </p>
      )}
    </div>
  );
}
