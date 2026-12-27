import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { settingsRouteTable, type SettingsRoute } from "@/test/settingsPageRoutes";

import { SettingsSkillsSection } from "./SettingsSkillsSection";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: (input: RequestInfo | URL, init?: RequestInit) => fetch(input, init),
}));

const ONLINE = { host_id: "host+one", name: "Laptop", owner: "alex", status: "online" };
const OFFLINE = { host_id: "host-two", name: "Workstation", owner: "alex", status: "offline" };
const OTHER = { host_id: "host-three", name: "Desktop", owner: "alex", status: "online" };
const INVENTORY_URL = "/v1/skill-inventory?host_id=host%2Bone";
const LONG_PATH = `/opt/work/docs/.agents/skills/${"long-skill-directory-name".repeat(8)}/SKILL.md`;
const PROJECT_SKILL = {
  name: "Review docs",
  path: LONG_PATH,
  target: "/opt/work/shared/review/SKILL.md",
  readers: ["codex"],
  scope: "project",
  project_ids: ["docs"],
  source: "Example catalog",
  version: "1.2",
  generation: "2026-01",
  status: "dangling",
};
const USER_SKILL = {
  name: "Triage",
  path: "/opt/user/.claude/skills/triage/SKILL.md",
  target: null,
  readers: ["claude"],
  scope: "user",
  project_ids: [],
  source: "Native",
  version: null,
  generation: null,
  status: "ready",
};
const UNREADABLE_SKILL = {
  ...USER_SKILL,
  name: "Restricted",
  path: "/opt/user/.claude/skills/restricted/SKILL.md",
  status: "unreadable",
};

function renderSkills(hosts: object[], inventoryRoutes: SettingsRoute[]) {
  const routes = settingsRouteTable([{ url: "/v1/hosts", body: { hosts } }, ...inventoryRoutes]);
  vi.stubGlobal("fetch", routes.fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/settings/skills"]}>
        <SettingsSkillsSection />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return routes;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Settings Skills", () => {
  it("shows native skill metadata and applies both filters without sending another request", async () => {
    const user = userEvent.setup();
    const routes = renderSkills(
      [OFFLINE, ONLINE, OTHER],
      [
        {
          url: INVENTORY_URL,
          body: {
            items: [PROJECT_SKILL, USER_SKILL, UNREADABLE_SKILL],
            projects: [{ id: "docs", name: "Docs" }],
            warnings: ["One directory was skipped."],
          },
        },
        {
          url: "/v1/skill-inventory?host_id=host-three",
          body: { items: [USER_SKILL], projects: [], warnings: [] },
        },
      ],
    );

    const list = await screen.findByRole("list", { name: "Skill inventory" });
    expect(screen.getByRole("combobox", { name: "Host" })).toHaveValue("host+one");
    const projectSkill = within(list).getByRole("heading", { name: "Review docs" }).closest("li")!;
    expect(within(projectSkill).getByText(LONG_PATH)).toHaveClass("wrap-anywhere");
    expect(within(projectSkill).getByText(PROJECT_SKILL.target)).toHaveClass("wrap-anywhere");
    for (const detail of ["Dangling link", "Codex", "Example catalog", "1.2", "2026-01"]) {
      expect(within(projectSkill).getByText(detail)).toBeVisible();
    }
    expect(within(list).getByText("Ready")).toBeVisible();
    expect(within(list).getByText("Unreadable")).toBeVisible();
    expect(screen.getByText("One directory was skipped.")).toBeVisible();

    const hostSelect = screen.getByRole("combobox", { name: "Host" });
    const project = screen.getByRole("combobox", { name: "Project" });
    const agent = screen.getByRole("combobox", { name: "Agent" });
    expect(hostSelect.closest("label")?.parentElement).toHaveClass(
      "grid-cols-1",
      "@sm/settings:grid-cols-2",
      "@lg/settings:grid-cols-3",
    );
    expect(hostSelect.closest("label")).toHaveClass(
      "@sm/settings:col-span-2",
      "@lg/settings:col-span-1",
    );
    for (const select of [hostSelect, project, agent]) {
      expect(select).toHaveClass("pe-7");
    }
    await user.selectOptions(project, "docs");
    expect(within(list).getAllByRole("listitem")).toHaveLength(1);
    expect(within(list).getByRole("heading", { name: "Review docs" })).toBeVisible();
    await user.selectOptions(agent, "claude");
    expect(screen.getByRole("status")).toHaveTextContent("No skills match the selected filters.");
    await user.selectOptions(project, "");
    expect(screen.getByRole("heading", { name: "Triage" })).toBeVisible();
    expect(screen.queryByRole("heading", { name: "Review docs" })).toBeNull();
    expect(routes.answered()).toEqual(["GET /v1/hosts", `GET ${INVENTORY_URL}`]);

    await user.selectOptions(screen.getByRole("combobox", { name: "Host" }), "host-two");
    expect(screen.getByRole("status")).toHaveTextContent("This host is offline.");
    expect(screen.queryByRole("list", { name: "Skill inventory" })).toBeNull();
    await user.selectOptions(screen.getByRole("combobox", { name: "Host" }), "host-three");
    expect(await screen.findByRole("heading", { name: "Triage" })).toBeVisible();
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveValue("");
    expect(routes.unmatched).toEqual([]);
  });

  it.each([
    [426, "does not support the skill inventory"],
    [409, "This host is offline."],
    [500, "Couldn’t load skills for this host."],
  ])("reports inventory status %s", async (status, message) => {
    renderSkills([ONLINE], [{ url: INVENTORY_URL, status, body: {} }]);
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.queryByText("No skills found on this host.")).toBeNull();
  });

  it("shows loading and then an empty inventory separately from warnings", async () => {
    let release!: () => void;
    const hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    renderSkills(
      [ONLINE],
      [
        {
          url: INVENTORY_URL,
          hold,
          body: { items: [], projects: [], warnings: ["One directory was skipped."] },
        },
      ],
    );
    expect(screen.getByRole("status")).toHaveTextContent("Loading hosts…");
    expect(await screen.findByText("Loading skills…")).toBeVisible();
    release();
    expect(await screen.findByText("No skills found on this host.")).toBeVisible();
    expect(screen.getByText("One directory was skipped.")).toBeVisible();
  });

  it("explains how to get started when there are no owned hosts", async () => {
    const routes = renderSkills([], []);
    expect(await screen.findByText("Connect a host to view its skills.")).toBeVisible();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(routes.answered()).toEqual(["GET /v1/hosts"]);
  });

  it("reveals a clipped host name on touch tap without losing the native click", async () => {
    const longName = "example-workstation-alpha-with-extended-region-qualifier.local";
    renderSkills(
      [{ ...ONLINE, name: longName }, OTHER],
      [
        {
          url: "/v1/skill-inventory?host_id=host-three",
          body: { items: [], projects: [], warnings: [] },
        },
      ],
    );
    const select = (await screen.findByLabelText("Host")) as HTMLSelectElement;
    const wrapper = select.parentElement!;
    select.style.paddingLeft = "8px";
    select.style.paddingRight = "8px";
    Object.defineProperty(wrapper, "scrollWidth", { configurable: true, value: 120 });
    Object.defineProperty(wrapper, "clientWidth", { configurable: true, value: 120 });
    Object.defineProperty(select, "scrollWidth", { configurable: true, value: 120 });
    Object.defineProperty(select, "clientWidth", { configurable: true, value: 120 });
    const originalOffsetWidth = Object.getOwnPropertyDescriptor(
      HTMLElement.prototype,
      "offsetWidth",
    );
    const offsetWidthSpy = vi
      .spyOn(HTMLElement.prototype, "offsetWidth", "get")
      .mockImplementation(function (this: HTMLElement) {
        if (this.tagName === "SPAN" && this.style.whiteSpace === "pre") return 240;
        return originalOffsetWidth?.get ? originalOffsetWidth.get.call(this) : 0;
      });
    try {
      fireEvent.pointerDown(select, { pointerType: "touch" });
      expect(await screen.findByRole("tooltip")).toHaveTextContent(longName);
      expect(fireEvent.click(select)).toBe(true);
      expect(screen.getByRole("tooltip")).toHaveTextContent(longName);
      fireEvent.keyDown(document, { key: "Escape" });
      expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
      fireEvent.change(select, { target: { value: "host-three" } });
      expect(select).toHaveValue("host-three");
    } finally {
      offsetWidthSpy.mockRestore();
    }
  });
});
