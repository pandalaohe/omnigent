import { createContext } from "react";
import { resolveDefaultShell } from "./preferredShell";

export const ShellCommandContext = createContext<{
  open: (command: string, language: string) => void;
  disabled: boolean;
  /** Code-fence languages this session's shells can open. */
  languages: readonly string[];
} | null>(null);

export const ShellCommandDraftContext = createContext<{
  drafts: Record<string, string>;
  setDraft: (key: string, command: string | null) => void;
} | null>(null);

const POSIX_SHELL_LANGUAGES = ["bash", "sh", "zsh", "fish", "shell"];
const POWERSHELL_LANGUAGES = ["powershell", "pwsh", "ps1"];
// PowerShell 7 first: a `powershell` fence is the language, not the 5.1 binary.
const POWERSHELL_TERMINALS = ["pwsh", "powershell"];

function shellGroups(terminals: readonly string[]) {
  return {
    posix: terminals.filter((name) => POSIX_SHELL_LANGUAGES.includes(name)),
    powershell: POWERSHELL_TERMINALS.filter((name) => terminals.includes(name)),
  };
}

/** Code-fence languages the given session terminals can open, empty when none. */
export function shellCommandLanguages(terminals: readonly string[]): string[] {
  const { posix, powershell } = shellGroups(terminals);
  return [
    ...(posix.length ? POSIX_SHELL_LANGUAGES : []),
    ...(powershell.length ? POWERSHELL_LANGUAGES : []),
  ];
}

/**
 * The session terminal that opens a code fence of `language`: a same-named POSIX
 * shell, else the remembered or first shell of the fence's family; null when the
 * session has no shell for it.
 */
export function shellForCommandLanguage(
  terminals: readonly string[],
  language: string,
  preferred?: string | null,
): string | null {
  const { posix, powershell } = shellGroups(terminals);
  if (POWERSHELL_LANGUAGES.includes(language)) return resolveDefaultShell(powershell, preferred);
  if (!POSIX_SHELL_LANGUAGES.includes(language)) return null;
  return posix.includes(language) ? language : resolveDefaultShell(posix, preferred);
}
