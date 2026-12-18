import { describe, expect, it } from "vitest";
import { shellCommandLanguages, shellForCommandLanguage } from "./ShellCommandContext";

describe("shell command languages", () => {
  it.each([
    { terminals: ["zsh", "bash"], languages: ["bash", "sh", "zsh", "fish", "shell"] },
    { terminals: ["pwsh", "powershell", "cmd"], languages: ["powershell", "pwsh", "ps1"] },
    { terminals: ["cmd"], languages: [] },
    { terminals: [], languages: [] },
  ])("offers $languages for terminals $terminals", ({ terminals, languages }) => {
    expect(shellCommandLanguages(terminals)).toEqual(languages);
  });

  it.each([
    { terminals: ["zsh", "bash"], language: "bash", preferred: null, shell: "bash" },
    { terminals: ["zsh", "bash"], language: "shell", preferred: null, shell: "zsh" },
    { terminals: ["zsh", "bash"], language: "sh", preferred: "bash", shell: "bash" },
    {
      terminals: ["powershell", "pwsh", "cmd"],
      language: "powershell",
      preferred: null,
      shell: "pwsh",
    },
    { terminals: ["powershell", "cmd"], language: "pwsh", preferred: null, shell: "powershell" },
    {
      terminals: ["pwsh", "powershell"],
      language: "ps1",
      preferred: "powershell",
      shell: "powershell",
    },
    { terminals: ["pwsh", "cmd"], language: "bash", preferred: null, shell: null },
    { terminals: ["zsh"], language: "ps1", preferred: null, shell: null },
    { terminals: ["zsh"], language: "python", preferred: null, shell: null },
  ])(
    "opens a $language fence in $shell from $terminals",
    ({ terminals, language, preferred, shell }) => {
      expect(shellForCommandLanguage(terminals, language, preferred)).toBe(shell);
    },
  );
});
