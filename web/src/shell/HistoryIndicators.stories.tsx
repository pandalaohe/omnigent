import type { Meta, StoryObj } from "@storybook/react-vite";
import { onlineManager } from "@tanstack/react-query";
import { expect, within } from "storybook/test";
import { getCurrentUserId } from "@/lib/identity";
import { StoryQueryRouter } from "@/storybook/StoryProviders";
import { HistoryIndicators } from "./HistoryIndicators";

const meta = {
  title: "Components/Shell/HistoryIndicators",
  component: HistoryIndicators,
  beforeEach: () => {
    // This preview uses synthetic cached data; pause background polling.
    const wasOnline = onlineManager.isOnline();
    onlineManager.setOnline(false);
    return () => onlineManager.setOnline(wasOnline);
  },
  decorators: [
    (Story) => (
      <StoryQueryRouter
        seed={(client) => {
          const userId = getCurrentUserId();
          client.setQueryData(
            ["session-history-indicators", userId, "session-rotated-pinned"],
            true,
          );
          client.setQueryData(
            ["session-history-indicators", userId, "session-rotated-unpinned"],
            false,
          );
        }}
      >
        <div className="w-[280px] space-y-2 rounded-lg border bg-card p-3 text-sm">
          <Story />
        </div>
      </StoryQueryRouter>
    ),
  ],
} satisfies Meta<typeof HistoryIndicators>;

export default meta;
type Story = StoryObj<typeof meta>;

export const SidebarRows: Story = {
  args: { id: "session-rotated-pinned" },
  render: () => (
    <div className="space-y-2">
      <div className="flex w-full items-center gap-1.5 rounded px-2 py-1 hover:bg-muted/50">
        <span className="min-w-0 flex-1 truncate">Rotated with pinned earlier</span>
        <HistoryIndicators id="session-rotated-pinned" />
      </div>
      <div className="flex w-full items-center gap-1.5 rounded px-2 py-1 hover:bg-muted/50">
        <span className="min-w-0 flex-1 truncate">Rotated without pinned earlier</span>
        <HistoryIndicators id="session-rotated-unpinned" />
      </div>
    </div>
  ),
  play: async ({ canvasElement }) => {
    const canvas = within(canvasElement);
    await expect(canvas.getAllByLabelText("Pinned earlier session")).toHaveLength(1);
    await expect(canvasElement.querySelector('[title="Unread earlier sessions"]')).toBeNull();
  },
};
