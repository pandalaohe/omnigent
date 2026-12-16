import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { InboxIcon, ClockIcon } from "lucide-react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { PrimaryNavMenu } from "./PrimaryNavMenu";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.clear();
});

function open(mobile: boolean) {
  return render(
    <MemoryRouter>
      <PrimaryNavMenu
        mobile={mobile}
        onNavigate={vi.fn()}
        items={[
          {
            componentId: "sidebar.inbox",
            label: "Inbox",
            icon: InboxIcon,
            to: "/inbox",
            active: false,
          },
          {
            componentId: "sidebar.tasks",
            label: "Automations",
            icon: ClockIcon,
            to: "/tasks",
            active: true,
          },
        ]}
      />
    </MemoryRouter>,
  );
}

const toggle = () => screen.getByRole("button", { name: /More menus/ });
const settings = () => screen.getByRole("button", { name: /menu settings/ });
const done = () => screen.getByRole("button", { name: "Done" });

it("applies a changed default immediately, then remembers manual changes separately per layout", () => {
  const phone = open(true);
  expect(toggle()).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("link", { name: "Automations" })).toBeNull();
  fireEvent.click(settings());
  fireEvent.click(screen.getByRole("checkbox", { name: /by default/ }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Inbox" }));
  fireEvent.click(done());
  expect(toggle()).toHaveAttribute("aria-expanded", "true");
  fireEvent.click(toggle());
  expect(screen.queryAllByRole("link")).toHaveLength(0);
  phone.unmount();
  const desktop = open(false);
  expect(toggle()).toHaveAttribute("aria-expanded", "true");
  fireEvent.click(toggle());
  expect(screen.getByRole("link", { name: "Inbox" })).toBeVisible();
  desktop.unmount();
  open(true);
  expect(toggle()).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryAllByRole("link")).toHaveLength(0);
  fireEvent.click(settings());
  expect(screen.getByRole("checkbox", { name: /by default/ })).not.toBeChecked();
});

it("keeps settings reachable after the last grouped link is ungrouped", () => {
  open(true);
  fireEvent.click(settings());
  fireEvent.click(screen.getByRole("checkbox", { name: "Automations" }));
  expect(screen.queryByRole("checkbox", { name: /by default/ })).toBeNull();
  fireEvent.click(done());
  expect(screen.queryByRole("button", { name: /More menus/ })).toBeNull();
  expect(screen.getAllByRole("link")).toHaveLength(2);
  fireEvent.click(settings());
  fireEvent.click(screen.getByRole("checkbox", { name: "Inbox" }));
  fireEvent.click(done());
  expect(toggle()).toHaveAttribute("aria-expanded", "false");
  expect(screen.getByRole("link", { name: "Automations" })).toBeVisible();
});

it("follows other views and keeps their choices even before a storage event arrives", () => {
  const a = open(false);
  const b = open(false);
  fireEvent.click(within(a.container).getByRole("button", { name: /menu settings/ }));
  fireEvent.click(within(a.container).getByRole("checkbox", { name: "Inbox" }));
  const other = within(b.container);
  fireEvent.click(other.getByRole("button", { name: /More menus/ }));
  expect(other.queryByRole("link", { name: "Inbox" })).toBeNull();
  const key = "omnigent:primary-nav:desktop";
  localStorage.removeItem(key);
  fireEvent(window, new StorageEvent("storage", { key }));
  expect(other.getByRole("link", { name: "Inbox" })).toBeVisible();
  localStorage.setItem(
    key,
    JSON.stringify({ alwaysShown: ["sidebar.tasks"], collapsed: false, defaultCollapsed: false }),
  );
  fireEvent.click(other.getByRole("button", { name: /More menus/ }));
  expect(other.getByRole("link", { name: "Automations" })).toBeVisible();
  expect(other.queryByRole("link", { name: "Inbox" })).toBeNull();
});

it("still expands and discloses temporary changes when the browser denies storage", () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new Error("denied");
  });
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new Error("denied");
  });
  open(true);
  fireEvent.click(toggle());
  expect(screen.getByRole("link", { name: "Automations" })).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent("temporary");
});
