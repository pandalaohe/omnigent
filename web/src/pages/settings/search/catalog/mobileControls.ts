import { settingsEntry } from "./types";

export const MOBILE_CONTROLS_ENTRY = settingsEntry({
  id: "mobile-controls",
  section: "mobile-controls",
  label: "Mobile controls",
  description: "Customize the terminal key bar in the phone layout.",
  keywords: ["mobile", "phone", "touch", "terminal", "key bar", "keys"],
});

export const MOBILE_CONTROLS_SETTINGS = [MOBILE_CONTROLS_ENTRY] as const;
