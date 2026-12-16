import menuKeys from "../../electron/src/menuAcceleratorKeys.json";
import {
  currentShortcutPlatform,
  isShortcutRecordingActive,
  readKeyboardShortcutPreferences,
  resolvedShortcutChords,
  type ShortcutActionId,
} from "./keyboardShortcutPreferences";
import type { DesktopCommandState } from "./nativeBridge";
import { registryPreferenceAction, type ShortcutId } from "./shortcuts/registry";
import { isRegistryPreferenceActionId } from "./shortcuts/registryPreferences";

const MENU_ACTIONS = {
  new_session: "session.new",
  new_terminal: "terminal.new",
  new_browser_tab: "browser.newTab",
  focus_address_bar: "browser.focusAddressBar",
  reopen_closed_tab: "tab.reopen",
  close: "tab.close",
  close_window: "window.close",
  find: "find.open",
  reload: "browser.reload",
  go_back: "history.back",
  go_forward: "history.forward",
  previous_tab: "tab.previous",
  next_tab: "tab.next",
  toggle_pin_session: "session.pin",
  archive_session: "session.archive",
  fork_session: "session.fork",
  open_settings: "settings.open",
  quit: "app.quit",
} satisfies Record<string, ShortcutId>;

const menuActions = new Set(Object.values(MENU_ACTIONS).map(registryPreferenceAction));
menuActions.add("newWindow");

/** Electron accepts these physical codes for application menu accelerators. */
export function menuCanBind(action: ShortcutActionId, code: string): boolean {
  return (
    !menuActions.has(action) ||
    Object.hasOwn(menuKeys, code) ||
    /^(Key[A-Z]|Digit[0-9]|F(?:[1-9]|1\d|2[0-4]))$/.test(code)
  );
}

/** Leave distinct native defaults intact until the user edits or disables their action. */
export function nativeMenuShortcuts(): NonNullable<DesktopCommandState["menuShortcuts"]> {
  const result: NonNullable<DesktopCommandState["menuShortcuts"]> = {};
  const { actions, macWindowsKeyPositions } = readKeyboardShortcutPreferences();
  const platform = currentShortcutPlatform();
  const recording = isShortcutRecordingActive();
  function report(item: string, action: ShortcutActionId | undefined) {
    if (recording) {
      result[item] = null;
      return;
    }
    if (!action) return;
    const preference = actions[action];
    if (preference?.enabled === false) result[item] = null;
    else if (
      preference?.platformOverrides?.[platform] ||
      preference?.common ||
      (macWindowsKeyPositions &&
        platform === "macos" &&
        (isRegistryPreferenceActionId(action) || action === "newWindow"))
    ) {
      const binding = resolvedShortcutChords(action, platform)[0];
      // Never silently leave the old native accelerator active for an unsupported saved key.
      result[item] = binding && menuCanBind(action, binding.code) ? binding : null;
    }
  }
  report("new_window", "newWindow");
  for (const [item, id] of Object.entries(MENU_ACTIONS)) report(item, registryPreferenceAction(id));
  return result;
}
