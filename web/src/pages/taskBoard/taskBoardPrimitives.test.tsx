import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it } from "vitest";
import { BoardFilterBar, useBoardFilters } from "./BoardFilterBar";
import { FixedPane, PinnedPager } from "./BoardPane";
import { SidePanel, useBoardSidePanel } from "./SidePanel";
import { packPages, usePackedPages } from "./boardPaging";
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
