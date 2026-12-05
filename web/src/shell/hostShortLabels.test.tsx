import { act, cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type * as UseChildSessionsModule from "@/hooks/useChildSessions";
import { hostShortLabel, useHostAliases } from "@/hooks/useHostAliases";
import type { Host } from "@/hooks/useHosts";
import { TASK_BOARD_PREFERENCES_EVENT, TASK_BOARD_STORAGE_KEY } from "@/lib/userPreferencesSync";
import { SubagentsPanel } from "@/shell/SubagentsPanel";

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
  CHILDREN.length = 0;
});

afterEach(() => {
  cleanup();
});

describe("hostShortLabel", () => {
  it("uses the alias for a registered host and the first DNS label otherwise", () => {
    expect(hostShortLabel(HOSTS[0], { "host-a": "lab" }, "fallback")).toBe("lab");
    expect(hostShortLabel(HOSTS[0], {}, "fallback")).toBe("desktop");
    expect(hostShortLabel(HOSTS[1], {}, "fallback")).toBe("buildbox");
  });

  it("keeps the fallback for unresolved hosts and sandbox provider names", () => {
    expect(hostShortLabel(undefined, {}, "host-missing")).toBe("host-missing");
    expect(
      hostShortLabel(
        { ...HOSTS[1], sandbox_provider: "modal" },
        { "host-b": "ignored" },
        "buildbox",
      ),
    ).toBe("buildbox");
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
  const aliases = useHostAliases();
  return <span data-testid="probe">{hostShortLabel(HOSTS[0], aliases, "fallback")}</span>;
}

describe("SubagentsPanel host names", () => {
  it("labels host groups and child rows with the host short names", () => {
    seedAliases({ "host-a": "lab" });
    CHILDREN.push(child("conv_one", "host-a"), child("conv_two", "host-b"));
    renderPanel();

    expect(screen.getAllByTestId("subagent-host-group").map((node) => node.textContent)).toEqual([
      "lab1",
      "buildbox1",
    ]);
    // The full host name stays one hover away on the short label.
    expect(screen.getByTitle("desktop-lab.example.test")).toHaveTextContent("lab");
  });
});
