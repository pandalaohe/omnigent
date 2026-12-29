import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ErrorBanner } from "@/components/blocks/StatusBlocks";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { QuotaWaitCancelProvider } from "@/components/chat/QuotaWaitCancelControl";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

const fetchApi = vi.mocked(authenticatedFetch);

function renderQuotaWaitingBanner(withProvider: boolean) {
  const banner = (
    <ConversationScopeContext.Provider value="conv_wait_1">
      <ErrorBanner
        message="Waiting for quota reset."
        source="execution"
        code="quota_reset_waiting"
        quotaCutId="cut-42"
      />
    </ConversationScopeContext.Provider>
  );
  return render(
    withProvider ? <QuotaWaitCancelProvider>{banner}</QuotaWaitCancelProvider> : banner,
  );
}

describe("QuotaWaitCancelControl", () => {
  beforeEach(() => {
    fetchApi.mockReset();
  });

  afterEach(() => {
    cleanup();
  });

  it("omits the cancel button outside live chat (read-only archive context)", () => {
    renderQuotaWaitingBanner(false);
    expect(screen.queryByRole("button", { name: "Cancel automatic continuation" })).toBeNull();
  });

  it("cancels the scheduled quota wait and confirms cancellation", async () => {
    fetchApi.mockResolvedValueOnce(Response.json({ cancelled: true }));
    renderQuotaWaitingBanner(true);

    await userEvent.click(screen.getByRole("button", { name: "Cancel automatic continuation" }));
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("Automatic continuation cancelled."),
    );
    expect(fetchApi).toHaveBeenCalledWith(
      "/v1/sessions/conv_wait_1/quota-resume/cancel?expected=cut-42",
      { method: "POST" },
    );
  });

  it("reports when the wait is no longer scheduled", async () => {
    fetchApi.mockResolvedValueOnce(Response.json({ cancelled: false }));
    renderQuotaWaitingBanner(true);

    await userEvent.click(screen.getByRole("button", { name: "Cancel automatic continuation" }));
    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("This wait is no longer scheduled."),
    );
  });

  it("shows an error alert and lets the user retry when cancellation fails", async () => {
    fetchApi.mockResolvedValueOnce(new Response("boom", { status: 500 }));
    renderQuotaWaitingBanner(true);

    await userEvent.click(screen.getByRole("button", { name: "Cancel automatic continuation" }));
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("Could not cancel the wait. Try again."),
    );
    expect(screen.getByRole("button", { name: "Cancel automatic continuation" })).toBeEnabled();
  });
});
