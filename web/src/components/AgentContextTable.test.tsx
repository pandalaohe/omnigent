import { cleanup, screen, within, render as rtlRender } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { HarnessAccount, Host } from "@/hooks/useHosts";
import type { InstructionLayers, InstructionPreview } from "@/hooks/useInstructionLayers";
import { AgentContextTable, AgentPromptCard } from "./AgentContextTable";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactElement } from "react";

function render(ui: ReactElement) {
  return rtlRender(ui, {
    wrapper: ({ children }) => (
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        {children}
      </QueryClientProvider>
    ),
  });
}

vi.mock("@/lib/callingDefaultsApi", () => ({ listCallingDefaultCatalogs: async () => [] }));

const mocks = vi.hoisted(() => ({
  layers: undefined as InstructionLayers | undefined,
  preview: undefined as InstructionPreview | undefined,
  error: false,
}));
vi.mock("@/hooks/useInstructionLayers", () => ({
  useInstructionLayers: () => ({
    data: mocks.layers,
    isPending: false,
    isError: mocks.error,
    refetch: vi.fn(),
  }),
  useInstructionPreview: () => ({ data: mocks.preview, isPending: false, isError: false }),
}));

const host: Host = {
  host_id: "host & one",
  name: "Desktop",
  owner: "local",
  status: "online",
  platform: "darwin",
  configured_harnesses: { "codex-native": true, codex: true },
  harness_accounts: {
    codex: {
      kind: "providers",
      providers: [{ id: "example", label: "Example provider", auth_type: "api_key" }],
    },
  },
};
const props = {
  hosts: [host],
  harnesses: ["codex-native", "codex"],
  names: { "codex-native": "Codex", codex: "Codex SDK" },
  agentIds: {},
  capabilities: {},
};
const layers: InstructionLayers = {
  data: [],
  agents: [{ key: "codex", display_name: "Codex", harnesses: ["codex-native", "codex"] }],
  order: [],
  route_sizes: [{ host_id: host.host_id, agent_key: "codex", total_chars: 123 }],
  size_reminder_chars: 1000,
};
afterEach(() => {
  cleanup();
  mocks.layers = undefined;
  mocks.preview = undefined;
  mocks.error = false;
});

describe("agent context lenses", () => {
  it.each([
    ["none", "Not signed in"],
    ["unknown", "Not reported"],
    ["subscription", "Personal subscription"],
    ["chatgpt", "Personal subscription"],
    ["api_key", "API key"],
  ] as const)("describes the %s account state accurately", (kind, label) => {
    render(
      <MemoryRouter>
        <AgentContextTable
          {...props}
          field="provider"
          hosts={[{ ...host, harness_accounts: { codex: { kind } as HarnessAccount } }]}
        />
      </MemoryRouter>,
    );
    expect(screen.getAllByText(label)).toHaveLength(2);
    if (kind === "none" || kind === "unknown")
      expect(screen.queryByText("Personal subscription")).toBeNull();
  });

  it("folds only agents installed on no host while keeping installed agents without provider or prompt on top", () => {
    const winHost: Host = {
      ...host,
      host_id: "win-host",
      name: "Windows box",
      platform: "win32",
      configured_harnesses: { codex: true, "devin-native": false },
    };
    const macHost: Host = {
      ...host,
      configured_harnesses: { "codex-native": true, codex: true, "devin-native": "binary-missing" },
      harness_accounts: { codex: { kind: "none" } as HarnessAccount },
      gateway_inference: { codex: true },
    };
    const { unmount } = render(
      <MemoryRouter>
        <AgentContextTable
          {...props}
          field="provider"
          harnesses={["codex-native", "codex", "devin-native"]}
          names={{ "codex-native": "Codex", codex: "Codex SDK", "devin-native": "Devin" }}
          foldUnavailable
          hosts={[winHost, macHost]}
        />
      </MemoryRouter>,
    );
    expect(screen.getByText("Unity Gateway")).toBeVisible();
    expect(screen.getByText("Not signed in")).toBeVisible();
    expect(screen.getByText("Not on Windows")).toBeVisible();
    expect(screen.queryByText("Devin")).toBeNull();
    expect(screen.getByRole("button", { name: "Not installed (1)" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    unmount();

    render(
      <MemoryRouter>
        <AgentContextTable
          {...props}
          field="prompt"
          harnesses={["codex-native", "codex", "devin-native"]}
          names={{ "codex-native": "Codex", codex: "Codex SDK", "devin-native": "Devin" }}
          foldUnavailable
          hosts={[winHost, macHost]}
        />
      </MemoryRouter>,
    );
    expect(screen.getByText("Codex")).toBeVisible();
    expect(screen.getByText("Codex SDK")).toBeVisible();
    expect(screen.getAllByText("Not available").length).toBeGreaterThan(0);
    expect(screen.queryByText("Devin")).toBeNull();
    expect(screen.getByRole("button", { name: "Not installed (1)" })).toBeVisible();
  });

  it("folds bare acp and needs-auth in-process SDK rows in provider and prompt views", () => {
    const macHost: Host = {
      ...host,
      configured_harnesses: { "codex-native": true, acp: true, "openai-agents": "needs-auth" },
    };
    for (const field of ["provider", "prompt"] as const) {
      const { unmount } = render(
        <MemoryRouter>
          <AgentContextTable
            {...props}
            field={field}
            capabilities={{
              "codex-native": { integration_mode: "native-tui" },
              acp: { integration_mode: "acp-subprocess" },
              "openai-agents": { integration_mode: "sdk-in-process" },
            }}
            harnesses={["codex-native", "acp", "openai-agents"]}
            names={{ "codex-native": "Codex", acp: "ACP", "openai-agents": "OpenAI Agents" }}
            foldUnavailable
            hosts={[macHost]}
          />
        </MemoryRouter>,
      );
      expect(screen.getByText("Codex")).toBeVisible();
      expect(screen.queryByText("ACP")).toBeNull();
      expect(screen.queryByText("OpenAI Agents")).toBeNull();
      expect(screen.getByRole("button", { name: "Not installed (2)" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      unmount();
    }
  });

  it("reads the same Claude account for Native and SDK through the product family", () => {
    render(
      <MemoryRouter>
        <AgentContextTable
          {...props}
          field="provider"
          harnesses={["claude-native", "claude-sdk"]}
          names={{ "claude-native": "Claude Code", "claude-sdk": "Claude SDK" }}
          hosts={[
            {
              ...host,
              configured_harnesses: { "claude-native": true, "claude-sdk": true },
              harness_accounts: { claude: { kind: "api_key" } },
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(screen.getAllByText("API key")).toHaveLength(2);
    expect(screen.queryByText("Not reported")).toBeNull();
  });

  it("shows reported providers as text and leaves selection and editing out", () => {
    render(
      <MemoryRouter>
        <AgentContextTable
          {...props}
          field="provider"
          hosts={[
            { ...host, host_id: "other-host", configured_harnesses: { "claude-native": true } },
            host,
          ]}
        />
      </MemoryRouter>,
    );
    expect(screen.getAllByText("Example provider")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Select cells" })).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.getByRole("link", { name: "Codex details" })).toHaveAttribute(
      "href",
      "/settings/agents/codex-native?host=host%20%26%20one",
    );
    expect(screen.getByText("Codex SDK").closest(".sr-only")).toBeNull();
    expect(screen.getByText("Codex SDK").closest(".pl-4")).toBeNull();
    expect(
      within(screen.getByText("Codex SDK").closest("tr")!).getByTestId("agent-name-mark"),
    ).toHaveTextContent("SDK");
  });

  it("opens the same host and agent in Startup prompts with the composed size", () => {
    mocks.layers = layers;
    render(
      <MemoryRouter>
        <AgentContextTable {...props} field="prompt" />
      </MemoryRouter>,
    );
    expect(screen.getByText("Codex SDK").closest(".sr-only")).toBeNull();
    for (const link of screen.getAllByRole("link", { name: "123 chars" })) {
      expect(link).toHaveAttribute(
        "href",
        "/settings/instructions?view=route&agent=codex&host=host+%26+one",
      );
    }
    expect(screen.queryByRole("button", { name: /^Edit/ })).toBeNull();
  });

  it("keeps absent Windows cells as text without a control", () => {
    render(
      <MemoryRouter>
        <AgentContextTable {...props} field="provider" hosts={[{ ...host, platform: "win32" }]} />
      </MemoryRouter>,
    );
    const cell = screen.getByText("Not on Windows");
    expect(cell.closest("button")).toBeNull();
  });

  it("keeps a standalone SDK row readable when its native product is unavailable", () => {
    render(
      <MemoryRouter>
        <AgentContextTable {...props} field="provider" harnesses={["codex"]} />
      </MemoryRouter>,
    );
    expect(screen.getByText("Codex SDK")).not.toHaveClass("sr-only");
    expect(screen.getByRole("link", { name: "Codex SDK details" })).toBeInTheDocument();
  });

  it("shows composed prompt layers without offering an editor on the detail page", () => {
    mocks.layers = layers;
    mocks.preview = {
      subject: { name: "Codex", harness: "codex-native" },
      route: { host_id: host.host_id, agent_key: "codex", child: false, peer: true, spawn: true },
      parts: [
        {
          kind: "shared",
          scope: "shared",
          text: "Example shared instructions",
          chars: 27,
          sent: true,
          readonly: false,
        },
      ],
      text: "Example shared instructions",
      total_chars: 27,
      framework_unavailable: false,
    };
    render(
      <MemoryRouter>
        <AgentPromptCard harness="codex-native" host={host} />
      </MemoryRouter>,
    );
    const prompt = screen.getByRole("region", { name: "Prompt" });
    expect(within(prompt).getByText("shared · 27 chars")).toBeInTheDocument();
    expect(
      within(prompt).getByRole("link", { name: "Edit in Startup prompts" }),
    ).toBeInTheDocument();
    expect(within(prompt).queryByRole("textbox")).toBeNull();
  });
});
