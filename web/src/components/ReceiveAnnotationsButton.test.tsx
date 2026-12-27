import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { DropdownMenu, DropdownMenuContent } from "@/components/ui/dropdown-menu";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import {
  ReceiveAnnotationsButton,
  ReceiveAnnotationsMenuItem,
  useAnnotationReceiver,
  useAnnotationReceiverPaletteCommand,
} from "./ReceiveAnnotationsButton";

const toastMock = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
}));

vi.mock("sonner", () => ({ toast: toastMock }));

const api = vi.hoisted(() => ({
  get: vi.fn(),
  set: vi.fn(),
  identity: { user: "alice", generation: 1 },
  language: "en" as "en" | "zh-CN",
}));

vi.mock("@/lib/uiLanguage", () => ({
  get uiLanguage() {
    return api.language;
  },
}));

vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => api.identity.user }));
vi.mock("@/lib/identity", () => ({ getCurrentUserId: () => api.identity.user }));
vi.mock("@/lib/host", () => ({
  getEmbedRoot: () => null,
  getOmnigentServerIdentity: () => "server",
  getOmnigentHostGeneration: () => api.identity.generation,
}));

vi.mock("@/lib/browserAnnotationsApi", () => ({
  getAnnotationReceiver: api.get,
  setAnnotationReceiver: api.set,
  BrowserAnnotationsApiError: class extends Error {
    readonly status: number;
    constructor(status: number) {
      super(`Browser annotations request failed (${status})`);
      this.status = status;
    }
  },
}));

beforeEach(() => {
  api.get.mockReset();
  api.set.mockReset();
  toastMock.success.mockReset();
  toastMock.error.mockReset();
  api.identity.user = "alice";
  api.identity.generation = 1;
  api.language = "en";
  usePaletteCommandsStore.setState({ groups: {} });
});

it("ignores an old session's late load and mutation after navigation", async () => {
  const first = "a".repeat(32);
  const second = "b".repeat(32);
  let resolveOldLoad!: (value: unknown) => void;
  const oldLoad = new Promise((resolve) => {
    resolveOldLoad = resolve;
  });
  api.get.mockReturnValueOnce(oldLoad).mockResolvedValue({
    session_id: null,
    revision: 4,
    target_editable: false,
  });
  const view = render(<ReceiveAnnotationsButton sessionId={first} archived={false} />);
  view.rerender(<ReceiveAnnotationsButton sessionId={second} archived={false} />);
  await waitFor(() => expect(api.get).toHaveBeenCalledWith(second));
  await act(async () => resolveOldLoad({ session_id: first, revision: 3, target_editable: true }));
  expect(screen.getByRole("button", { name: "Receive web annotations" })).toHaveAttribute(
    "title",
    "You need an explicit edit grant for this session.",
  );

  api.get.mockResolvedValue({ session_id: null, revision: 5, target_editable: true });
  fireEvent(window, new Event("focus"));
  await waitFor(() => expect(screen.getByRole("button")).toBeEnabled());
  let rejectMutation!: (reason: Error) => void;
  api.set.mockReturnValueOnce(
    new Promise((_resolve, reject) => {
      rejectMutation = reject;
    }),
  );
  fireEvent.click(screen.getByRole("button"));
  view.rerender(<ReceiveAnnotationsButton sessionId={first} archived={false} />);
  await waitFor(() => expect(screen.getByRole("button")).toBeEnabled());
  await act(async () => rejectMutation(new Error("old request")));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("arms the selected session with the server revision and shows pressed state", async () => {
  const updated = { session_id: "a".repeat(32), revision: 8, target_editable: true };
  api.get
    .mockResolvedValueOnce({ session_id: null, revision: 7, target_editable: true })
    .mockResolvedValue(updated);
  api.set.mockResolvedValue(updated);
  render(<ReceiveAnnotationsButton sessionId={"a".repeat(32)} archived={false} />);

  const button = await screen.findByRole("button", { name: "Receive web annotations" });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);

  await waitFor(() => expect(api.set).toHaveBeenCalledWith("a".repeat(32), 7));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Receiving web annotations" })).toHaveAttribute(
      "aria-pressed",
      "true",
    ),
  );
});

it("keeps noneditable sessions visible with a disabled reason", async () => {
  api.get.mockResolvedValue({ session_id: null, revision: 0, target_editable: false });
  render(<ReceiveAnnotationsButton sessionId={"b".repeat(32)} archived={false} />);

  const button = await screen.findByRole("button", { name: "Receive web annotations" });
  await waitFor(() =>
    expect(button).toHaveAttribute("title", "You need an explicit edit grant for this session."),
  );
  expect(button).toBeDisabled();
  fireEvent.click(button);
  expect(api.set).not.toHaveBeenCalled();
});

function MenuAndPaletteHarness({
  sessionId,
  archived = false,
  enabled = true,
  open = false,
}: {
  sessionId: string;
  archived?: boolean;
  enabled?: boolean;
  open?: boolean;
}) {
  const state = useAnnotationReceiver({ sessionId, archived, enabled });
  useAnnotationReceiverPaletteCommand({ sessionId, enabled, state });
  return open ? (
    <DropdownMenu open>
      <DropdownMenuContent>
        <ReceiveAnnotationsMenuItem state={state} />
      </DropdownMenuContent>
    </DropdownMenu>
  ) : null;
}

it("renders Off/On state pills in the menu and toggles via palette while closed", async () => {
  const id = "c".repeat(32);
  api.get.mockResolvedValue({ session_id: null, revision: 2, target_editable: true });
  api.set.mockResolvedValue({ session_id: id, revision: 3, target_editable: true });

  const view = render(<MenuAndPaletteHarness sessionId={id} open />);
  await waitFor(() =>
    expect(screen.getByTestId("receive-annotations-state")).toHaveTextContent("Off"),
  );

  // Close the menu: palette command stays active and toggles without auto-enabling.
  view.rerender(<MenuAndPaletteHarness sessionId={id} open={false} />);
  const command =
    usePaletteCommandsStore.getState().groups[`annotation-receiver:${id}`]?.commands[0];
  expect(command?.label).toBe("Receive web annotations");
  api.get.mockResolvedValue({ session_id: id, revision: 3, target_editable: true });
  await act(async () => {
    command?.run();
  });
  await waitFor(() => expect(api.set).toHaveBeenCalledWith(id, 2));
  expect(toastMock.success).toHaveBeenCalledWith("Receiving web annotations");

  view.rerender(<MenuAndPaletteHarness sessionId={id} open />);
  await waitFor(() =>
    expect(screen.getByTestId("receive-annotations-state")).toHaveTextContent("On"),
  );
});

it("shows error feedback and skips fetching when disabled", async () => {
  const id = "d".repeat(32);
  const { rerender } = render(
    <MenuAndPaletteHarness sessionId={id} enabled={false} open={false} />,
  );
  expect(api.get).not.toHaveBeenCalled();

  api.get.mockRejectedValueOnce(new Error("boom"));
  rerender(<MenuAndPaletteHarness sessionId={id} enabled open />);
  await waitFor(() =>
    expect(screen.getByTestId("receive-annotations-state")).toHaveTextContent("Error"),
  );
  expect(screen.getByTestId("header-receive-annotations")).toHaveAccessibleDescription(
    "Could not check annotation receiving status.",
  );
});

it("disables archived sessions with a clear reason", async () => {
  const id = "e".repeat(32);
  api.get.mockResolvedValue({ session_id: null, revision: 0, target_editable: true });
  render(<MenuAndPaletteHarness sessionId={id} archived open />);
  await waitFor(() =>
    expect(screen.getByTestId("header-receive-annotations")).toHaveAccessibleDescription(
      "Archived sessions cannot receive web annotations.",
    ),
  );
  expect(screen.getByTestId("header-receive-annotations")).toHaveAttribute("aria-disabled", "true");
});

it("localizes menu labels, state pills, and stop/conflict toasts in zh-CN", async () => {
  api.language = "zh-CN";
  const id = "f".repeat(32);
  const { BrowserAnnotationsApiError } = await import("@/lib/browserAnnotationsApi");
  api.get.mockResolvedValue({ session_id: id, revision: 4, target_editable: true });
  api.set.mockResolvedValueOnce({ session_id: null, revision: 5, target_editable: true });

  render(<MenuAndPaletteHarness sessionId={id} open />);
  await waitFor(() =>
    expect(screen.getByTestId("receive-annotations-state")).toHaveTextContent("开"),
  );
  expect(screen.getByTestId("header-receive-annotations")).toHaveTextContent("正在接收网页标注");

  // Cancel receiving (ON -> OFF); follow-up refresh event returns the updated off state.
  api.get.mockResolvedValue({ session_id: null, revision: 5, target_editable: true });
  fireEvent.click(screen.getByTestId("header-receive-annotations"));
  await waitFor(() => expect(api.set).toHaveBeenCalledWith(null, 4));
  expect(toastMock.success).toHaveBeenCalledWith("已停止接收网页标注");
  await waitFor(() =>
    expect(screen.getByTestId("receive-annotations-state")).toHaveTextContent("关"),
  );

  // 409 conflict refreshes status and shows Chinese error toast.
  const callsBeforeConflict = api.get.mock.calls.length;
  api.set.mockRejectedValueOnce(new BrowserAnnotationsApiError(409));
  api.get.mockResolvedValue({ session_id: "9".repeat(32), revision: 9, target_editable: true });
  fireEvent.click(screen.getByTestId("header-receive-annotations"));
  await waitFor(() =>
    expect(toastMock.error).toHaveBeenCalledWith("接收会话已在别处变更，已刷新状态。"),
  );
  await waitFor(() => expect(api.get.mock.calls.length).toBeGreaterThan(callsBeforeConflict));
});
