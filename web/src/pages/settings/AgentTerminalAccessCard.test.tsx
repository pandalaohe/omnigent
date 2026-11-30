import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  cleanAgentControlsDocument,
  type AgentControlsDocument,
  type AgentControlsSnapshot,
} from "@/lib/agentControlsApi";
import { AgentTerminalAccessCard } from "./AgentTerminalAccessCard";

const fetchMock = vi.fn<typeof fetch>();

function makeSnapshot(
  document: AgentControlsDocument = { version: 1 },
  overrides: Partial<AgentControlsSnapshot> = {},
): AgentControlsSnapshot {
  const piAllowed = document.agents?.["pi-native"]?.allow_terminals !== false;
  const claudeAllowed = document.agents?.["claude-native"]?.allow_terminals !== false;
  return {
    version: 1,
    unreadable: false,
    warnings: [],
    document,
    tiers: {},
    agents: {
      "pi-native": {
        harness: "pi-native",
        customized: false,
        allow_terminals: piAllowed,
        supports_composite: true,
        composite_relabel_only: true,
        known_modes: [],
        entries: [],
      },
      "claude-native": {
        harness: "claude-native",
        customized: false,
        allow_terminals: claudeAllowed,
        supports_composite: false,
        composite_relabel_only: false,
        known_modes: [],
        entries: [],
      },
    },
    ...overrides,
  };
}

function renderCard(harness = "pi-native") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <AgentTerminalAccessCard harness={harness} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("AgentTerminalAccessCard", () => {
  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("defaults on, labels all-hosts scope, and toggles off and back on while preserving permission overrides", async () => {
    let savedDoc: AgentControlsDocument = {
      version: 1,
      agents: {
        "pi-native": {
          permission: { entries: { auto: { native: { mode: "auto" } } } },
        },
        "claude-native": {
          allow_terminals: false,
        },
      },
    };
    const patches: unknown[] = [];

    fetchMock.mockImplementation(async (input, init) => {
      const url =
        typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/v1/agent-controls")) {
        return new Response(JSON.stringify(makeSnapshot(savedDoc)), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/v1/me/preferences/agent_controls") && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as { value: AgentControlsDocument };
        patches.push(body.value);
        savedDoc = body.value;
        return new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response("not found", { status: 404 });
    });

    const user = userEvent.setup();
    renderCard("pi-native");

    const toggle = await screen.findByTestId("agent-allow-terminals-pi-native");
    await waitFor(() => expect(toggle).not.toBeDisabled());
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("agent-terminal-access-scope")).toHaveTextContent(
      /all hosts|所有主机/i,
    );

    // Toggle OFF
    await user.click(toggle);
    await waitFor(() =>
      expect(screen.getByTestId("agent-terminal-access-status")).toHaveTextContent(
        /disabled|关闭/i,
      ),
    );
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(patches[0]).toEqual({
      version: 1,
      agents: {
        "pi-native": {
          allow_terminals: false,
          permission: { entries: { auto: { native: { mode: "auto" } } } },
        },
        "claude-native": {
          allow_terminals: false,
        },
      },
    });

    // Toggle back ON -> allow_terminals omitted sparsely while permission override stays.
    await user.click(toggle);
    await waitFor(() =>
      expect(screen.getByTestId("agent-terminal-access-status")).toHaveTextContent(/enabled|允许/i),
    );
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(patches[1]).toEqual({
      version: 1,
      agents: {
        "pi-native": {
          permission: { entries: { auto: { native: { mode: "auto" } } } },
        },
        "claude-native": {
          allow_terminals: false,
        },
      },
    });
  });

  it("reverts state and shows an error alert when saving fails", async () => {
    fetchMock.mockImplementation(async (input, init) => {
      const url =
        typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/v1/agent-controls")) {
        return new Response(JSON.stringify(makeSnapshot()), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/v1/me/preferences/agent_controls") && init?.method === "PATCH") {
        return new Response(JSON.stringify({ detail: "storage quota exceeded" }), {
          status: 400,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response("not found", { status: 404 });
    });

    const user = userEvent.setup();
    renderCard("pi-native");

    const toggle = await screen.findByTestId("agent-allow-terminals-pi-native");
    await waitFor(() => expect(toggle).not.toBeDisabled());
    await user.click(toggle);

    const status = await screen.findByTestId("agent-terminal-access-status");
    expect(status).toHaveAttribute("role", "alert");
    expect(status).toHaveTextContent("storage quota exceeded");
    expect(toggle).toHaveAttribute("aria-checked", "true");
  });

  it("omits the card when the server does not expose /v1/agent-controls", async () => {
    fetchMock.mockResolvedValue(new Response("not found", { status: 404 }));
    renderCard("pi-native");
    await waitFor(() =>
      expect(screen.queryByTestId("agent-terminal-access-card")).not.toBeInTheDocument(),
    );
  });

  it("disables the switch and warns when saved controls are unreadable", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify(makeSnapshot({ version: 1 }, { unreadable: true })), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    renderCard("pi-native");
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByTestId("agent-allow-terminals-pi-native")).toBeDisabled();
  });

  it("re-reads latest server agent_controls before saving so concurrent edits are preserved", async () => {
    let serverDoc: AgentControlsDocument = { version: 1 };
    let getCount = 0;
    const savedDocs: AgentControlsDocument[] = [];

    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.endsWith("/v1/agent-controls") && method === "GET") {
        getCount += 1;
        // Simulate another tab saving a permission override + codex restriction after mount.
        if (getCount >= 2) {
          serverDoc = {
            version: 1,
            agents: {
              "claude-native": {
                permission: { entries: { auto: { native: { mode: "custom-auto" } } } },
              },
              "codex-native": { allow_terminals: false },
              ...(serverDoc.agents ?? {}),
            },
          };
        }
        return new Response(JSON.stringify(makeSnapshot(serverDoc)), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/v1/me/preferences/agent_controls") && method === "PATCH") {
        const body = JSON.parse(String(init?.body ?? "{}")) as { value: AgentControlsDocument };
        serverDoc = body.value;
        savedDocs.push(body.value);
        return new Response(JSON.stringify({ namespace: "agent_controls", value: serverDoc }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response("not found", { status: 404 });
    });

    const user = userEvent.setup();
    renderCard("pi-native");

    const toggle = await screen.findByTestId("agent-allow-terminals-pi-native");
    await waitFor(() => expect(toggle).not.toBeDisabled());
    await user.click(toggle);

    await waitFor(() => expect(savedDocs).toHaveLength(1));
    expect(savedDocs[0]).toEqual({
      version: 1,
      agents: {
        "claude-native": {
          permission: { entries: { auto: { native: { mode: "custom-auto" } } } },
        },
        "codex-native": { allow_terminals: false },
        "pi-native": { allow_terminals: false },
      },
    });
  });

  it("aborts save without PATCH when pre-save refresh fails", async () => {
    let getCount = 0;
    let patchCount = 0;

    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.endsWith("/v1/agent-controls") && method === "GET") {
        getCount += 1;
        if (getCount === 1) {
          return new Response(JSON.stringify(makeSnapshot()), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response("server error", { status: 503 });
      }
      if (url.endsWith("/v1/me/preferences/agent_controls") && method === "PATCH") {
        patchCount += 1;
        return new Response(
          JSON.stringify({ namespace: "agent_controls", value: { version: 1 } }),
          {
            status: 200,
            headers: { "Content-Type": "application/json" },
          },
        );
      }
      return new Response("not found", { status: 404 });
    });

    const user = userEvent.setup();
    renderCard("pi-native");

    const toggle = await screen.findByTestId("agent-allow-terminals-pi-native");
    await waitFor(() => expect(toggle).not.toBeDisabled());
    await user.click(toggle);

    const status = await screen.findByTestId("agent-terminal-access-status");
    expect(status).toHaveAttribute("role", "alert");
    expect(status).toHaveTextContent(/503/);
    expect(patchCount).toBe(0);
    expect(toggle).toHaveAttribute("aria-checked", "true");
  });

  it("cleanAgentControlsDocument keeps allow_terminals=false even when permission is absent", () => {
    expect(
      cleanAgentControlsDocument({
        version: 1,
        agents: {
          "ag-acp": { allow_terminals: false },
          "codex-native": { allow_terminals: true },
        },
      }),
    ).toEqual({
      version: 1,
      agents: {
        "ag-acp": { allow_terminals: false },
      },
    });
  });
});
