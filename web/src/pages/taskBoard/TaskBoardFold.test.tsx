import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { TaskBoardFold } from "./TaskBoardFold";

afterEach(cleanup);

it("keeps a fold open across a remount and mounts a lazy body only while open", () => {
  const view = render(
    <TaskBoardFold id="kept" summary="Earlier" lazy>
      <p>Body</p>
    </TaskBoardFold>,
  );
  expect(screen.queryByText("Body")).toBeNull();
  const details = view.container.querySelector("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  expect(screen.getByText("Body")).toBeTruthy();
  view.unmount();
  const again = render(
    <TaskBoardFold id="kept" summary="Earlier" lazy>
      <p>Body</p>
    </TaskBoardFold>,
  );
  expect(again.container.querySelector("details")?.open).toBe(true);
  expect(screen.getByText("Body")).toBeTruthy();
});
