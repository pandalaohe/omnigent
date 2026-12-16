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

export const MCP_SETTINGS = [MCP_SERVICES_ENTRY] as const;
