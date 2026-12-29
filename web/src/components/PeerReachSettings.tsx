import { useId } from "react";

import { SettingsFormGrid, SettingsFormRow } from "@/components/SettingsFields";
import { interfaceText } from "@/lib/interfaceText";
import type { PeerReachPreferences } from "@/lib/peerReach";
import { SESSION_PEER_REACH_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";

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
          label={interfaceText("peerReachChildLabel")}
          htmlFor={childId}
          description={interfaceText("peerReachChildDescription")}
          descriptionId={childNoteId}
        >
          <select
            id={childId}
            {...settingsControlProps(SESSION_PEER_REACH_ENTRY, "childPeerReach")}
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
            <option value="none">{interfaceText("peerReachChildNone")}</option>
            <option value="tree">{interfaceText("peerReachChildTree")}</option>
            <option value="project">{interfaceText("peerReachChildProject")}</option>
            <option value="owner">{interfaceText("peerReachChildOwner")}</option>
          </select>
        </SettingsFormRow>
        <SettingsFormRow
          kind="block"
          label={interfaceText("peerReachCrossTreeLabel")}
          htmlFor={directionId}
          description={interfaceText("peerReachCrossTreeDescription")}
          descriptionId={directionNoteId}
        >
          <select
            id={directionId}
            {...settingsControlProps(SESSION_PEER_REACH_ENTRY, "crossTreeInitiator")}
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
            <option value="none">{interfaceText("peerReachCrossTreeNone")}</option>
            <option value="parent">{interfaceText("peerReachCrossTreeParent")}</option>
            <option value="child">{interfaceText("peerReachCrossTreeChild")}</option>
            <option value="both">{interfaceText("peerReachCrossTreeBoth")}</option>
          </select>
        </SettingsFormRow>
      </SettingsFormGrid>
      {ordinaryOnly && (
        <p className="mt-3 text-sm text-muted-foreground">
          {interfaceText("peerReachOrdinaryOnlyNote")}
        </p>
      )}
    </div>
  );
}
