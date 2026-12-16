import { settingsEntry } from "./types";

export const SKILL_INVENTORY_ENTRY = settingsEntry({
  id: "skill-inventory",
  section: "skills",
  label: "Skills",
  description: "Browse the skill locations scanned on the selected host.",
  keywords: ["inventory", "locations", "symlinks"],
  parts: { host: "Host", project: "Project", agent: "Agent" },
  presence: {
    host: { states: ["has hosts"] },
    project: { states: ["has projects"] },
    agent: { states: ["has agents"] },
  },
  focus: "host",
});
