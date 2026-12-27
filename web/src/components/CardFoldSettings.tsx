import { NumericField, SettingRow } from "@/components/SettingsFields";
import { Switch } from "@/components/ui/switch";
import { cardFoldPreferences, MAX_CARD_LINES, MIN_CARD_LINES } from "@/lib/cardFoldPreferences";
import { CARD_FOLD_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { SettingsEntryLabel } from "@/pages/settings/search/SettingsItem";
import { SettingsOwner } from "@/pages/settings/search/settingsOwnership";

function CardFoldRow({ kind }: { kind: keyof typeof cardFoldPreferences }) {
  const preference = cardFoldPreferences[kind];
  const enabled = preference.enabled.use();
  const lines = preference.lines.use();
  const linePart = `${kind}Lines` as const;
  const labels = CARD_FOLD_ENTRY.parts;

  return (
    <>
      <SettingRow label={labels[kind]}>
        <Switch
          {...settingsControlProps(CARD_FOLD_ENTRY, kind)}
          checked={enabled}
          onCheckedChange={preference.enabled.write}
        />
      </SettingRow>
      {enabled && (
        <SettingRow label={labels[linePart]} indent={1}>
          <NumericField
            ariaLabel={labels[linePart]}
            min={MIN_CARD_LINES}
            max={MAX_CARD_LINES}
            disabled={false}
            value={lines}
            onCommit={preference.lines.write}
          />
        </SettingRow>
      )}
    </>
  );
}

export function CardFoldSettings() {
  return (
    <section className="flex flex-col gap-3">
      <SettingsEntryLabel entry={CARD_FOLD_ENTRY} />
      <SettingsOwner entry={CARD_FOLD_ENTRY} part="questionLines">
        <CardFoldRow kind="question" />
      </SettingsOwner>
      <SettingsOwner entry={CARD_FOLD_ENTRY} part="approvalLines">
        <CardFoldRow kind="approval" />
      </SettingsOwner>
    </section>
  );
}
