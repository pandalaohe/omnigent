import { authenticatedFetch } from "./identity";

export type AdminMcpAuth = "none" | "api_key" | "oauth" | "env";

export interface AdminMcpOAuthView {
  authorize_url: string;
  token_url: string;
  client_id: string;
  client_secret_env: string | null;
  client_secret_set: boolean;
  client_secret_stored?: boolean;
  scopes: string[];
  resource: string | null;
  registration_url: string | null;
}

export interface AdminMcpService {
  tool_mode?: "automatic" | "fixed";
  revision?: string | null;
  id: string;
  title: string;
  description: string;
  url: string;
  auth: "none" | "bearer" | "oauth" | "github" | "databricks" | "env" | "api_key";
  header: string;
  header_format: "bearer" | "raw";
  token_env: string | null;
  secret_set: boolean;
  oauth: AdminMcpOAuthView | null;
  tools: string[];
  default: boolean;
  timeout: number;
  allow_http: boolean;
  apps_enabled: boolean;
  source: "file" | "settings";
  overrides_file: boolean;
  editable: boolean;
  status: "available" | "unavailable";
  status_reason: string | null;
}

export interface AdminMcpCapabilities {
  cipher_configured: boolean;
  cipher_backend: string | null;
  oauth_state_secret_configured: boolean;
  public_url_configured: boolean;
  max_services: number;
}

export interface AdminMcpServiceListResponse {
  services: AdminMcpService[];
  capabilities: AdminMcpCapabilities;
}

export interface AdminMcpOAuthWrite {
  authorize_url: string;
  token_url: string;
  client_id?: string;
  client_secret?: string | null;
  clear_client_secret?: boolean;
  client_secret_env?: string | null;
  scopes?: string[];
  resource?: string | null;
  registration_url?: string | null;
  dynamic_registration?: boolean;
}

export interface AdminMcpServiceWritePayload {
  tool_mode?: "automatic" | "fixed";
  revision?: string | null;
  catalog_revision?: string;
  exclude_tools?: string[];
  restore_tools?: string[];
  confirm_destination?: boolean;
  disable_all?: boolean;
  title: string;
  description: string;
  url: string;
  auth: AdminMcpService["auth"];
  header?: string;
  header_format?: "bearer" | "raw";
  secret?: string | null;
  clear_secret?: boolean;
  token_env?: string | null;
  oauth?: AdminMcpOAuthWrite | null;
  tools: string[];
  default: boolean;
  timeout: number;
  allow_http?: boolean;
  if_absent?: boolean;
}

export interface AdminMcpServiceTestPayload {
  include_policy?: boolean;
  id?: string | null;
  url: string;
  auth: AdminMcpService["auth"];
  header?: string;
  header_format?: "bearer" | "raw";
  secret?: string | null;
  token_env?: string | null;
  oauth?: AdminMcpOAuthWrite | null;
  timeout?: number;
  allow_http?: boolean;
}

export interface DiscoveredOAuthMetadata {
  authorize_url: string;
  token_url: string;
  registration_url: string | null;
  scopes_supported: string[];
  resource: string | null;
  supports_dynamic_registration: boolean;
}

export class McpAdminFieldError extends Error {
  readonly fieldErrors: Record<string, string>;
  readonly status: number;

  constructor(message: string, fieldErrors: Record<string, string>, status: number) {
    super(message);
    this.name = "McpAdminFieldError";
    this.fieldErrors = fieldErrors;
    this.status = status;
  }
}

async function adminRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await authenticatedFetch(`/v1/mcp-registry/admin${path}`, init);
  if (!response.ok) {
    const body = (await response.json().catch(() => ({}))) as {
      detail?: string | { field_errors?: Record<string, string> };
    };
    if (
      body.detail &&
      typeof body.detail === "object" &&
      body.detail.field_errors &&
      typeof body.detail.field_errors === "object"
    ) {
      const first = Object.values(body.detail.field_errors)[0] ?? "Check the highlighted fields.";
      throw new McpAdminFieldError(first, body.detail.field_errors, response.status);
    }
    throw new Error(typeof body.detail === "string" ? body.detail : "MCP admin request failed");
  }
  return response.json() as Promise<T>;
}

export function listAdminMcpServices(signal?: AbortSignal): Promise<AdminMcpServiceListResponse> {
  return adminRequest<AdminMcpServiceListResponse>("/services", { signal });
}

export function listAdminMcpEnvNames(signal?: AbortSignal): Promise<{ names: string[] }> {
  return adminRequest<{ names: string[] }>("/env-names", { signal });
}

export function discoverAdminMcpOAuth(
  url: string,
  allowHttp?: boolean,
): Promise<DiscoveredOAuthMetadata> {
  return adminRequest<DiscoveredOAuthMetadata>("/oauth/discover", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url, allow_http: allowHttp }),
  });
}

export interface McpCatalog {
  tools: string[];
  excluded_tools?: string[];
  catalog_revision?: string;
}

export function testAdminMcpService(
  payload: AdminMcpServiceTestPayload | { id: string; include_policy?: boolean },
): Promise<McpCatalog> {
  return adminRequest<McpCatalog>("/services/test", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function saveAdminMcpService(
  serviceId: string,
  payload: AdminMcpServiceWritePayload,
): Promise<{ service: AdminMcpService; capabilities: AdminMcpCapabilities }> {
  return adminRequest<{ service: AdminMcpService; capabilities: AdminMcpCapabilities }>(
    `/services/${encodeURIComponent(serviceId)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
}

export function setAdminMcpServiceDefault(
  serviceId: string,
  isDefault: boolean,
): Promise<{ service: AdminMcpService; capabilities: AdminMcpCapabilities }> {
  return adminRequest<{ service: AdminMcpService; capabilities: AdminMcpCapabilities }>(
    `/services/${encodeURIComponent(serviceId)}/default`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ default: isDefault }),
    },
  );
}

export function takeoverAdminMcpService(
  serviceId: string,
): Promise<{ service: AdminMcpService; capabilities: AdminMcpCapabilities }> {
  return adminRequest<{ service: AdminMcpService; capabilities: AdminMcpCapabilities }>(
    `/services/${encodeURIComponent(serviceId)}/takeover`,
    { method: "POST" },
  );
}

export function deleteAdminMcpService(
  serviceId: string,
): Promise<{ deleted: boolean; reverted_to_file: boolean }> {
  return adminRequest<{ deleted: boolean; reverted_to_file: boolean }>(
    `/services/${encodeURIComponent(serviceId)}`,
    { method: "DELETE" },
  );
}
