import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { AgentHarnessPicker } from "./NewChatDialog";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { Host } from "@/hooks/useHosts";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { StoryQueryRouter } from "@/storybook/StoryProviders";
import { TooltipProvider } from "@/components/ui/tooltip";
import { writeHideUnconfiguredHarnesses } from "@/lib/harnessVisibilityPreferences";
import {
  HIDDEN_PICKER_AGENTS_STORAGE_KEY,
  writeHiddenPickerAgents,
} from "@/lib/pickerEntryVisibility";

const agent = (
  overrides: Partial<AvailableAgent> &
    Pick<AvailableAgent, "id" | "name" | "display_name" | "harness">,
): AvailableAgent => ({
  description: null,
  skills: [],
  builtin: true,
  ...overrides,
});

const claude = agent({
  id: "agent-claude",
  name: "claude-native-ui",
  display_name: "Claude Code",
  harness: "claude-native",
});
const codex = agent({
  id: "agent-codex",
  name: "codex-native-ui",
  display_name: "Codex",
  harness: "codex-native",
});
const pi = agent({
  id: "agent-pi",
  name: "pi-native-ui",
  display_name: "Pi",
  harness: "pi-native",
});
const openCode = agent({
  id: "agent-opencode",
  name: "opencode-native-ui",
  display_name: "OpenCode",
  harness: "opencode-native",
});
const kiro = agent({
  id: "agent-kiro",
  name: "kiro-native-ui",
  display_name: "Kiro",
  harness: "kiro-native",
});
const cursor = agent({
  id: "agent-cursor",
  name: "cursor-native-ui",
  display_name: "Cursor",
  harness: "cursor-native",
});
const goose = agent({
  id: "agent-goose",
  name: "goose-native-ui",
  display_name: "Goose",
  harness: "goose-native",
});
const qwen = agent({
  id: "agent-qwen",
  name: "qwen-native-ui",
  display_name: "Qwen Code",
  harness: "qwen-native",
});
const agAcp = agent({
  id: "agent-ag-acp",
  name: "ag-acp",
  display_name: "AG ACP",
  harness: "ag-acp",
  acpHarness: true,
});
const agNative = agent({
  id: "agent-ag-native",
  name: "antigravity-native-ui",
  display_name: "AG",
  harness: "antigravity-native",
});
const agGeneric = agent({
  id: "agent-acp-ag",
  name: "acp:ag",
  display_name: "AG",
  harness: "acp:ag",
  acpHarness: true,
});
const codexSdk = agent({
  id: "agent-codex-sdk",
  name: "codex-sdk",
  display_name: "Codex SDK",
  harness: "codex",
  product_of: "codex",
  integration_mode: "cli-subprocess",
});
const polly = agent({
  id: "agent-polly",
  name: "polly",
  display_name: "Polly",
  harness: "claude-sdk",
});
const debby = agent({
  id: "agent-debby",
  name: "debby",
  display_name: "Debby",
  harness: "claude-sdk",
});

const readyHost: Host = {
  host_id: "host-test",
  name: "Dev Box",
  owner: "developer",
  status: "online",
  configured_harnesses: {
    "claude-sdk": true,
    "claude-native": true,
    "codex-native": true,
    codex: true,
    "cursor-native": true,
    "pi-native": true,
    "opencode-native": true,
    "kiro-native": true,
    "goose-native": true,
    "qwen-native": true,
    "ag-acp": true,
    "antigravity-native": true,
    "acp:ag": true,
  },
};

function renderPicker(props: {
  open?: boolean;
  openNonce?: number;
  autoHarnessAvailable?: boolean;
  onSelectAutoHarness?: () => void;
  selectedConfigContent?: React.ReactNode;
  onOpenChange?: (open: boolean) => void;
  harnessEntries: AvailableAgent[];
  agentEntries?: AvailableAgent[];
  effectiveAgentId?: string | null;
  defaultAgentId?: string | null;
  agentLabel?: string;
  allowCreateCustomAgent?: boolean;
  sandboxSelected?: boolean;
  /** The deployment's curated roster. */
  curatedEntries?: AvailableAgent[];
  entriesFailed?: boolean;
  hasAgents?: boolean;
  host?: Host | null;
  hosts?: readonly Host[];
  onSelectHost?: (hostId: string) => void;
  onPrefetchEntries?: (ids: string[]) => void;
}) {
  const picker = (open = props.open, openNonce = props.openNonce) => (
    <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
      <StoryQueryRouter>
        <TooltipProvider>
          <AgentHarnessPicker
            open={open}
            openNonce={openNonce}
            autoHarnessAvailable={props.autoHarnessAvailable}
            onSelectAutoHarness={props.onSelectAutoHarness}
            selectedConfigContent={props.selectedConfigContent}
            onOpenChange={props.onOpenChange}
            agentEntries={props.agentEntries ?? []}
            harnessEntries={props.harnessEntries}
            curatedEntries={props.curatedEntries}
            entriesFailed={props.entriesFailed}
            onPrefetchEntries={props.onPrefetchEntries}
            effectiveAgentId={props.effectiveAgentId ?? null}
            defaultAgentId={props.defaultAgentId}
            agentLabel={props.agentLabel ?? "Picker"}
            hasAgents={props.hasAgents ?? true}
            host={props.host === undefined ? readyHost : props.host}
            hosts={props.hosts}
            onSelectHost={props.onSelectHost}
            onSelectAgent={() => undefined}
            pendingAgent={null}
            pendingAgentId="pending-agent"
            onSelectPending={() => undefined}
            onCreateCustomAgent={() => undefined}
            sandboxSelected={props.sandboxSelected ?? false}
            allowCreateCustomAgent={props.allowCreateCustomAgent ?? true}
          />
        </TooltipProvider>
      </StoryQueryRouter>
    </CapabilitiesProvider>
  );
  const view = render(picker());
  return {
    ...view,
    rerenderOpen: (open: boolean) => view.rerender(picker(open)),
    rerenderNonce: (nonce: number) => view.rerender(picker(props.open, nonce)),
  };
}

async function openPicker(): Promise<void> {
  await userEvent.click(screen.getByTestId("new-chat-landing-agent-select"));
}

/** Harness rows rendered inline, i.e. not inside the "Other..." submenu. */
function inlineHarnessIds(ids: string[]): string[] {
  return ids.filter((id) => screen.queryByTestId(`new-chat-landing-agent-${id}`) !== null);
}

const row = (id: string) => screen.queryByTestId(`new-chat-landing-agent-${id}`);

afterEach(() => {
  cleanup();
  window.localStorage.removeItem(HIDDEN_PICKER_AGENTS_STORAGE_KEY);
  writeHideUnconfiguredHarnesses(false);
});

describe("AgentHarnessPicker inline harness list", () => {
  it("lets a parent control visibility while reporting close requests", async () => {
    const onOpenChange = vi.fn();
    const onPrefetchEntries = vi.fn();
    const view = renderPicker({
      harnessEntries: [claude],
      open: true,
      onOpenChange,
      onPrefetchEntries,
    });
    expect(onPrefetchEntries).toHaveBeenCalledWith([claude.id]);
    expect(screen.getByRole("menu")).toBeVisible();
    await userEvent.click(screen.getByTestId(`new-chat-landing-agent-${claude.id}`));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.getByRole("menu")).toBeVisible();
    view.rerenderOpen(false);
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    view.rerenderOpen(true);
    expect(screen.getByRole("menu")).toBeVisible();
    expect(onPrefetchEntries).toHaveBeenCalledTimes(2);
  });

  it("requests controlled hotkey opens and resets configuration before Smart Routing selection", async () => {
    const onOpenChange = vi.fn();
    const onSelectAutoHarness = vi.fn();
    const view = renderPicker({
      harnessEntries: [claude],
      effectiveAgentId: claude.id,
      open: false,
      openNonce: 0,
      onOpenChange,
      autoHarnessAvailable: true,
      onSelectAutoHarness,
      selectedConfigContent: <button type="button">Configured model</button>,
    });
    view.rerenderNonce(1);
    expect(onOpenChange).toHaveBeenCalledWith(true);
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    view.rerenderOpen(true);
    expect(await screen.findByRole("button", { name: "Configured model" })).toBeVisible();
    view.rerenderOpen(false);
    view.rerenderOpen(true);
    expect(screen.queryByRole("button", { name: "Configured model" })).not.toBeInTheDocument();
    onOpenChange.mockClear();
    await userEvent.click(screen.getByTestId("new-chat-landing-harness-smart-routing"));
    expect(onSelectAutoHarness).toHaveBeenCalledOnce();
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("shows up to 6 installed agents in the top list with no Harnesses or SDK split", async () => {
    renderPicker({
      harnessEntries: [claude, codex, openCode, pi, cursor, kiro, goose],
      agentEntries: [codexSdk, polly, debby],
      effectiveAgentId: claude.id,
      defaultAgentId: pi.id,
    });
    await openPicker();

    expect(
      screen.queryByText("Harnesses", { selector: "[data-harness-menu-section-label]" }),
    ).toBeNull();
    expect(screen.queryByText("SDK", { selector: "[data-harness-menu-section-label]" })).toBeNull();
    expect(screen.getByTestId("new-chat-landing-picker-host-header")).toHaveTextContent(
      "Host · Dev Box",
    );
    // Default agent (Pi) leads, then up to 6 total installed entries inline.
    const inline = inlineHarnessIds([
      pi.id,
      claude.id,
      codex.id,
      openCode.id,
      cursor.id,
      kiro.id,
      goose.id,
      codexSdk.id,
    ]);
    expect(inline).toHaveLength(6);
    expect(inline[0]).toBe(pi.id);
    expect(screen.getByTestId("new-chat-landing-harness-more")).toHaveTextContent("More (2)");
    // Multi-agent section appears last with Polly and Debby.
    expect(screen.getByTestId("new-chat-landing-multi-agent-header")).toHaveTextContent(
      "Multi-agent",
    );
    expect(row(polly.id)).toBeInTheDocument();
    expect(row(debby.id)).toBeInTheDocument();
    expect(screen.queryByTestId("new-chat-landing-curated")).toBeNull();
  });

  it("shows fewer than 6 inline when fewer agents are installed and folds not-installed last with labels", async () => {
    const partialHost: Host = {
      ...readyHost,
      configured_harnesses: {
        "claude-native": true,
        "codex-native": true,
        "pi-native": false,
        "kiro-native": "binary-missing",
        "claude-sdk": true,
      },
    };
    renderPicker({
      harnessEntries: [claude, codex, pi, kiro],
      agentEntries: [polly],
      host: partialHost,
    });
    await openPicker();

    expect(inlineHarnessIds([claude.id, codex.id, pi.id, kiro.id])).toEqual([claude.id, codex.id]);
    const foldToggle = screen.getByTestId("new-chat-landing-harness-more");
    expect(foldToggle).toHaveAttribute("aria-expanded", "false");
    expect(foldToggle).toHaveTextContent("Not installed (2)");

    await userEvent.click(foldToggle);
    expect(foldToggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId(`new-chat-landing-agent-status-${pi.id}`)).toHaveTextContent(
      "Not installed",
    );
    expect(screen.getByTestId(`new-chat-landing-agent-status-${kiro.id}`)).toHaveTextContent(
      "Not installed",
    );
  });

  it("surfaces AG once via ag-acp and keeps native AG and acp:ag distinctly labelled in the folded section", async () => {
    renderPicker({
      harnessEntries: [claude, codex, agAcp, agNative, agGeneric],
      agentEntries: [polly],
    });
    await openPicker();

    expect(row(agAcp.id)).toBeInTheDocument();
    expect(row(agNative.id)).toBeNull();
    expect(row(agGeneric.id)).toBeNull();

    await userEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    expect(row(agNative.id)).toHaveTextContent("AG (Native)");
    expect(row(agGeneric.id)).toHaveTextContent("AG (acp:ag)");
  });

  it("lets the user pick a host at the top of the picker when none is selected yet", async () => {
    const hostA: Host = {
      host_id: "host-a",
      name: "Host A",
      owner: "developer",
      status: "online",
      configured_harnesses: { "claude-native": true, "codex-native": false },
    };
    const hostB: Host = {
      host_id: "host-b",
      name: "Host B",
      owner: "developer",
      status: "online",
      configured_harnesses: { "claude-native": false, "codex-native": true },
    };
    renderPicker({
      harnessEntries: [claude, codex],
      host: null,
      hosts: [hostA, hostB],
    });
    await openPicker();

    expect(screen.getByTestId("new-chat-landing-picker-host-bar")).toBeVisible();
    expect(screen.getByTestId("new-chat-landing-picker-select-host")).toBeVisible();
    expect(row(claude.id)).toBeNull();

    await userEvent.click(screen.getByTestId("new-chat-landing-picker-host-host-b"));
    expect(row(codex.id)).toBeVisible();
    expect(row(claude.id)).toBeNull();

    await userEvent.click(screen.getByTestId("new-chat-landing-picker-host-host-a"));
    expect(row(claude.id)).toBeVisible();
    expect(row(codex.id)).toBeNull();
  });

  it("switches host directly from the top bar as keyboard-navigable menu radio items", async () => {
    const onSelectHost = vi.fn();
    const hostB: Host = { ...readyHost, host_id: "host-b", name: "Host B" };
    renderPicker({
      harnessEntries: [claude, codex],
      host: readyHost,
      hosts: [readyHost, hostB],
      onSelectHost,
    });
    await openPicker();

    const hostARadio = screen.getByTestId("new-chat-landing-picker-host-host-test");
    const hostBRadio = screen.getByTestId("new-chat-landing-picker-host-host-b");
    expect(hostARadio).toHaveAttribute("role", "menuitemradio");
    expect(hostARadio).toHaveAttribute("aria-checked", "true");
    expect(hostBRadio).toHaveAttribute("role", "menuitemradio");
    expect(hostBRadio).toHaveAttribute("aria-checked", "false");

    await userEvent.click(hostBRadio);
    expect(onSelectHost).toHaveBeenCalledTimes(1);
    expect(onSelectHost).toHaveBeenCalledWith("host-b");
    // Menu stays open after switching host so the user sees the new host's agents.
    expect(screen.getByRole("menu")).toBeVisible();
  });

  it("disables offline hosts in the top host switcher so they cannot be selected", async () => {
    const onSelectHost = vi.fn();
    const offlineHost: Host = {
      ...readyHost,
      host_id: "host-off",
      name: "Offline Box",
      status: "offline",
    };
    renderPicker({
      harnessEntries: [claude, codex],
      host: readyHost,
      hosts: [readyHost, offlineHost],
      onSelectHost,
    });
    await openPicker();

    const offlineRadio = screen.getByTestId("new-chat-landing-picker-host-host-off");
    expect(offlineRadio).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(offlineRadio);
    expect(onSelectHost).not.toHaveBeenCalled();
  });

  it("expands the fold on desktop model-picker shortcut when the selected agent is folded", async () => {
    const onOpenChange = vi.fn();
    const view = renderPicker({
      harnessEntries: [claude, codex, openCode, pi, cursor, kiro, goose],
      effectiveAgentId: goose.id,
      open: false,
      openNonce: 0,
      onOpenChange,
      selectedConfigContent: <button type="button">Goose model</button>,
    });

    view.rerenderNonce(1);
    expect(onOpenChange).toHaveBeenCalledWith(true);
    view.rerenderOpen(true);

    expect(screen.getByTestId("new-chat-landing-folded-section")).toBeVisible();
    expect(await screen.findByRole("button", { name: "Goose model" })).toBeVisible();
  });

  it("keeps multi-agent section last, after top agents and the folded toggle", async () => {
    renderPicker({
      harnessEntries: [claude, codex, openCode, pi, cursor, kiro, goose, qwen],
      agentEntries: [polly, debby],
    });
    await openPicker();

    const foldToggle = screen.getByTestId("new-chat-landing-harness-more");
    const multiHeader = screen.getByTestId("new-chat-landing-multi-agent-header");
    expect(
      foldToggle.compareDocumentPosition(multiHeader) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      multiHeader.compareDocumentPosition(row(polly.id)!) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("renders only the Multi-agent section when there are no single-agent harnesses", async () => {
    renderPicker({ harnessEntries: [], agentEntries: [polly] });
    await openPicker();

    expect(screen.queryByText("Harnesses")).toBeNull();
    expect(screen.getByText("Multi-agent")).toBeInTheDocument();
  });
});

describe("AgentHarnessPicker Multi-agent group header", () => {
  it("renders the header when a bundle agent is present", async () => {
    renderPicker({ harnessEntries: [claude], agentEntries: [polly] });
    await openPicker();

    expect(screen.getByText("Multi-agent")).toBeInTheDocument();
  });

  it("omits the header when there is nothing to put under it", async () => {
    // Trimmed deployment, no custom agents, and no create action (a managed
    // sandbox has no upload path) — a bare "Multi-agent" heading would sit above
    // an empty group.
    renderPicker({
      harnessEntries: [claude],
      agentEntries: [],
      sandboxSelected: true,
      allowCreateCustomAgent: false,
    });
    await openPicker();

    expect(screen.queryByText("Multi-agent")).toBeNull();
    expect(row(claude.id)).toBeInTheDocument();
  });
});

it("omits the rule above a Multi-agent group that will not render", async () => {
  // Same leftover as the header: a trimmed deployment with no bundle agents
  // and no custom group would otherwise close the menu with a divider and
  // nothing under it.
  renderPicker({
    harnessEntries: [claude],
    agentEntries: [],
    allowCreateCustomAgent: false,
    sandboxSelected: true,
  });
  await openPicker();

  expect(screen.queryByText("Multi-agent")).toBeNull();
  const menu = screen.getByRole("menu");
  expect(menu.querySelectorAll('[role="separator"]')).toHaveLength(0);
});

// Tests the curated menu shape; landing selection is covered in NewChatDialog.test.tsx.
describe("a curated New Chat picker", () => {
  const curatedLabels = () =>
    [
      ...screen
        .getByTestId("new-chat-landing-curated")
        .querySelectorAll("[data-harness-menu-choice-label]"),
    ].map((node) => node.querySelector(".wrap-anywhere")?.textContent);

  it.each([
    // The deployment's own pick leads, which is the point of configuring it.
    { roster: "two agents", curatedEntries: [polly, codex], labels: ["Polly", "Codex"] },
    // One agent is the common case: the picker collapses to that row.
    { roster: "one agent", curatedEntries: [polly], labels: ["Polly"] },
  ])(
    "offers exactly the handed-down $roster, in that order",
    async ({ curatedEntries, labels }) => {
      renderPicker({ harnessEntries: [claude, codex], agentEntries: [polly], curatedEntries });
      await openPicker();

      expect(curatedLabels()).toEqual(labels);
      expect(screen.queryByText("Claude Code")).toBeNull();
    },
  );

  it("drops the groups and actions that can no longer lead anywhere", async () => {
    renderPicker({
      harnessEntries: [claude, codex],
      agentEntries: [polly],
      curatedEntries: [polly, codex],
    });
    await openPicker();

    // No Harnesses heading: the roster is one list, not a split one.
    expect(screen.queryByText("Harnesses")).toBeNull();
    // Nothing is folded away, so there is no "Other..." to open.
    expect(screen.queryByTestId("new-chat-landing-harness-more")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-custom-agents")).toBeNull();
    // Creating an agent would produce one the picker then refuses to show.
    expect(screen.queryByTestId("new-chat-landing-create-agent")).toBeNull();
  });

  it.each([false, true])("opens an empty curated menu with saved selection=%s", async (saved) => {
    renderPicker({
      harnessEntries: [claude],
      curatedEntries: [],
      hasAgents: saved,
      agentLabel: "Cursor",
      effectiveAgentId: saved ? "saved-cursor" : null,
    });

    const trigger = screen.getByTestId("new-chat-landing-agent-select");
    expect(trigger).toBeEnabled();
    expect(trigger).toHaveAccessibleName(saved ? "Cursor" : "No agents");
    expect(trigger).toHaveTextContent(saved ? "Cursor" : "No agents");
    await openPicker();
    expect(screen.getByTestId("new-chat-landing-no-agents")).toHaveTextContent(
      "limits which agents New Chat offers",
    );
    expect(row(claude.id)).toBeNull();
  });

  it("leaves the host-first menu alone when no curation is handed down", async () => {
    // Also what every other embedder gets: curation is the landing's to pass.
    renderPicker({ harnessEntries: [claude, codex], agentEntries: [polly] });
    await openPicker();

    expect(screen.getByTestId("new-chat-landing-picker-host-header")).toBeVisible();
    // Creating stays reachable, in the submenu that groups custom agents.
    expect(screen.getByTestId("new-chat-landing-custom-agents")).toBeVisible();
  });

  describe("with unconfigured harnesses hidden", () => {
    // Codex is not set up on this host; Claude Code and Polly are.
    const partialHost: Host = {
      ...readyHost,
      configured_harnesses: {
        "claude-native": true,
        "codex-native": "binary-missing",
        "claude-sdk": true,
      },
    };
    afterEach(() => localStorage.clear());

    it("hides an unconfigured harness from the curated list, keeping the order", async () => {
      writeHideUnconfiguredHarnesses(true);
      renderPicker({
        harnessEntries: [claude, codex],
        agentEntries: [polly],
        curatedEntries: [polly, codex, claude],
        host: partialHost,
      });
      await openPicker();

      expect(curatedLabels()).toEqual(["Polly", "Claude Code"]);
    });

    it("keeps the selected harness in the list even when it is unconfigured", async () => {
      writeHideUnconfiguredHarnesses(true);
      renderPicker({
        harnessEntries: [claude, codex],
        agentEntries: [polly],
        curatedEntries: [polly, codex, claude],
        effectiveAgentId: codex.id,
        host: partialHost,
      });
      await openPicker();

      expect(curatedLabels()).toEqual(["Polly", "Codex", "Claude Code"]);
    });

    it("explains an empty list that the preference, not the deployment, emptied", async () => {
      writeHideUnconfiguredHarnesses(true);
      renderPicker({ harnessEntries: [codex], curatedEntries: [codex], host: partialHost });
      await openPicker();

      expect(screen.getByTestId("new-chat-landing-no-agents")).toHaveTextContent(
        "hidden by your settings",
      );
    });
  });

  it("blames the fetch, not the deployment, when the roster could not be loaded", async () => {
    // An agents-fetch failure empties the list too, and the trigger still
    // opens; saying the deployment limits the picker would be wrong.
    renderPicker({ harnessEntries: [], curatedEntries: [], entriesFailed: true });
    await openPicker();

    const empty = screen.getByTestId("new-chat-landing-no-agents");
    expect(empty).toHaveTextContent("Agents could not be loaded.");
    expect(empty).toHaveTextContent("Check your connection and try again.");
    expect(empty).not.toHaveTextContent("This deployment limits");
  });

  it("prefetches sandbox support for every curated harness row it shows", async () => {
    const prefetched: string[][] = [];
    renderPicker({
      harnessEntries: [claude, codex, pi],
      agentEntries: [polly],
      curatedEntries: [polly, pi, codex],
      onPrefetchEntries: (ids) => prefetched.push(ids),
    });
    await openPicker();

    // The harness rows the curated list shows, not the grouped menu's inline set.
    expect(prefetched.at(-1)).toEqual([pi.id, codex.id]);
  });

  describe("with entries the user hid", () => {
    it("drops a hidden entry from the curated list, keeping the order", async () => {
      writeHiddenPickerAgents(new Set([codex.name]));
      renderPicker({
        harnessEntries: [claude, codex],
        agentEntries: [polly],
        curatedEntries: [polly, codex, claude],
      });
      await openPicker();

      expect(curatedLabels()).toEqual(["Polly", "Claude Code"]);
    });

    it("points at Settings when the user's hides emptied the curated list", async () => {
      writeHiddenPickerAgents(new Set([polly.name]));
      renderPicker({ harnessEntries: [claude], agentEntries: [polly], curatedEntries: [polly] });
      await openPicker();

      expect(screen.getByTestId("new-chat-landing-no-agents")).toHaveTextContent(
        "Every entry is hidden.",
      );
    });
  });
});

describe("AgentHarnessPicker per-entry visibility", () => {
  it.each([
    ["harness", codex],
    // Polly launches fine here, so only this preference can drop it.
    ["bundle agent", polly],
  ])("drops a hidden %s row", async (_kind, hiddenEntry) => {
    writeHiddenPickerAgents(new Set([hiddenEntry.name]));
    renderPicker({
      harnessEntries: [claude, codex],
      agentEntries: [polly, debby],
      effectiveAgentId: claude.id,
    });
    await openPicker();

    expect(row(hiddenEntry.id)).toBeNull();
    expect(row(claude.id)).toBeInTheDocument();
    expect(row(debby.id)).toBeInTheDocument();
  });

  it("keeps the selected entry visible even when hidden", async () => {
    writeHiddenPickerAgents(new Set([claude.name]));
    renderPicker({ harnessEntries: [claude, codex], effectiveAgentId: claude.id });
    await openPicker();

    expect(row(claude.id)).toBeInTheDocument();
  });

  it("reacts to a change without a remount", async () => {
    renderPicker({ harnessEntries: [claude, codex], effectiveAgentId: claude.id });
    await openPicker();
    expect(row(codex.id)).toBeInTheDocument();

    act(() => writeHiddenPickerAgents(new Set([codex.name])));

    expect(row(codex.id)).toBeNull();
  });

  const claudeOnlyHost: Host = {
    ...readyHost,
    configured_harnesses: { "claude-native": true, "codex-native": false },
  };
  const unconfiguredHost: Host = {
    ...readyHost,
    configured_harnesses: { "claude-native": false, "codex-native": false },
  };
  it.each([
    ["every offered entry is hidden", [claude.name, codex.name, polly.name], readyHost, true],
    ["a hidden ready harness is all that was left", [claude.name], claudeOnlyHost, true],
    ["only a stale name is stored", ["removed-agent"], unconfiguredHost, false],
    ["readiness already removed the hidden harness", [codex.name], unconfiguredHost, false],
  ])(
    "points at Settings only when the hides emptied the picker: %s",
    async (_case, hiddenNames, host, pointsAtSettings) => {
      writeHiddenPickerAgents(new Set(hiddenNames));
      writeHideUnconfiguredHarnesses(true);
      renderPicker({
        harnessEntries: [claude, codex],
        agentEntries: host === readyHost ? [polly] : [],
        effectiveAgentId: null,
        host,
      });
      await openPicker();

      expect(row(claude.id)).toBeNull();
      expect(row(codex.id)).toBeNull();
      expect(screen.queryByTestId("new-chat-landing-all-hidden") !== null).toBe(pointsAtSettings);
    },
  );
});
