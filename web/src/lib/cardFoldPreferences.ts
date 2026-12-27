import { createStoredPreference } from "./storedChoicePreference";

export const MIN_CARD_LINES = 1;
export const MAX_CARD_LINES = 100;

function cardPreferences(kind: "question" | "approval", enabled: boolean, lines: number) {
  return {
    enabled: createStoredPreference<boolean>(
      `omnigent:${kind}-card-fold`,
      (value) => (value === "true" || value === "false" ? value === "true" : undefined),
      enabled,
    ),
    lines: createStoredPreference<number>(
      `omnigent:${kind}-card-lines`,
      (value) => {
        const count = Number(value);
        return /^\d+$/.test(value) && count >= MIN_CARD_LINES && count <= MAX_CARD_LINES
          ? count
          : undefined;
      },
      lines,
    ),
  };
}

export const cardFoldPreferences = {
  question: cardPreferences("question", false, 18),
  approval: cardPreferences("approval", true, 10),
};
