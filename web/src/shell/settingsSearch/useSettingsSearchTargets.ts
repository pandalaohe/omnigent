import { useMemo } from "react";

import { useKeyboardShortcutsVersion } from "@/components/KeyboardShortcut";
import {
  useShortcutPageContext,
  useShortcutPageGroups,
} from "@/components/KeyboardShortcutsDialog";
import { offersAnyHarness, useCuratedOutHarnesses } from "@/hooks/useCuratedOutHarnesses";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  buildMergedShortcutGroups,
  effectiveShortcutPageGroups,
  mergedChordMatcher,
} from "@/pages/settings/mergedShortcuts";
import { SETTINGS_ENTRIES } from "@/pages/settings/search/catalog";
import {
  type SettingsSearchMatcher,
  type SettingsSearchTarget,
  settingsSearchTargets,
  textMatcher,
} from "@/pages/settings/search/settingsSearchIndex";
import {
  editableShortcutSettingsEntry,
  shortcutSettingsEntries,
} from "@/pages/settings/search/shortcutEntries";
import { useSettingsAvailability } from "@/pages/settings/search/useSettingsAvailability";
import { currentShortcutEnvironment, type ShortcutId } from "@/lib/shortcuts/registry";
import type { ShortcutPageRow } from "@/lib/shortcuts/shortcutPage";
import {
  type SettingsNavItem,
  type SettingsSectionId,
  useSettingsNavGroups,
} from "@/shell/settingsNav";

export interface SettingsSearchTargets {
  targets: SettingsSearchTarget[];
  /** The sections that show here, by id, for their icons. */
  sections: ReadonlyMap<SettingsSectionId, SettingsNavItem>;
  /** The live page row behind each shortcut target, for its key caps. */
  shortcutRows: ReadonlyMap<ShortcutId, ShortcutPageRow>;
  /** The matchers to rank by here, a typed chord matched as this environment's hotkeys are. */
  matchers: readonly SettingsSearchMatcher[];
}

/**
 * What Settings search can find here: the catalog's rows and the Keyboard shortcuts page's rows,
 * limited to sections this deploy and device show and rows available to this viewer. A harness
 * the deployment curates out has no rows, as Settings shows it no page.
 */
export function useSettingsSearchTargets(): SettingsSearchTargets {
  const shortcutsVersion = useKeyboardShortcutsVersion();
  const curatedOut = useCuratedOutHarnesses();
  const groups = useSettingsNavGroups(offersAnyHarness(curatedOut));
  const mobile = useIsMobileViewport();
  const availability = useSettingsAvailability();
  const shortcutGroups = useShortcutPageGroups();
  const shortcutContext = JSON.stringify(useShortcutPageContext());
  // A string, so the results rebuild only when a field of the environment changes.
  const environment = currentShortcutEnvironment();
  const mac = environment.mac;
  const native = environment.native;
  const desktopMenu = environment.desktopMenu;
  const goMenu = environment.goMenu;
  const submitWithModEnter = environment.submitWithModEnter;
  return useMemo(() => {
    void shortcutsVersion;
    const sections = new Map(
      groups
        .flatMap((group) => group.items)
        .filter((item) => !(mobile && item.hideOnMobile))
        .map((item) => [item.id, item] as const),
    );
    const entries = SETTINGS_ENTRIES.filter((entry) => {
      const harness = entry.harness;
      return harness === undefined || !curatedOut.has(harness);
    });
    const resolvedEnvironment = { mac, native, desktopMenu, goMenu, submitWithModEnter };
    const page = JSON.parse(shortcutContext) as ReturnType<typeof useShortcutPageContext>;
    const defaultContext = { submitWithModEnter, nativeShell: native, desktopMenu, goMenu, page };
    const mergedPageGroups = effectiveShortcutPageGroups(shortcutGroups, {
      environment: resolvedEnvironment,
      defaultContext,
    });
    const forkOnlyEntries = buildMergedShortcutGroups(shortcutGroups, page).flatMap((group) =>
      group.items.flatMap((item) =>
        item.kind === "editable" && item.shortcutId === undefined
          ? [editableShortcutSettingsEntry(item.actionId, group.label)]
          : [],
      ),
    );
    const targets = settingsSearchTargets(
      [...entries, ...shortcutSettingsEntries(mergedPageGroups), ...forkOnlyEntries],
      [...sections.values()].map((item) => ({ id: item.id, label: item.label })),
      availability,
    );
    const shortcutRows = new Map(
      mergedPageGroups.flatMap((group) => group.items.map((row) => [row.shortcutId, row] as const)),
    );
    const matchers: readonly SettingsSearchMatcher[] = [
      mergedChordMatcher(resolvedEnvironment, new Set(shortcutRows.keys()), defaultContext),
      textMatcher,
    ];
    return { targets, sections, shortcutRows, matchers };
  }, [
    shortcutsVersion,
    curatedOut,
    groups,
    mobile,
    availability,
    shortcutGroups,
    shortcutContext,
    mac,
    native,
    desktopMenu,
    goMenu,
    submitWithModEnter,
  ]);
}
