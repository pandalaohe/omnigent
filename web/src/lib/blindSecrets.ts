import { authenticatedFetch } from "./identity";
import { uiLanguage } from "./uiLanguage";

export const blindSecretKinds = ["bitwarden", "onepassword", "vault"] as const;
export type BlindSecretKind = (typeof blindSecretKinds)[number];

export interface BlindSecretRequest {
  id: string;
  title: string;
  destination: string;
  expires_at: number;
}

export interface BlindSecretItem {
  kind: BlindSecretKind;
  title: string;
  handle: string;
}

export type BlindSecretAnswer = { selection: string } | { value: string } | { decline: true };
export type BlindSecretStatus = "saved" | "declined" | "timed_out";

export interface BlindSecretSourceSettings {
  kind: BlindSecretKind;
  base_url: string;
  scope: string;
  organization_id?: string;
  mount?: string;
  field?: string;
}

export interface BlindSecretSource extends BlindSecretSourceSettings {
  configured: true;
  revision: string;
}

export const blindSecretSourceNames: Record<BlindSecretKind, string> = {
  bitwarden: "Bitwarden Secrets Manager",
  onepassword: "1Password Connect",
  vault: "Vault KV v2",
};

export function blindSecretText(english: string, chinese: string): string {
  return uiLanguage === "zh-CN" ? chinese : english;
}

const errors = {
  invalid_input: ["Check what you entered and try again.", "请检查输入后重试。"],
  unauthorized: ["Sign in again or replace the source credential.", "请重新登录或更换来源凭据。"],
  forbidden: ["Access was denied or revoked.", "访问权限被拒绝或已撤销。"],
  not_found: ["The request or entry is no longer available.", "请求或条目已失效。"],
  unavailable: ["Temporarily unavailable. Try again.", "暂时不可用，请重试。"],
  timeout: ["The operation timed out. Try again.", "操作超时，请重试。"],
  rate_limited: ["Too many requests. Try again shortly.", "请求过多，请稍后重试。"],
  locked: ["The secret source is locked.", "密钥来源已锁定。"],
  stale: [
    "This entry changed. Search again or paste the key.",
    "条目已变更，请重新搜索或粘贴密钥。",
  ],
  busy: ["A submission is in progress. Try again shortly.", "正在处理一次提交，请稍后重试。"],
} as const;

type ErrorCode = keyof typeof errors;

class BlindSecretError extends Error {
  readonly code: ErrorCode;

  constructor(code: ErrorCode) {
    super(code);
    this.code = code;
  }
}

function fixedErrorCode(code: unknown): ErrorCode {
  return typeof code === "string" && Object.hasOwn(errors, code)
    ? (code as ErrorCode)
    : "unavailable";
}

export function blindSecretErrorText(error: unknown): string {
  const code = error instanceof BlindSecretError ? error.code : fixedErrorCode(error);
  const [english, chinese] = errors[code];
  return blindSecretText(english, chinese);
}

const sourcesPath = "/v1/me/blind-secret-sources";

function sessionPath(sessionId: string): string {
  return `/v1/sessions/${encodeURIComponent(sessionId)}/blind-secrets`;
}

function requestPath(sessionId: string, requestId: string): string {
  return `${sessionPath(sessionId)}/${encodeURIComponent(requestId)}`;
}

async function blindSecretFetch(path: string, init?: RequestInit): Promise<Response> {
  const response = await authenticatedFetch(path, { ...init, redirect: "error" });
  if (!response.ok) {
    const body: { error?: unknown } | null = await response.json().catch(() => null);
    throw new BlindSecretError(fixedErrorCode(body?.error));
  }
  return response;
}

async function post<T>(path: string, body: object, signal?: AbortSignal): Promise<T> {
  const response = await blindSecretFetch(path, {
    method: "POST",
    signal,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return response.json();
}

export async function getBlindSecretRequest(
  sessionId: string,
  signal: AbortSignal,
): Promise<BlindSecretRequest | null> {
  const response = await blindSecretFetch(`${sessionPath(sessionId)}/pending`, { signal });
  const { request }: { request: BlindSecretRequest | null } = await response.json();
  return request;
}

export function searchBlindSecrets(
  sessionId: string,
  requestId: string,
  query: string,
  signal: AbortSignal,
): Promise<{ items: BlindSecretItem[]; errors?: Partial<Record<BlindSecretKind, string>> }> {
  return post(`${requestPath(sessionId, requestId)}/search`, { query }, signal);
}

export async function answerBlindSecret(
  sessionId: string,
  requestId: string,
  answer: BlindSecretAnswer,
  signal: AbortSignal,
): Promise<BlindSecretStatus> {
  const { status } = await post<{ status: BlindSecretStatus }>(
    `${requestPath(sessionId, requestId)}/answer`,
    answer,
    signal,
  );
  if (status !== "saved" && status !== "declined" && status !== "timed_out") {
    throw new BlindSecretError("unavailable");
  }
  return status;
}

export async function listBlindSecretSources(signal: AbortSignal): Promise<BlindSecretSource[]> {
  const response = await blindSecretFetch(sourcesPath, { signal });
  const { sources }: { sources: BlindSecretSource[] } = await response.json();
  return sources;
}

export async function saveBlindSecretSource(
  settings: BlindSecretSourceSettings,
  value: string,
  expectedRevision: string | null,
): Promise<BlindSecretSource> {
  const result = await post<{ status: "saved"; source: BlindSecretSource }>(sourcesPath, {
    settings,
    value,
    expected_revision: expectedRevision,
  });
  if (result.status !== "saved" || !result.source) throw new BlindSecretError("unavailable");
  return result.source;
}

export async function testBlindSecretSource(kind: BlindSecretKind): Promise<void> {
  const result = await post<{ status?: "connected"; error?: string }>(
    `${sourcesPath}/${kind}/test`,
    {},
  );
  if (result.status !== "connected") throw new BlindSecretError(fixedErrorCode(result.error));
}

export async function removeBlindSecretSource(
  kind: BlindSecretKind,
  revision: string,
): Promise<void> {
  await blindSecretFetch(`${sourcesPath}/${kind}`, {
    method: "DELETE",
    headers: { "If-Match": `"${revision}"` },
  });
}
