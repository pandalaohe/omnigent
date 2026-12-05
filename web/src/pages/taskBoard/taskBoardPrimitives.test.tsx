import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useRef, useState } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it } from "vitest";
import { BoardFilterBar, useBoardFilters } from "./BoardFilterBar";
import { FixedPane, PinnedPager } from "./BoardPane";
import { SidePanel, useBoardSidePanel } from "./SidePanel";
import { packPages, useBoardPagination, usePackedPages } from "./boardPaging";
import { hostLabel, Tag } from "./boardTags";

afterEach(cleanup);

it("shortens host labels and preserves a long tag's full text", () => {
  expect(hostLabel({ id: "desk", name: "build-machine.example.test" }, { desk: "bench" })).toBe(
    "bench",
  );
  expect(hostLabel({ name: "desktop-lab.example.test" }, {})).toBe("desktop");
  const name = "A project with a long label to truncate";
  render(
    <>
      <Tag kind="project" text={name} />
      <Tag kind="host" text="" />
    </>,
  );
  expect(Array.from(screen.getByTitle(name).textContent ?? "")).toHaveLength(24);
  expect(screen.getByText("All hosts")).toBeTruthy();
});

it("packs by resting height, including items larger than a page", () => {
  const sizes = [2, 1, 2, 1, 1, 1, 1, 2, 2, 12, 1];
  expect(packPages(sizes, (size) => size, 10)).toEqual([[2, 1, 2, 1, 1, 1, 1], [2, 2], [12], [1]]);
});

it("freezes page membership while expanded and repacks on close", () => {
  function Pages({ frozen, size }: { frozen: boolean; size: number }) {
    const items = [
      { id: "alpha", size },
      { id: "beta", size: 1 },
    ];
    const pages = usePackedPages(
      items,
      (item) => item.id,
      (item) => item.size,
      2,
      frozen,
    );
    return (
      <output>
        {pages.map((page) => page.map((item) => `${item.id}:${item.size}`).join(",")).join("/")}
      </output>
    );
  }
  const view = render(<Pages frozen size={1} />);
  view.rerender(<Pages frozen size={2} />);
  expect(screen.getByRole("status").textContent).toBe("alpha:2,beta:1");
  view.rerender(<Pages frozen={false} size={2} />);
  expect(screen.getByRole("status").textContent).toBe("alpha:2/beta:1");
});

it("drops empty frozen pages and resets membership when the filter changes", () => {
  function Pages({ filter, items }: { filter: string; items: string[] }) {
    const pages = usePackedPages(items, String, () => 1, 1, true, filter);
    return <output>{pages.map((page) => page.join(",")).join("/")}</output>;
  }
  const view = render(<Pages filter="all" items={["first", "second"]} />);
  view.rerender(<Pages filter="all" items={["second"]} />);
  expect(screen.getByRole("status").textContent).toBe("second");
  view.rerender(<Pages filter="open" items={["third"]} />);
  expect(screen.getByRole("status").textContent).toBe("third");
});

it("clamps stale pager indices when the result set shrinks", () => {
  const changes: number[] = [];
  render(<PinnedPager page={7} pages={2} onChange={(page) => changes.push(page)} />);
  expect(screen.getByRole("status").textContent).toBe("2 / 2");
  fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
  expect(changes.at(-1)).toBe(0);
});

it("resets the selected page along with frozen membership on filter changes", () => {
  function Pages({ filter, items }: { filter: string; items: string[] }) {
    const { pages, page, setPage } = useBoardPagination(items, String, () => 1, {
      maxUnits: 1,
      filterKey: filter,
      frozen: true,
    });
    return (
      <>
        <output>{pages[page]?.join(",")}</output>
        <button type="button" onClick={() => setPage(1)}>
          Page two
        </button>
      </>
    );
  }
  const view = render(<Pages filter="all" items={["first", "second"]} />);
  fireEvent.click(screen.getByRole("button", { name: "Page two" }));
  expect(screen.getByRole("status").textContent).toBe("second");
  view.rerender(<Pages filter="all" items={["first"]} />);
  expect(screen.getByRole("status").textContent).toBe("first");
  view.rerender(<Pages filter="open" items={["third", "fourth"]} />);
  expect(screen.getByRole("status").textContent).toBe("third");
});

it("restores filters from the query without removing unrelated or detail parameters", () => {
  function Fixture() {
    const controls = useBoardFilters();
    const panel = useBoardSidePanel();
    return (
      <>
        <BoardFilterBar
          {...controls}
          options={{
            project: [{ value: "alpha", label: "Alpha" }],
            state: [{ value: "done", label: "Completed" }],
          }}
        />
        <output>{JSON.stringify({ ...controls.filters, detail: panel.item })}</output>
      </>
    );
  }
  render(
    <MemoryRouter initialEntries={["/task-board?project=alpha&detail=row-1"]}>
      <Fixture />
    </MemoryRouter>,
  );
  const project = screen.getByRole<HTMLSelectElement>("combobox", { name: "Project" });
  expect(project.value).toBe("alpha");
  fireEvent.keyDown(document.body, { key: "/" });
  expect(document.activeElement).toBe(project);
  fireEvent.change(screen.getByRole("combobox", { name: "State" }), { target: { value: "done" } });
  expect(JSON.parse(screen.getByRole("status").textContent!)).toEqual({
    project: "alpha",
    state: "done",
    detail: "row-1",
  });
});

it("pages by keyboard without stealing typing and restores focus when the detail is closed", () => {
  function Fixture() {
    const [page, setPage] = useState(0);
    const controller = useBoardSidePanel();
    return (
      <div className="tb-side-panel-layout">
        <FixedPane label="Items" pager={<PinnedPager page={page} pages={2} onChange={setPage} />}>
          <input aria-label="Item filter" />
          <button type="button" onClick={(event) => controller.open("row-1", event.currentTarget)}>
            Row 1
          </button>
          <button type="button" onClick={(event) => controller.open("row-3", event.currentTarget)}>
            Row 3
          </button>
        </FixedPane>
        <SidePanel controller={controller} title="Details" onStep={() => controller.open("row-2")}>
          {controller.item}
        </SidePanel>
      </div>
    );
  }
  render(
    <MemoryRouter>
      <Fixture />
    </MemoryRouter>,
  );
  fireEvent.keyDown(screen.getByRole("textbox"), { key: "ArrowRight" });
  expect(screen.getByRole("status").textContent).toBe("1 / 2");
  fireEvent.keyDown(document.body, { key: "ArrowRight" });
  expect(screen.getByRole("status").textContent).toBe("2 / 2");
  const row = screen.getByRole("button", { name: "Row 1" });
  fireEvent.click(row);
  const panel = screen.getByRole("complementary", { name: "Details" });
  expect(panel.contains(document.activeElement)).toBe(true);
  const pin = within(panel).getByRole("button", { name: "Pin details panel" });
  fireEvent.click(pin);
  fireEvent.keyDown(pin, { key: "j" });
  expect(within(panel).getByText("row-2")).toBeTruthy();
  expect(pin.getAttribute("aria-pressed")).toBe("true");
  fireEvent.click(screen.getByRole("button", { name: "Row 3" }));
  expect(within(panel).getByText("row-3")).toBeTruthy();
  fireEvent.keyDown(pin, { key: "Escape" });
  expect(screen.queryByRole("complementary")).toBeNull();
  expect(document.activeElement).toBe(row);
});

it("lets an open menu own Escape and restores fallback focus if the opener disappears", () => {
  function Fixture() {
    const fallback = useRef<HTMLButtonElement>(null);
    const panel = useBoardSidePanel(fallback);
    const [openingRow, setOpeningRow] = useState(true);
    return (
      <>
        <button type="button" ref={fallback}>
          Board toolbar
        </button>
        {openingRow && (
          <button
            type="button"
            onClick={(event) => {
              panel.open("row", event.currentTarget);
              setOpeningRow(false);
            }}
          >
            Open row
          </button>
        )}
        <SidePanel controller={panel} title="Details">
          <div role="menu">
            <button type="button" role="menuitem">
              Action
            </button>
          </div>
        </SidePanel>
      </>
    );
  }
  render(
    <MemoryRouter>
      <Fixture />
    </MemoryRouter>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Open row" }));
  fireEvent.keyDown(screen.getByRole("menuitem"), { key: "Escape" });
  expect(screen.getByRole("complementary", { name: "Details" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Close details panel" }));
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Board toolbar" }));
});

it("keeps keyboard focus in the side panel when following a related item", () => {
  function Fixture() {
    const controller = useBoardSidePanel();
    return (
      <SidePanel controller={controller} title="Details">
        {controller.item === "first" && (
          <button type="button" onClick={() => controller.open("second")}>
            Related item
          </button>
        )}
      </SidePanel>
    );
  }
  render(
    <MemoryRouter initialEntries={["/?detail=first"]}>
      <Fixture />
    </MemoryRouter>,
  );
  const related = screen.getByRole("button", { name: "Related item" });
  related.focus();
  fireEvent.click(related);
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Close details panel" }));
});

it("retains the selected frozen page when an earlier page empties", () => {
  function Fixture({ items }: { items: string[] }) {
    const { pages, page, setPage } = useBoardPagination(items, String, () => 1, {
      maxUnits: 1,
      filterKey: "all",
      frozen: true,
    });
    return (
      <>
        <output>{pages[page]?.join(",")}</output>
        <button type="button" onClick={() => setPage(1)}>
          Page two
        </button>
      </>
    );
  }
  const view = render(<Fixture items={["first", "expanded", "last"]} />);
  fireEvent.click(screen.getByRole("button", { name: "Page two" }));
  expect(screen.getByRole("status").textContent).toBe("expanded");
  view.rerender(<Fixture items={["expanded", "last", "new"]} />);
  expect(screen.getByRole("status").textContent).toBe("expanded");
});

it("searches longer project lists from the filter shortcut", () => {
  function Fixture() {
    const controls = useBoardFilters();
    return (
      <BoardFilterBar
        {...controls}
        options={{
          project: Array.from({ length: 6 }, (_, index) => ({
            value: `project-${index}`,
            label: `Project ${index}`,
          })),
        }}
      />
    );
  }
  render(
    <MemoryRouter>
      <Fixture />
    </MemoryRouter>,
  );
  const field = screen.getByRole("combobox", { name: "Project" });
  fireEvent.keyDown(document.body, { key: "/" });
  expect(document.activeElement).toBe(field);
  fireEvent.change(field, { target: { value: "5" } });
  const matches = within(screen.getByRole("listbox")).getAllByRole("option");
  expect(matches.map((option) => option.textContent)).toEqual(["Project 5"]);
  fireEvent.click(matches[0]);
  expect((field as HTMLInputElement).value).toBe("Project 5");
});
