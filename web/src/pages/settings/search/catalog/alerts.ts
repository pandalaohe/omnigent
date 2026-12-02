import { settingsEntry } from "./types";

export const APPROVAL_TIMEOUT_ENTRY = settingsEntry({
  id: "approvals-timeout",
  section: "alerts",
  label: "Approvals & Questions",
  description: "Blocking approval timeouts, stop-on-timeout and async approvals.",
  keywords: ["approval", "approvals", "timeout", "question", "questions", "async"],
});

export const SOUND_ALERTS_ENTRY = settingsEntry({
  id: "sound-alerts",
  section: "alerts",
  label: "Sound alerts",
  description: "Notification sounds, volume, primary device and quiet hours.",
  keywords: ["sound", "audio", "alerts", "notifications", "quiet hours", "volume"],
});

export const ALERTS_SETTINGS = [APPROVAL_TIMEOUT_ENTRY, SOUND_ALERTS_ENTRY] as const;
