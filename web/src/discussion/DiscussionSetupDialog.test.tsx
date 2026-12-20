import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import type * as Identity from "@/lib/identity";
import { DiscussionSetupDialog } from "./DiscussionSetupDialog";

const request = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", async (original) => ({
  ...(await original<typeof Identity>()),
  authenticatedFetch: request,
}));
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: () => ({ data: [{ id: "writer", name: "writer", display_name: "Writer" }] }),
}));
const children = vi.hoisted(() => [
  { id: "busy", title: "Running", busy: true, host_id: "desktop" },
  { id: "other", title: "Offline", host_id: "away" },
]);
vi.mock("@/hooks/useChildSessions", () => ({ useChildSessions: () => ({ children }) }));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({
    data: [
      { host_id: "desktop", name: "Desktop", status: "online" },
      { host_id: "away", name: "Laptop", status: "offline" },
      { host_id: "build", name: "Build", status: "online", default_workspace: "/opt/work" },
    ],
  }),
}));
vi.mock("@/hooks/useConversations", () => ({
  useConversations: () => ({
    data: { pages: [{ data: [{ id: "peer", title: "Peer", host_id: "desktop" }] }] },
  }),
}));
const starter: Conversation = {
  object: "conversation",
  id: "root",
  host_id: "desktop",
  title: "Root",
  labels: {},
  created_at: 1,
  updated_at: 1,
  permission_level: 2,
};
afterEach(() => {
  cleanup();
  request.mockReset();
  children.splice(2);
});

function open() {
  const close = vi.fn();
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <DiscussionSetupDialog starter={starter} close={close} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "  Keep offline search?  " },
  });
  return close;
}

it("does not replace a fresh seat when a new child appears while editing", async () => {
  request.mockResolvedValueOnce(Response.json({ id: "created" }));
  open();
  children.push({ id: "late", title: "Late", host_id: "desktop", busy: false });
  fireEvent.click(screen.getByLabelText("增加轮数"));
  fireEvent.click(screen.getByText("开始讨论"));
  await waitFor(() => expect(request).toHaveBeenCalledOnce());
  expect(JSON.parse(request.mock.calls[0][1].body).seats[2]).toEqual({
    letter: "C",
    role: "member",
    create: {},
  });
});

it("keeps the draft on failure and sends the chosen moderator, limits and automatic seat fallback", async () => {
  request
    .mockResolvedValueOnce(Response.json({ message: "Already active" }, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ id: "created" }));
  const close = open();
  expect(screen.getByText(/正忙，预计/)).toBeTruthy();
  fireEvent.click(screen.getByLabelText("B 主持"));
  for (let i = 0; i < 4; i++) fireEvent.click(screen.getByLabelText("减少席位上限"));
  fireEvent.click(screen.getByLabelText("增加轮数"));
  fireEvent.click(screen.getByLabelText("减少时间（分钟）"));
  fireEvent.change(screen.getByLabelText("到上限时"), { target: { value: "cut" } });
  fireEvent.click(screen.getByText("开始讨论"));
  await screen.findByText("Already active");
  expect(close).not.toHaveBeenCalled();
  expect(request.mock.calls[0][0]).toBe("/v1/discussions");
  expect(JSON.parse(request.mock.calls[0][1].body)).toEqual({
    starting_session_id: "root",
    question: "Keep offline search?",
    seats: [
      { letter: "A", role: "member", session_id: "root", auto_source: false },
      { letter: "B", role: "moderator", session_id: "busy", auto_source: true },
      { letter: "C", role: "member", create: {} },
    ],
    settings: {
      seat_sourcing: "starter",
      max_seats: 3,
      max_rounds: 6,
      max_minutes: 9,
      at_limit: "cut",
      early_stop_resolved: true,
      early_stop_no_change: true,
    },
  });
  expect(screen.queryByText(/添加席位/)).toBeNull();
  fireEvent.click(screen.getByText("开始讨论"));
  await waitFor(() => expect(close).toHaveBeenCalledOnce());
  expect(request.mock.calls[1][1].body).toBe(request.mock.calls[0][1].body);
});

it("excludes offline and duplicate sessions and supports new seats on a selected host", async () => {
  request.mockResolvedValueOnce(Response.json({ id: "new" }));
  open();
  fireEvent.click(screen.getByText("尽量沿用已有会话"));
  expect((screen.getByText("开始讨论") as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByText(/添加席位/));
  expect(screen.getByText("Offline").closest("button")?.disabled).toBe(true);
  fireEvent.click(screen.getByText("Peer"));
  fireEvent.click(screen.getByText(/添加席位/));
  expect(screen.getAllByText("Peer")).toHaveLength(1);
  fireEvent.click(screen.getByText("当场新开一个席位"));
  fireEvent.change(screen.getByLabelText("智能体"), { target: { value: "writer" } });
  fireEvent.change(screen.getByLabelText("主机"), { target: { value: "build" } });
  fireEvent.click(screen.getByText("加入这个新席位"));
  fireEvent.click(screen.getByText("开始讨论"));
  await waitFor(() => expect(request).toHaveBeenCalledOnce());
  expect(JSON.parse(request.mock.calls[0][1].body).seats).toMatchObject([
    { session_id: "root" },
    { session_id: "busy", auto_source: false },
    { session_id: "peer" },
    { create: { agent_id: "writer", host_id: "build", workspace: "/opt/work" } },
  ]);
});

it.each([
  ["除发起会话外都用新会话", 1],
  ["全部用新会话（含主持）", 0],
] as const)("replaces reused sessions for %s", async (label, count) => {
  request.mockResolvedValueOnce(Response.json({ id: "created" }));
  open();
  fireEvent.click(screen.getByText(label));
  fireEvent.click(screen.getByText("开始讨论"));
  await waitFor(() => expect(request).toHaveBeenCalledOnce());
  const seats = JSON.parse(request.mock.calls[0][1].body).seats;
  expect(seats.filter((seat: { session_id?: string }) => seat.session_id)).toHaveLength(count);
  expect(seats.slice(count)).toMatchObject(
    Array.from({ length: 3 - count }, () => ({ create: {} })),
  );
});
