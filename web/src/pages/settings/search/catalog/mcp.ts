import { settingsEntry } from "./types";

export const MCP_SERVICES_ENTRY = settingsEntry({
  id: "mcp-services",
  available: (availability) => availability.mcpServices,
  section: "mcp",
  label: "Managed MCP services",
  description:
    "Connect once, then add these tools to any session. Your accounts are reused across sessions on local machines, remote hosts, and sandboxes in this workspace.",
  keywords: [
    "mcp",
    "tools",
    "services",
    "connect",
    "token",
    "oauth",
    "accounts",
    "api key",
    "add service",
    "paste",
    "command",
    "claude",
    "codex",
  ],
  parts: {
    add: "Add service",
    pasteCommand: "Paste install command",
    applyCommand: "Fill fields",
  },
  presence: {
    add: { states: ["admin"] },
    pasteCommand: { overlay: "add", states: ["admin"] },
    applyCommand: { overlay: "add", states: ["admin"] },
  },
  overlays: {
    add: { dialogActions: ["Cancel", "Add service", "Save changes"], captured: true },
  },
  // The server's services: each card's own actions, by name; none of their data is searchable.
  regions: {
    scopes: { rowActions: { select: { dataName: true } } },
    services: {
      rowActions: {
        connect: "Connect",
        updateToken: "Update token",
        reconnect: "Reconnect",
        test: "Test connection",
        disconnect: "Disconnect",
        saveToken: "Save token",
        manageAccount: "Manage account in Sandbox Integrations",
        manageHere: "Manage here",
        toggleDefault: "Default for new sessions",
        edit: "Edit",
        remove: "Remove",
      },
      rowFields: { token: { before: "Token for " } },
      rowOverlays: {
        remove: {
          rowActions: {
            cancel: "Cancel",
            remove: "Remove service",
          },
        },
      },
    },
  },
});

export const BLIND_SECRET_SOURCES_ENTRY = settingsEntry({
  id: "blind-secret-sources",
  available: (availability) => availability.blindCredentials,
  section: "mcp",
  label: "Secret sources",
  description:
    "Connect external secret stores for blind credential lookup without exposing secret values to agents.",
  keywords: [
    "secret",
    "secrets",
    "credentials",
    "blind",
    "bitwarden",
    "1password",
    "vault",
    "openbao",
    "password manager",
    "token",
  ],
  regions: {
    sources: {
      rowActions: {
        connect: "Connect",
        replace: "Replace",
        cancel: "Cancel",
        test: "Test",
        remove: "Remove",
        continue: "Continue to credential",
      },
      rowOverlays: {
        continue: {
          rowActions: {
            save: "Save",
          },
          rowFields: {
            token: { before: "Access token for " },
          },
        },
      },
    },
    fields: {
      rowFields: {
        configuration: { before: "Configuration for " },
      },
    },
  },
});

export const MCP_SETTINGS = [MCP_SERVICES_ENTRY, BLIND_SECRET_SOURCES_ENTRY] as const;
