import { act, cleanup, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type * as UseChildSessionsModule from "@/hooks/useChildSessions";
import {
  hostShortLabel,
  resetHostAliasesForTest,
  useHostAlias,
  useHostAliases,
} from "@/hooks/useHostAliases";
import type { Host } from "@/hooks/useHosts";
import { hostColor } from "@/lib/hostColors";
import { TASK_BOARD_PREFERENCES_EVENT, TASK_BOARD_STORAGE_KEY } from "@/lib/userPreferencesSync";
import { SubagentsPanel } from "@/shell/SubagentsPanel";
import { SessionEnvironmentLabel } from "@/shell/sessionRowMeta";

vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  ...(await importOriginal<typeof UseChildSessionsModule>()),
  useChildSessions: () => ({ children: CHILDREN, isLoading: false, error: null }),
  usePastChildSessions: () => ({
    children: [],
    isLoading: false,
    error: null,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: () => {},
  }),
}));

const HOSTS: Host[] = [
  { host_id: "host-a", name: "desktop-lab.example.test", owner: "me", status: "online" },
  { host_id: "host-b", name: "buildbox", owner: "me", status: "online" },
];

vi.mock("@/hooks/useHosts", () => ({ useHosts: () => ({ data: HOSTS }) }));

function child(id: string, hostId: string) {
  return {
    id,
    title: `researcher:${id}`,
    task_summary: null,
    tool: "researcher",
    session_name: id,
    current_task_status: "in_progress",
    busy: true,
    last_message_preview: null,
    pending_elicitations_count: 0,
    host_id: hostId,
    cwd: "/opt/work/example",
  };
}

const { CHILDREN } = vi.hoisted(() => ({
  CHILDREN: [] as ReturnType<typeof child>[],
}));

function seedAliases(hostAliases: Record<string, string>) {
  localStorage.setItem(TASK_BOARD_STORAGE_KEY, JSON.stringify({ hostAliases }));
}

function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TooltipProvider delayDuration={0}>
          <SubagentsPanel conversationId="conv_parent" rootSessionId="conv_parent" />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  // The owner test moves this tab's scope; leaving it set would make every
  // later test read the tab-local cache.
  sessionStorage.clear();
  resetHostAliasesForTest();
  CHILDREN.length = 0;
});

afterEach(() => {
  cleanup();
});

describe("hostShortLabel", () => {
  it("uses the alias for a registered host and the first DNS label otherwise", () => {
    expect(hostShortLabel(HOSTS[0], "lab", "fallback")).toBe("lab");
    expect(hostShortLabel(HOSTS[0], "", "fallback")).toBe("desktop");
    expect(hostShortLabel(HOSTS[1], "", "fallback")).toBe("buildbox");
  });

  it("keeps the fallback for unresolved hosts and sandbox provider names", () => {
    expect(hostShortLabel(undefined, "", "host-missing")).toBe("host-missing");
    expect(hostShortLabel({ ...HOSTS[1], sandbox_provider: "modal" }, "ignored", "buildbox")).toBe(
      "buildbox",
    );
  });
});

describe("useHostAliases", () => {
  it("follows a live alias edit", () => {
    seedAliases({ "host-a": "lab" });
    render(<AliasProbe />);
    expect(screen.getByTestId("probe")).toHaveTextContent("lab");

    act(() => {
      seedAliases({ "host-a": "bench" });
      window.dispatchEvent(new Event(TASK_BOARD_PREFERENCES_EVENT));
    });
    expect(screen.getByTestId("probe")).toHaveTextContent("bench");
  });
});

function AliasProbe() {
  const alias = useHostAlias(HOSTS[0].host_id);
  return <span data-testid="probe">{hostShortLabel(HOSTS[0], alias, "fallback")}</span>;
}

describe("SubagentsPanel host names", () => {
  it("labels host groups and child rows with the host short names", () => {
    seedAliases({ "host-a": "lab" });
    CHILDREN.push(child("conv_one", "host-a"), child("conv_two", "host-b"));
    renderPanel();

    const groups = screen.getAllByTestId("subagent-host-group");
    // The short label is the visible text; the registered name rides along for
    // assistive technology, not only a hover title.
    expect(groups[0]!.textContent).toBe("lab (desktop-lab.example.test)1");
    expect(within(groups[0]!).getByText("(desktop-lab.example.test)")).toHaveClass("sr-only");
    expect(groups[1]!.textContent).toBe("buildbox1");
  });
});

describe("alias subscription", () => {
  it("keeps one object identity when an unrelated board preference changes", () => {
    seedAliases({ "host-a": "lab" });
    const seen: ReturnType<typeof useHostAliases>[] = [];
    function Probe() {
      const aliases = useHostAliases();
      seen.push(aliases);
      return null;
    }
    render(<Probe />);
    const first = seen.at(-1)!;

    act(() => {
      localStorage.setItem(
        TASK_BOARD_STORAGE_KEY,
        JSON.stringify({ hostAliases: { "host-a": "lab" }, maxUnits: 12 }),
      );
      window.dispatchEvent(new Event(TASK_BOARD_PREFERENCES_EVENT));
    });
    expect(seen.at(-1)).toBe(first);

    // A storage write for an unrelated key never reparses.
    act(() => {
      localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ show: [] }));
      window.dispatchEvent(new StorageEvent("storage", { key: "omnigent:sidebar-view" }));
    });
    expect(seen.at(-1)).toBe(first);

    act(() => {
      seedAliases({ "host-a": "bench" });
      window.dispatchEvent(new Event(TASK_BOARD_PREFERENCES_EVENT));
    });
    expect(seen.at(-1)).not.toBe(first);
    expect(seen.at(-1)!["host-a"]).toBe("bench");
  });

  it("notifies nobody when a relevant event changes no alias", () => {
    seedAliases({ "host-a": "lab" });
    let renders = 0;
    function Probe() {
      useHostAliases();
      renders += 1;
      return null;
    }
    render(<Probe />);
    const baseline = renders;

    act(() => {
      // Same aliases, an unrelated field: a parse, but no change to publish.
      localStorage.setItem(
        TASK_BOARD_STORAGE_KEY,
        JSON.stringify({ hostAliases: { "host-a": "lab" }, maxUnits: 3 }),
      );
      window.dispatchEvent(new Event(TASK_BOARD_PREFERENCES_EVENT));
    });
    expect(renders).toBe(baseline);
  });

  it("notifies no subscriber for an unrelated storage key", () => {
    seedAliases({ "host-a": "lab" });
    let renders = 0;
    function Probe() {
      useHostAliases();
      renders += 1;
      return null;
    }
    render(<Probe />);
    const baseline = renders;

    act(() => {
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "omnigent:sidebar-view",
          newValue: JSON.stringify({ show: [] }),
        }),
      );
    });
    expect(renders).toBe(baseline);
  });

  it("drops the parsed map when the preference owner changes", () => {
    // The shared cache is this tab's while both keys name the same account.
    localStorage.setItem("omnigent:user-preferences-owner", "server-a:alice");
    sessionStorage.setItem("omnigent:task-board-tab-owner", "server-a:alice");
    seedAliases({ "host-a": "lab" });
    render(<AliasProbe />);
    expect(screen.getByTestId("probe")).toHaveTextContent("lab");

    act(() => {
      // Another account signs in: the shared cache belongs to them now, so
      // this tab falls back to its own (empty) tab-local copy.
      localStorage.setItem("omnigent:user-preferences-owner", "server-a:bob");
      localStorage.setItem(
        TASK_BOARD_STORAGE_KEY,
        JSON.stringify({ hostAliases: { "host-a": "bobs-host" } }),
      );
      window.dispatchEvent(new StorageEvent("storage", { key: "omnigent:user-preferences-owner" }));
    });
    expect(screen.getByTestId("probe")).toHaveTextContent("desktop");
  });

  it("re-reads the cache when a surface remounts after teardown", () => {
    seedAliases({ "host-a": "lab" });
    const first = render(<AliasProbe />);
    expect(screen.getByTestId("probe")).toHaveTextContent("lab");
    first.unmount();

    // Written while nothing was subscribed: the remount must not serve the
    // map captured before teardown.
    seedAliases({ "host-a": "bench" });
    render(<AliasProbe />);
    expect(screen.getByTestId("probe")).toHaveTextContent("bench");
  });

  it("re-renders only the rows whose host was edited", () => {
    seedAliases({ "host-a": "lab" });
    const aRenders = vi.fn();
    const bRenders = vi.fn();
    function Row({ hostId, log }: { hostId: string; log: () => void }) {
      useHostAlias(hostId);
      log();
      return null;
    }
    render(
      <>
        <Row hostId="host-a" log={aRenders} />
        <Row hostId="host-b" log={bRenders} />
      </>,
    );
    const bBaseline = bRenders.mock.calls.length;

    act(() => {
      seedAliases({ "host-a": "bench" });
      window.dispatchEvent(new Event(TASK_BOARD_PREFERENCES_EVENT));
    });

    expect(aRenders.mock.calls.length).toBeGreaterThan(1);
    // host-b's alias never moved, so its row never re-rendered.
    expect(bRenders.mock.calls.length).toBe(bBaseline);
  });

  it("uses one pair of window listeners for many subscribers", () => {
    const add = vi.spyOn(window, "addEventListener");
    function Probe() {
      useHostAliases();
      return null;
    }
    render(
      <>
        <Probe />
        <Probe />
        <Probe />
      </>,
    );
    const boardAdds = add.mock.calls.filter(
      ([type]) => type === "omnigent:task-board-preferences-changed",
    );
    add.mockRestore();
    expect(boardAdds).toHaveLength(1);
  });
});

describe("sub-agent host markers", () => {
  it("colours by the full host name, not by the short label it shows", () => {
    // "buildbox" and its alias "bench" hash to different palette entries, so a
    // marker following the label would move when the user renames the host.
    seedAliases({ "host-b": "bench" });
    CHILDREN.push(child("conv_marker", "host-b"));
    renderPanel();

    const row = screen.getByTestId("subagent-row");
    expect(row.style.boxShadow).toContain("var(--host-color)");
    expect(row.style.getPropertyValue("--host-color-light")).toBe(
      automaticColorFor("buildbox").hex,
    );
    expect(row.style.getPropertyValue("--host-color-light")).not.toBe(
      automaticColorFor("bench").hex,
    );
  });

  it("shows the alias as the group's label with the registered name in its title", () => {
    seedAliases({ "host-b": "bench" });
    CHILDREN.push(child("conv_group", "host-b"));
    renderPanel();

    const group = screen.getByTestId("subagent-host-group");
    expect(group).toHaveTextContent("bench (buildbox)");
  });
});

function automaticColorFor(name: string) {
  const entry = hostColor("host-unknown", name, {});
  return entry;
}

describe("surfaces that keep the old label", () => {
  it("leaves the environment label generic unless the surface opts in", () => {
    seedAliases({ "host-a": "lab" });
    const conversation = {
      id: "conv_kanban",
      host_id: "host-a",
      tool: "Claude Code",
      title: "example",
    } as unknown as Parameters<typeof SessionEnvironmentLabel>[0]["conversation"];
    const hostsById = new Map(HOSTS.map((host) => [host.host_id, host]));
    // The project board passes neither aliases nor a title: it keeps "Remote".
    render(<SessionEnvironmentLabel conversation={conversation} hostsById={hostsById} />);
    expect(screen.getByText("Remote")).toBeInTheDocument();
    expect(screen.queryByText("lab")).toBeNull();
  });
});
