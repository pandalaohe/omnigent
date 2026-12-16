// Parses pasted `claude mcp add`, `claude mcp add-json`, and `codex mcp add` commands.
// Only flag names and keys appear in errors; parsed values are never logged.

export type McpPasteTransport = "stdio" | "http" | "sse";

export interface McpPasteServer {
  name: string;
  transport: McpPasteTransport;
  url?: string;
  headers?: Record<string, string>;
  bearerTokenEnvVar?: string;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
}

export type McpPasteResult =
  | { ok: true; server: McpPasteServer }
  | { ok: false; reason: "not-command" | "invalid" | "shell-variable" }
  | { ok: false; reason: "unsupported"; items: string[] };

const ENV_ASSIGNMENT = /^[A-Za-z_][A-Za-z0-9_]*=/;
const ENV_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;
const HEADER_LINE = /^[!#$%&'*+.^_`|~0-9A-Za-z-]+:/;
const URL_LIKE = /^https?:\/\//i;
const ATTEMPTED_CMD =
  /^(?:(?:env(?:\s+(?:-u\s+\S+|[A-Za-z_][A-Za-z0-9_]*=(?:"(?:\\.|[^"\\])*"|'[^']*'|\S+)))*\s+)|(?:[A-Za-z_][A-Za-z0-9_]*=(?:"(?:\\.|[^"\\])*"|'[^']*'|\S+)\s+)+)?(?:claude\s+mcp\s+(?:add|add-json)|codex\s+mcp\s+add)(?:\s|$)/;
const JSON_TEMPLATE_VAR = /\$\{[A-Za-z_][^}]*\}/;
const CLAUDE_SCOPES = new Set(["local", "user", "project"]);
const LONG_FLAG_NAME = /^--[A-Za-z0-9][A-Za-z0-9-]*$/;
const SHELL_OPERATORS = new Set([";", "&", "|", "<", ">", "(", ")"]);
const SECRET_KEY_RE =
  /(?:token|secret|key|pass(?:word|phrase)?|auth(?:orization)?|cred(?:ential)?|bearer|jwt|cookie|session|private|signature|pwd)/i;
const SECRET_VALUE_RE =
  /^(?:Bearer\s+\S+|Basic\s+\S+|Token\s+\S+|sk[-_][A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{10,}|xox[baprs]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)/i;
const SECRET_MASK = "\u2022\u2022\u2022\u2022\u2022\u2022";

export function isSecretLikeKey(key: string): boolean {
  return SECRET_KEY_RE.test(key);
}

export function isSecretLikeValue(value: string): boolean {
  return SECRET_VALUE_RE.test(value.trim());
}

export function containsSecretMask(value: string): boolean {
  return value.includes(SECRET_MASK);
}

function isValidRemoteHttpUrl(raw: string): boolean {
  if (!URL_LIKE.test(raw)) return false;
  try {
    const parsed = new URL(raw);
    return (
      (parsed.protocol === "http:" || parsed.protocol === "https:") &&
      Boolean(parsed.hostname) &&
      !parsed.username &&
      !parsed.password &&
      !parsed.hash
    );
  } catch {
    return false;
  }
}

function maskHeaderSecretValue(value: string): string {
  const match = /^(Bearer|Basic|Token)\s+(.+)$/i.exec(value.trim());
  return match ? `${match[1]} ${SECRET_MASK}` : SECRET_MASK;
}

function unescapeJsonString(raw: string): string {
  try {
    return JSON.parse(`"${raw}"`) as string;
  } catch {
    return raw;
  }
}

/**
 * Masks secret-looking env, header, JSON, and URL-userinfo values inside a
 * pasted command string so raw credentials never stay visible in the paste input.
 */
export function redactMcpCommandSecrets(source: string): string {
  let out = source;

  // Mask JSON object entries such as "Authorization": "Bearer ..." or "API_KEY": "..."
  out = out.replace(
    /"([^"\\]+)"(\s*:\s*)"((?:\\.|[^"\\])*)"/g,
    (full, key: string, sep: string, rawVal: string) => {
      const val = unescapeJsonString(rawVal);
      if (!val || (!isSecretLikeKey(key) && !isSecretLikeValue(val))) return full;
      const masked = maskHeaderSecretValue(val);
      return `"${key}"${sep}"${masked}"`;
    },
  );

  // Mask quoted header flags: -H "Header: Value" / --header='Header: Value'
  out = out.replace(
    /((?:^|\s)(?:-H|--header)(?:=|\s+))(?:"((?:\\.|[^"\\])+)"|'([^']+)')/g,
    (full, prefix: string, dqInner: string | undefined, sqInner: string | undefined) => {
      const quote = dqInner !== undefined ? '"' : "'";
      const inner = dqInner ?? sqInner ?? "";
      if (URL_LIKE.test(inner) || !HEADER_LINE.test(inner)) return full;
      const colon = inner.indexOf(":");
      const headerName = inner.slice(0, colon);
      const val = inner.slice(colon + 1).trim();
      if (!val || (!isSecretLikeKey(headerName) && !isSecretLikeValue(val))) return full;
      const masked = maskHeaderSecretValue(val);
      return `${prefix}${quote}${headerName}: ${masked}${quote}`;
    },
  );

  // Mask unquoted header flags: -H X-API-Key:Value / --header=Authorization:Value
  out = out.replace(
    /((?:^|\s)(?:-H|--header)(?:=|\s+))([!#$%&'*+.^_`|~0-9A-Za-z-]+):([^\s"'`]+)/g,
    (full, prefix: string, headerName: string, val: string) => {
      if (URL_LIKE.test(`${headerName}:${val}`)) return full;
      if (!val || (!isSecretLikeKey(headerName) && !isSecretLikeValue(val))) return full;
      const masked = maskHeaderSecretValue(val);
      return `${prefix}${headerName}:${masked}`;
    },
  );

  // Mask value-quoted env assignments: KEY='val' or KEY="val"
  out = out.replace(
    /((?:^|\s|--env=|-e\s+))([A-Za-z_][A-Za-z0-9_]*)=(?:"((?:\\.|[^"\\])*)"|'([^']*)')/g,
    (full, prefix: string, key: string, dqVal: string | undefined, sqVal: string | undefined) => {
      const quote = dqVal !== undefined ? '"' : "'";
      const val = dqVal ?? sqVal ?? "";
      if (!val || (!isSecretLikeKey(key) && !isSecretLikeValue(val))) return full;
      return `${prefix}${key}=${quote}${SECRET_MASK}${quote}`;
    },
  );

  // Mask whole-quoted env assignments: "KEY=val" or 'KEY=val'
  out = out.replace(
    /((?:^|\s|=))(?:"([A-Za-z_][A-Za-z0-9_]*)=((?:\\.|[^"\\])*)"|'([A-Za-z_][A-Za-z0-9_]*)=([^']*)')/g,
    (
      full,
      prefix: string,
      dqKey: string | undefined,
      dqVal: string | undefined,
      sqKey: string | undefined,
      sqVal: string | undefined,
    ) => {
      const quote = dqKey !== undefined ? '"' : "'";
      const key = dqKey ?? sqKey ?? "";
      const val = dqVal ?? sqVal ?? "";
      if (!val || (!isSecretLikeKey(key) && !isSecretLikeValue(val))) return full;
      return `${prefix}${quote}${key}=${SECRET_MASK}${quote}`;
    },
  );

  // Mask unquoted env assignments: -e KEY=val, --env=KEY=val, or leading KEY=val
  out = out.replace(
    /((?:^|\s|--env=|-e\s+))([A-Za-z_][A-Za-z0-9_]*)=([^\s"'`]+)/g,
    (full, prefix: string, key: string, val: string) => {
      if (!val || (!isSecretLikeKey(key) && !isSecretLikeValue(val))) return full;
      return `${prefix}${key}=${SECRET_MASK}`;
    },
  );

  // Mask embedded URL userinfo: https://user:pass@host -> https://••••••@host
  out = out.replace(/(https?:\/\/)([^\s/@"'`]+@)/gi, `$1${SECRET_MASK}@`);

  return out;
}

const KNOWN_SHORT_VALUE_FLAGS = new Set(["-t", "-s", "-e", "-H", "-c"]);

function splitFlag(token: string): [string, string | undefined] {
  if (!token.startsWith("-") || token === "-" || token === "--") return [token, undefined];
  const eq = token.indexOf("=");
  if (token.startsWith("--")) {
    return eq === -1 ? [token, undefined] : [token.slice(0, eq), token.slice(eq + 1)];
  }
  if (eq > 1) {
    return [token.slice(0, eq), token.slice(eq + 1)];
  }
  if (token.length > 2 && KNOWN_SHORT_VALUE_FLAGS.has(token.slice(0, 2))) {
    return [token.slice(0, 2), token.slice(2)];
  }
  return [token, undefined];
}

function sanitizeUnknownFlag(rawFlag: string): string | null {
  if (rawFlag.startsWith("--")) {
    return LONG_FLAG_NAME.test(rawFlag) ? rawFlag : null;
  }
  if (rawFlag.startsWith("-") && rawFlag.length >= 2 && /[A-Za-z0-9]/.test(rawFlag[1]!)) {
    return rawFlag.slice(0, 2);
  }
  return null;
}

function tokenize(line: string): { tokens: string[]; hasVariable: boolean } | null {
  const tokens: string[] = [];
  let current = "";
  let hasToken = false;
  let quote: "'" | '"' | null = null;
  let hasVariable = false;
  for (let i = 0; i < line.length;) {
    const ch = line[i]!;
    if (quote === "'") {
      if (ch === "'") quote = null;
      else current += ch;
      i += 1;
      continue;
    }
    if (quote === '"') {
      if (ch === '"') {
        quote = null;
        i += 1;
        continue;
      }
      if (ch === "\\" && i + 1 < line.length && '"\\$`'.includes(line[i + 1]!)) {
        current += line[i + 1]!;
        i += 2;
        continue;
      }
      if ((ch === "$" && /[A-Za-z_({0-9*@#?$!-]/.test(line[i + 1] ?? "")) || ch === "`") {
        hasVariable = true;
      }
      current += ch;
      i += 1;
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      hasToken = true;
      i += 1;
      continue;
    }
    if (/\s/.test(ch)) {
      if (hasToken) {
        tokens.push(current);
        current = "";
        hasToken = false;
      }
      i += 1;
      continue;
    }
    if (ch === "\\") {
      if (i + 1 >= line.length) return null;
      current += line[i + 1]!;
      hasToken = true;
      i += 2;
      continue;
    }
    if (SHELL_OPERATORS.has(ch)) {
      return null;
    }
    if ((ch === "$" && /[A-Za-z_({0-9*@#?$!-]/.test(line[i + 1] ?? "")) || ch === "`") {
      hasVariable = true;
    }
    current += ch;
    hasToken = true;
    i += 1;
  }
  if (quote) return null;
  if (hasToken) tokens.push(current);
  return { tokens, hasVariable };
}

function splitCommandLines(source: string): string[] {
  const raw = source.replace(/\r\n?/g, "\n").split("\n");
  const joined: string[] = [];
  let pending = "";
  let quote: "'" | '"' | null = null;
  for (const line of raw) {
    if (pending === "" && quote === null && line.trim().startsWith("#")) continue;
    let continues = false;
    let nextQuote: "'" | '"' | null = quote;
    for (let i = 0; i < line.length; i += 1) {
      const ch = line[i]!;
      if (nextQuote === "'") {
        if (ch === "'") nextQuote = null;
        continue;
      }
      if (ch === "\\") {
        if (i === line.length - 1) continues = true;
        else i += 1;
        continue;
      }
      if (ch === nextQuote) {
        nextQuote = null;
      } else if (nextQuote === null && (ch === "'" || ch === '"')) {
        nextQuote = ch;
      }
    }
    if (continues) {
      pending += line.slice(0, -1);
      quote = nextQuote;
      continue;
    }
    if (nextQuote !== null) {
      pending += `${line}\n`;
      quote = nextQuote;
      continue;
    }
    joined.push(pending + line);
    pending = "";
    quote = null;
  }
  if (pending !== "") joined.push(pending);
  const commands: string[] = [];
  for (const line of joined) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    commands.push(trimmed.replace(/^\$\s+/, ""));
  }
  return commands;
}

function scanUnknownFlags(
  tokens: string[],
  valueFlags: ReadonlySet<string>,
  listFlags: ReadonlyMap<string, (word: string) => boolean>,
  options: {
    stopAfterStdioTarget?: boolean;
    unsupportedValueFlags?: ReadonlySet<string>;
  } = {},
): string[] | null {
  const unknown = new Set<string>();
  let positionalCount = 0;
  let secondPositional = "";
  let transport: string | undefined;

  for (let i = 0; i < tokens.length;) {
    const token = tokens[i]!;
    if (token === "--") break;
    const isRemote =
      transport === undefined ? URL_LIKE.test(secondPositional) : transport !== "stdio";
    if (options.stopAfterStdioTarget && positionalCount >= 2 && !isRemote) {
      break;
    }
    if (!token.startsWith("-") || token === "-") {
      positionalCount += 1;
      if (positionalCount === 2) secondPositional = token;
      i += 1;
      continue;
    }
    const [flag, inline] = splitFlag(token);
    if (valueFlags.has(flag)) {
      if (inline !== undefined) {
        if ((flag === "-t" || flag === "--transport") && inline) {
          transport = inline.toLowerCase();
        }
        i += 1;
        continue;
      }
      const nextToken = tokens[i + 1];
      if (nextToken === undefined || nextToken.startsWith("-")) {
        i += 1;
        continue;
      }
      if (flag === "-t" || flag === "--transport") {
        transport = nextToken.toLowerCase();
      }
      i += 2;
      continue;
    }
    const matches = listFlags.get(flag);
    if (matches) {
      if (inline === undefined) {
        i += 2;
        while (i < tokens.length && !tokens[i]!.startsWith("-") && matches(tokens[i]!)) {
          i += 1;
        }
      } else {
        i += 1;
      }
      continue;
    }
    const safeFlag = sanitizeUnknownFlag(flag);
    if (!safeFlag) return null;
    unknown.add(safeFlag);
    if (options.unsupportedValueFlags?.has(safeFlag) && inline === undefined) {
      const nextToken = tokens[i + 1];
      i += nextToken !== undefined && !nextToken.startsWith("-") ? 2 : 1;
    } else {
      i += 1;
    }
  }
  return Array.from(unknown).sort();
}

function takeValue(
  tokens: string[],
  index: number,
  inline: string | undefined,
): { value: string; next: number } | null {
  const value = inline ?? tokens[index + 1];
  if (value === undefined || value === "") return null;
  return { value, next: inline === undefined ? index + 2 : index + 1 };
}

function takeList(
  tokens: string[],
  index: number,
  inline: string | undefined,
  matches: (word: string) => boolean,
): { values: string[]; next: number } | null {
  const first = inline ?? tokens[index + 1];
  if (first === undefined || first === "" || !matches(first)) return null;
  const values = [first];
  let next = inline === undefined ? index + 2 : index + 1;
  if (inline === undefined) {
    while (next < tokens.length && matches(tokens[next]!)) {
      values.push(tokens[next]!);
      next += 1;
    }
  }
  return { values, next };
}

function parseAssignments(words: string[]): Record<string, string> | null {
  const result: Record<string, string> = {};
  for (const word of words) {
    if (!ENV_ASSIGNMENT.test(word)) return null;
    const eq = word.indexOf("=");
    result[word.slice(0, eq)] = word.slice(eq + 1);
  }
  return result;
}

function parseHeaders(words: string[]): Record<string, string> | null {
  const result: Record<string, string> = {};
  for (const word of words) {
    if (!HEADER_LINE.test(word) || URL_LIKE.test(word)) return null;
    const colon = word.indexOf(":");
    result[word.slice(0, colon)] = word.slice(colon + 1).trim();
  }
  return result;
}

const isEnvWord = (word: string) => ENV_ASSIGNMENT.test(word);
const isHeaderWord = (word: string) => HEADER_LINE.test(word) && !URL_LIKE.test(word);

const CLAUDE_VALUE_FLAGS = new Set(["-t", "--transport", "-s", "--scope"]);
const CLAUDE_UNSUPPORTED_VALUE_FLAGS = new Set(["--client-id", "--callback-port"]);
const CLAUDE_LIST_FLAGS = new Map<string, (word: string) => boolean>([
  ["-e", isEnvWord],
  ["--env", isEnvWord],
  ["-H", isHeaderWord],
  ["--header", isHeaderWord],
]);

function parseClaudeAdd(tokens: string[]): McpPasteResult {
  const unknown = scanUnknownFlags(tokens, CLAUDE_VALUE_FLAGS, CLAUDE_LIST_FLAGS, {
    stopAfterStdioTarget: true,
    unsupportedValueFlags: CLAUDE_UNSUPPORTED_VALUE_FLAGS,
  });
  if (unknown === null) return { ok: false, reason: "invalid" };
  if (unknown.length > 0) return { ok: false, reason: "unsupported", items: unknown };

  const positionals: string[] = [];
  const env: Record<string, string> = {};
  const headers: Record<string, string> = {};
  let transport: string | undefined;

  for (let i = 0; i < tokens.length;) {
    const token = tokens[i]!;
    if (token === "--") {
      positionals.push(...tokens.slice(i + 1));
      break;
    }
    const remoteTarget =
      transport === undefined ? URL_LIKE.test(positionals[1] ?? "") : transport !== "stdio";
    if ((positionals.length >= 2 && !remoteTarget) || token === "-" || !token.startsWith("-")) {
      positionals.push(token);
      i += 1;
      continue;
    }
    const [flag, inline] = splitFlag(token);
    if (flag === "-t" || flag === "--transport") {
      const read = takeValue(tokens, i, inline);
      if (!read) return { ok: false, reason: "invalid" };
      const value = read.value.toLowerCase();
      if (value !== "stdio" && value !== "http" && value !== "sse") {
        return { ok: false, reason: "invalid" };
      }
      transport = value;
      i = read.next;
      continue;
    }
    if (flag === "-s" || flag === "--scope") {
      const read = takeValue(tokens, i, inline);
      if (!read || !CLAUDE_SCOPES.has(read.value.toLowerCase())) {
        return { ok: false, reason: "invalid" };
      }
      i = read.next;
      continue;
    }
    if (flag === "-e" || flag === "--env") {
      const read = takeList(tokens, i, inline, isEnvWord);
      if (!read) return { ok: false, reason: "invalid" };
      const parsed = parseAssignments(read.values);
      if (!parsed) return { ok: false, reason: "invalid" };
      Object.assign(env, parsed);
      i = read.next;
      continue;
    }
    if (flag === "-H" || flag === "--header") {
      const read = takeList(tokens, i, inline, isHeaderWord);
      if (!read) return { ok: false, reason: "invalid" };
      const parsed = parseHeaders(read.values);
      if (!parsed) return { ok: false, reason: "invalid" };
      Object.assign(headers, parsed);
      i = read.next;
      continue;
    }
    return { ok: false, reason: "invalid" };
  }

  const [name, target, ...args] = positionals;
  if (!name || !target) return { ok: false, reason: "invalid" };
  const isRemote =
    transport === "http" ||
    transport === "sse" ||
    (transport === undefined && URL_LIKE.test(target));
  if (isRemote) {
    if (!isValidRemoteHttpUrl(target) || args.length > 0 || Object.keys(env).length > 0) {
      return { ok: false, reason: "invalid" };
    }
    return {
      ok: true,
      server: {
        name,
        transport: transport === "sse" ? "sse" : "http",
        url: target,
        ...(Object.keys(headers).length > 0 ? { headers } : {}),
      },
    };
  }
  if (Object.keys(headers).length > 0) return { ok: false, reason: "invalid" };
  return {
    ok: true,
    server: {
      name,
      transport: "stdio",
      command: target,
      args,
      ...(Object.keys(env).length > 0 ? { env } : {}),
    },
  };
}

function stringRecord(value: unknown): Record<string, string> | null | undefined {
  if (value === undefined) return undefined;
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const out: Record<string, string> = {};
  for (const [key, item] of Object.entries(value)) {
    if (typeof item !== "string") return null;
    out[key] = item;
  }
  return out;
}

const CLAUDE_JSON_VALUE_FLAGS = new Set(["-s", "--scope"]);
const NO_LIST_FLAGS = new Map<string, (word: string) => boolean>();
const JSON_KEYS = new Set([
  "type",
  "transport",
  "url",
  "httpUrl",
  "serverUrl",
  "headers",
  "command",
  "args",
  "env",
]);

function hasTemplateVar(values: (string | undefined)[]): boolean {
  return values.some((value) => typeof value === "string" && JSON_TEMPLATE_VAR.test(value));
}

function parseClaudeAddJson(tokens: string[]): McpPasteResult {
  const unknown = scanUnknownFlags(tokens, CLAUDE_JSON_VALUE_FLAGS, NO_LIST_FLAGS);
  if (unknown === null) return { ok: false, reason: "invalid" };
  if (unknown.length > 0) return { ok: false, reason: "unsupported", items: unknown };

  const positionals: string[] = [];
  for (let i = 0; i < tokens.length;) {
    const token = tokens[i]!;
    if (token === "--") {
      positionals.push(...tokens.slice(i + 1));
      break;
    }
    if (token === "-" || !token.startsWith("-")) {
      positionals.push(token);
      i += 1;
      continue;
    }
    const [flag, inline] = splitFlag(token);
    if (flag === "-s" || flag === "--scope") {
      const read = takeValue(tokens, i, inline);
      if (!read || !CLAUDE_SCOPES.has(read.value.toLowerCase())) {
        return { ok: false, reason: "invalid" };
      }
      i = read.next;
      continue;
    }
    return { ok: false, reason: "invalid" };
  }

  const [name, json, ...rest] = positionals;
  if (!name || json === undefined || rest.length > 0) return { ok: false, reason: "invalid" };
  let raw: unknown;
  try {
    raw = JSON.parse(json);
  } catch {
    return { ok: false, reason: "invalid" };
  }
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    return { ok: false, reason: "invalid" };
  }
  const record = raw as Record<string, unknown>;
  const unknownKeys = Object.keys(record)
    .filter((key) => !JSON_KEYS.has(key))
    .sort();
  if (unknownKeys.length > 0) return { ok: false, reason: "unsupported", items: unknownKeys };

  const typeRaw = record.type ?? record.transport;
  if (typeRaw !== undefined && typeof typeRaw !== "string") return { ok: false, reason: "invalid" };
  const normalizedType = typeof typeRaw === "string" ? typeRaw.toLowerCase() : undefined;
  const type =
    normalizedType === "streamable-http" || normalizedType === "streamablehttp"
      ? "http"
      : normalizedType;
  if (type !== undefined && type !== "stdio" && type !== "http" && type !== "sse") {
    return { ok: false, reason: "invalid" };
  }
  const urlRaw = record.url ?? record.httpUrl ?? record.serverUrl;
  if (urlRaw !== undefined && typeof urlRaw !== "string") return { ok: false, reason: "invalid" };
  const url = typeof urlRaw === "string" ? urlRaw : undefined;
  const commandRaw = record.command;
  if (commandRaw !== undefined && typeof commandRaw !== "string") {
    return { ok: false, reason: "invalid" };
  }
  const command = typeof commandRaw === "string" && commandRaw.length > 0 ? commandRaw : undefined;
  if (typeof commandRaw === "string" && !command) return { ok: false, reason: "invalid" };
  const argsRaw = record.args;
  if (
    argsRaw !== undefined &&
    (!Array.isArray(argsRaw) || !argsRaw.every((arg) => typeof arg === "string"))
  ) {
    return { ok: false, reason: "invalid" };
  }
  const headers = stringRecord(record.headers);
  const env = stringRecord(record.env);
  if (headers === null || env === null) return { ok: false, reason: "invalid" };
  if (url !== undefined && command !== undefined) return { ok: false, reason: "invalid" };

  if (
    hasTemplateVar([
      url,
      command,
      ...((argsRaw as string[] | undefined) ?? []),
      ...Object.values(headers ?? {}),
      ...Object.values(env ?? {}),
    ])
  ) {
    return { ok: false, reason: "shell-variable" };
  }

  const isRemote = type === "http" || type === "sse" || (type === undefined && url !== undefined);
  if (isRemote) {
    if (!url || !isValidRemoteHttpUrl(url) || (argsRaw as string[] | undefined)?.length) {
      return { ok: false, reason: "invalid" };
    }
    if (env && Object.keys(env).length > 0) return { ok: false, reason: "invalid" };
    return {
      ok: true,
      server: {
        name,
        transport: type === "sse" ? "sse" : "http",
        url,
        ...(headers && Object.keys(headers).length > 0 ? { headers } : {}),
      },
    };
  }
  if (!command) return { ok: false, reason: "invalid" };
  if (headers && Object.keys(headers).length > 0) return { ok: false, reason: "invalid" };
  if (url !== undefined) return { ok: false, reason: "invalid" };
  return {
    ok: true,
    server: {
      name,
      transport: "stdio",
      command,
      args: (argsRaw as string[] | undefined) ?? [],
      ...(env && Object.keys(env).length > 0 ? { env } : {}),
    },
  };
}

const CODEX_VALUE_FLAGS = new Set(["--env", "--url", "--bearer-token-env-var"]);
const CODEX_UNSUPPORTED_VALUE_FLAGS = new Set([
  "-c",
  "--config",
  "--enable",
  "--disable",
  "--oauth-client-id",
  "--oauth-client-secret",
  "--oauth-client-registration",
  "--oauth-resource",
]);

function parseCodexAdd(tokens: string[]): McpPasteResult {
  const unknown = scanUnknownFlags(tokens, CODEX_VALUE_FLAGS, NO_LIST_FLAGS, {
    unsupportedValueFlags: CODEX_UNSUPPORTED_VALUE_FLAGS,
  });
  if (unknown === null) return { ok: false, reason: "invalid" };
  if (unknown.length > 0) return { ok: false, reason: "unsupported", items: unknown };

  let name: string | undefined;
  let url: string | undefined;
  let bearerTokenEnvVar: string | undefined;
  const env: Record<string, string> = {};

  for (let i = 0; i < tokens.length;) {
    const token = tokens[i]!;
    if (token === "--") {
      const [command, ...args] = tokens.slice(i + 1);
      if (!name || url !== undefined || bearerTokenEnvVar !== undefined || !command) {
        return { ok: false, reason: "invalid" };
      }
      return {
        ok: true,
        server: {
          name,
          transport: "stdio",
          command,
          args,
          ...(Object.keys(env).length > 0 ? { env } : {}),
        },
      };
    }
    if (!token.startsWith("-") || token === "-") {
      if (name !== undefined || token === "-") return { ok: false, reason: "invalid" };
      name = token;
      i += 1;
      continue;
    }
    const [flag, inline] = splitFlag(token);
    if (flag === "--env") {
      const read = takeValue(tokens, i, inline);
      if (!read) return { ok: false, reason: "invalid" };
      const parsed = parseAssignments([read.value]);
      if (!parsed) return { ok: false, reason: "invalid" };
      Object.assign(env, parsed);
      i = read.next;
      continue;
    }
    if (flag === "--url") {
      const read = takeValue(tokens, i, inline);
      if (!read || !isValidRemoteHttpUrl(read.value)) return { ok: false, reason: "invalid" };
      url = read.value;
      i = read.next;
      continue;
    }
    if (flag === "--bearer-token-env-var") {
      const read = takeValue(tokens, i, inline);
      if (!read || !ENV_NAME.test(read.value)) return { ok: false, reason: "invalid" };
      bearerTokenEnvVar = read.value;
      i = read.next;
      continue;
    }
    return { ok: false, reason: "invalid" };
  }

  if (!name || !url || !isValidRemoteHttpUrl(url) || Object.keys(env).length > 0) {
    return { ok: false, reason: "invalid" };
  }
  return {
    ok: true,
    server: {
      name,
      transport: "http",
      url,
      ...(bearerTokenEnvVar ? { bearerTokenEnvVar } : {}),
    },
  };
}

function unwrapCommandPrefix(tokens: string[]): {
  commandTokens: string[];
  hadEnvPrefix: boolean;
} {
  let idx = 0;
  let hadEnvPrefix = false;
  if (tokens[0] === "env") {
    hadEnvPrefix = true;
    idx = 1;
    while (idx < tokens.length) {
      const tok = tokens[idx]!;
      if (tok === "-u" && idx + 1 < tokens.length) {
        idx += 2;
        continue;
      }
      if (ENV_ASSIGNMENT.test(tok)) {
        idx += 1;
        continue;
      }
      break;
    }
  } else {
    while (idx < tokens.length && ENV_ASSIGNMENT.test(tokens[idx]!)) {
      hadEnvPrefix = true;
      idx += 1;
    }
  }
  return { commandTokens: tokens.slice(idx), hadEnvPrefix };
}

/**
 * Parses a pasted `claude mcp add`, `claude mcp add-json`, or `codex mcp add`
 * command string into structured server fields.
 */
export function parseMcpAddCommand(source: string): McpPasteResult {
  const commands = splitCommandLines(source);
  if (commands.length === 0) return { ok: false, reason: "not-command" };
  const first = commands[0]!;
  const isAttempted = ATTEMPTED_CMD.test(first);
  if (commands.length > 1) {
    return { ok: false, reason: isAttempted ? "invalid" : "not-command" };
  }
  const tokenized = tokenize(first);
  if (!tokenized) {
    return { ok: false, reason: isAttempted ? "invalid" : "not-command" };
  }
  const { commandTokens, hadEnvPrefix } = unwrapCommandPrefix(tokenized.tokens);
  const [cli, mcp, verb, ...rest] = commandTokens;
  const kind =
    mcp === "mcp" && cli === "claude" && verb === "add"
      ? "claude"
      : mcp === "mcp" && cli === "claude" && verb === "add-json"
        ? "claude-json"
        : mcp === "mcp" && cli === "codex" && verb === "add"
          ? "codex"
          : null;
  if (!kind) return { ok: false, reason: "not-command" };
  if (tokenized.hasVariable) return { ok: false, reason: "shell-variable" };
  if (hadEnvPrefix) return { ok: false, reason: "invalid" };
  if (kind === "claude") return parseClaudeAdd(rest);
  if (kind === "claude-json") return parseClaudeAddJson(rest);
  return parseCodexAdd(rest);
}
