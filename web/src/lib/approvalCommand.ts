// Structured shell command extraction and fold-vs-incomplete classification for approval cards.

export interface ApprovalCommandField {
  name: string;
  value: string;
}

export interface ApprovalCommandReview {
  command: string;
  status: "complete" | "incomplete" | "missing";
  fields: ApprovalCommandField[];
  sandboxDisabled: boolean;
  requestTruncated: boolean;
  rawPreview?: string;
}

export interface FoldedCommandText {
  folded: boolean;
  preview: string;
  lineCount: number;
  charCount: number;
}

export interface ApprovalCommandInput {
  phase?: string | null;
  toolName?: string | null;
  command?: string | null;
  fullCommand?: string | null;
  commandIncomplete?: boolean;
  toolInput?: unknown;
  contentPreview?: string | null;
  askUserQuestion?: unknown;
  exitPlanMode?: unknown;
  fileEdit?: unknown;
  terminalAccess?: unknown;
  requestedSchema?: Record<string, unknown> | null;
}

const SHELL_TOOLS = new Set([
  "sys_os_shell",
  "Bash",
  "bash",
  "powershell",
  "Shell",
  "terminal",
  "developer__shell",
  "shell",
  "run_command",
]);

const WRAPPED_CALL_RE = /^([A-Za-z_][\w.-]*)\(([\s\S]*)$/;
const SANDBOX_OFF_RE = /"dangerouslyDisableSandbox"\s*:\s*true/;

const FOLD_LINE_THRESHOLD = 8;
const FOLD_CHAR_THRESHOLD = 480;
const FOLD_PREVIEW_LINES = 6;
const FOLD_PREVIEW_CHARS = 360;

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function hasSchemaProperties(schema: Record<string, unknown> | null | undefined): boolean {
  if (!schema || !isRecord(schema.properties)) return false;
  return Object.keys(schema.properties).length > 0;
}

function stripMcpPrefix(toolName: string): string {
  if (!toolName.startsWith("mcp__")) return toolName;
  const parts = toolName.split("__");
  return parts.length >= 3 ? parts.slice(2).join("__") : toolName;
}

export function isShellToolName(toolName: string | null | undefined): boolean {
  if (typeof toolName !== "string" || !toolName) return false;
  return SHELL_TOOLS.has(stripMcpPrefix(toolName));
}

function commandKeyForTool(toolName: string | null | undefined): "CommandLine" | "command" {
  if (typeof toolName === "string" && stripMcpPrefix(toolName) === "run_command") {
    return "CommandLine";
  }
  return "command";
}

function isTruncatedToolInput(value: unknown): value is { truncated: true; preview: string } {
  return isRecord(value) && value.truncated === true && typeof value.preview === "string";
}

function formatFieldValue(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

function extractExtraFields(
  record: Record<string, unknown>,
  commandKey: string,
): { fields: ApprovalCommandField[]; sandboxDisabled: boolean } {
  const fields: ApprovalCommandField[] = [];
  for (const [name, value] of Object.entries(record)) {
    if (name === commandKey) continue;
    fields.push({ name, value: formatFieldValue(value) });
  }
  return {
    fields,
    sandboxDisabled: record.dangerouslyDisableSandbox === true,
  };
}

function decodeJsonStringPrefix(raw: string): string {
  const trimmed = raw.endsWith("\\") ? raw.slice(0, -1) : raw;
  try {
    return JSON.parse(`"${trimmed}"`) as string;
  } catch {
    const cleaned = trimmed.replace(/\\u[0-9a-fA-F]{0,3}$/, "").replace(/\\$/, "");
    try {
      return JSON.parse(`"${cleaned}"`) as string;
    } catch {
      return cleaned;
    }
  }
}

function extractPartialCommandFromText(text: string, key: string): string {
  const escapedKey = key.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const fieldRe = new RegExp(`"${escapedKey}"\\s*:\\s*"((?:[^"\\\\]|\\\\[\\s\\S])*)("?)`);
  const match = fieldRe.exec(text);
  if (!match) return "";
  return decodeJsonStringPrefix(match[1]);
}

function unwrapJsonPreview(preview: string): { toolName: string | null; body: string } | null {
  const trimmed = preview.trim();
  if (!trimmed) return null;
  if (trimmed[0] === "{" || trimmed[0] === "[") {
    return { toolName: null, body: trimmed };
  }
  const match = WRAPPED_CALL_RE.exec(trimmed);
  if (!match) return null;
  const body = match[2].endsWith(")") ? match[2].slice(0, -1) : match[2];
  if (!body || (body[0] !== "{" && body[0] !== "[")) return null;
  return { toolName: match[1], body };
}

/** Return true when a JSON-shaped preview string fails to parse because it was cut. */
export function isTruncatedJsonPreview(contentPreview: string | null | undefined): boolean {
  if (typeof contentPreview !== "string") return false;
  const unwrapped = unwrapJsonPreview(contentPreview);
  if (!unwrapped) return false;
  try {
    JSON.parse(unwrapped.body);
    return false;
  } catch {
    return true;
  }
}

/** Build a structured shell command review record distinguishing complete vs incomplete/missing. */
export function parseApprovalCommandReview(
  input: ApprovalCommandInput,
): ApprovalCommandReview | null {
  if (
    input.phase === "codex_command_approval" ||
    input.askUserQuestion ||
    input.exitPlanMode ||
    input.fileEdit ||
    input.terminalAccess ||
    hasSchemaProperties(input.requestedSchema)
  ) {
    return null;
  }

  const rawPreview = typeof input.contentPreview === "string" ? input.contentPreview : "";
  const unwrapped = rawPreview ? unwrapJsonPreview(rawPreview) : null;
  const effectiveTool =
    typeof input.toolName === "string" && input.toolName
      ? input.toolName
      : (unwrapped?.toolName ?? null);
  const isShell = isShellToolName(effectiveTool);
  const commandKey = commandKeyForTool(effectiveTool);
  const truncatedToolInput = isTruncatedToolInput(input.toolInput) ? input.toolInput : null;

  // Priority 1: explicit server incompleteness signal (e.g., restored >16 KiB card).
  if (input.commandIncomplete === true) {
    const searchText =
      truncatedToolInput?.preview ??
      (rawPreview || (typeof input.fullCommand === "string" ? input.fullCommand : ""));
    const partial =
      (truncatedToolInput
        ? extractPartialCommandFromText(truncatedToolInput.preview, commandKey)
        : "") || (unwrapped ? extractPartialCommandFromText(unwrapped.body, commandKey) : "");
    const sandboxDisabled =
      SANDBOX_OFF_RE.test(searchText) || (unwrapped ? SANDBOX_OFF_RE.test(unwrapped.body) : false);
    return {
      command: partial,
      status: partial ? "incomplete" : "missing",
      fields: [],
      sandboxDisabled,
      requestTruncated: true,
      ...(searchText ? { rawPreview: searchText } : {}),
    };
  }

  // Priority 2: complete command carried verbatim in full_command or command.
  const directCommand =
    typeof input.fullCommand === "string" && input.fullCommand.trim()
      ? input.fullCommand
      : typeof input.command === "string" && input.command.trim()
        ? input.command
        : null;
  if (directCommand !== null) {
    const extras =
      truncatedToolInput !== null
        ? { fields: [], sandboxDisabled: SANDBOX_OFF_RE.test(truncatedToolInput.preview) }
        : isRecord(input.toolInput)
          ? extractExtraFields(input.toolInput, commandKey)
          : { fields: [], sandboxDisabled: false };
    return {
      command: directCommand,
      status: "complete",
      fields: extras.fields,
      sandboxDisabled: extras.sandboxDisabled,
      requestTruncated: false,
    };
  }

  // Priority 3: bounded truncated tool_input sentinel without a complete command string.
  if (truncatedToolInput !== null && isShell) {
    const partial =
      extractPartialCommandFromText(truncatedToolInput.preview, commandKey) ||
      (unwrapped ? extractPartialCommandFromText(unwrapped.body, commandKey) : "");
    const sandboxDisabled =
      SANDBOX_OFF_RE.test(truncatedToolInput.preview) ||
      (unwrapped ? SANDBOX_OFF_RE.test(unwrapped.body) : false);
    return {
      command: partial,
      status: partial ? "incomplete" : "missing",
      fields: [],
      sandboxDisabled,
      requestTruncated: true,
      rawPreview: truncatedToolInput.preview,
    };
  }

  // Priority 4: untruncated structured tool_input on a shell tool.
  if (isShell && isRecord(input.toolInput) && truncatedToolInput === null) {
    const cmd = input.toolInput[commandKey];
    if (typeof cmd === "string" && cmd.trim()) {
      const extras = extractExtraFields(input.toolInput, commandKey);
      return {
        command: cmd,
        status: "complete",
        fields: extras.fields,
        sandboxDisabled: extras.sandboxDisabled,
        requestTruncated: false,
      };
    }
  }

  // Priority 5: fallback content_preview parsing for shell wrappers or permission_tier JSON.
  if (unwrapped && (isShell || input.phase === "permission_tier")) {
    const body = unwrapped.body;
    try {
      const parsed: unknown = JSON.parse(body);
      if (isRecord(parsed)) {
        const cmd = parsed[commandKey];
        if (typeof cmd === "string" && cmd.trim()) {
          const extras = extractExtraFields(parsed, commandKey);
          return {
            command: cmd,
            status: "complete",
            fields: extras.fields,
            sandboxDisabled: extras.sandboxDisabled,
            requestTruncated: false,
          };
        }
        return null;
      }
      return null;
    } catch {
      const partial = extractPartialCommandFromText(body, commandKey);
      return {
        command: partial,
        status: partial ? "incomplete" : "missing",
        fields: [],
        sandboxDisabled: SANDBOX_OFF_RE.test(body),
        requestTruncated: true,
        rawPreview,
      };
    }
  }

  // Priority 6: permission_tier shell card arrived with no preview or command payload.
  if (input.phase === "permission_tier" && isShell && !rawPreview.trim()) {
    return {
      command: "",
      status: "missing",
      fields: [],
      sandboxDisabled: false,
      requestTruncated: false,
    };
  }

  return null;
}

/** Fold long complete commands for readable display without losing any characters. */
export function foldCommandText(command: string): FoldedCommandText {
  const lines = command.split("\n");
  const lineCount = lines.length;
  const codePoints = Array.from(command);
  const charCount = codePoints.length;
  const needsFold = lineCount > FOLD_LINE_THRESHOLD || charCount > FOLD_CHAR_THRESHOLD;
  if (!needsFold) {
    return {
      folded: false,
      preview: command,
      lineCount,
      charCount,
    };
  }
  const head = lines.slice(0, FOLD_PREVIEW_LINES).join("\n");
  const headCodePoints = Array.from(head);
  const preview =
    headCodePoints.length > FOLD_PREVIEW_CHARS
      ? headCodePoints.slice(0, FOLD_PREVIEW_CHARS).join("")
      : head;
  return {
    folded: true,
    preview,
    lineCount,
    charCount,
  };
}
