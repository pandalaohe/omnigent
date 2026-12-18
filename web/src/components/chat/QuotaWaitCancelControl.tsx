import { type ReactNode, useState } from "react";
import { Button } from "@/components/ui/button";
import { authenticatedFetch } from "@/lib/identity";
import { QuotaWaitCancelContext } from "./quotaWaitCancelContext";

/** Live-chat control that cancels an automatic quota-reset continuation wait. */
export function QuotaWaitCancelControl({
  conversationId,
  quotaCutId,
}: {
  conversationId: string;
  quotaCutId: string;
}) {
  const [quotaAction, setQuotaAction] = useState<"busy" | "cancelled" | "changed" | "error">();

  const cancelQuotaWait = async () => {
    setQuotaAction("busy");
    try {
      const result = await authenticatedFetch(
        `/v1/sessions/${encodeURIComponent(conversationId)}/quota-resume/cancel?${new URLSearchParams({ expected: quotaCutId })}`,
        { method: "POST" },
      );
      if (!result.ok) throw new Error("Cancel failed");
      const reply = (await result.json()) as { cancelled: boolean };
      setQuotaAction(reply.cancelled ? "cancelled" : "changed");
    } catch {
      setQuotaAction("error");
    }
  };

  return (
    <div
      className="mx-2 mt-1 flex flex-wrap items-center gap-2"
      onClick={(event) => event.stopPropagation()}
    >
      {(quotaAction === undefined || quotaAction === "busy" || quotaAction === "error") && (
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={quotaAction === "busy"}
          onClick={() => void cancelQuotaWait()}
        >
          Cancel automatic continuation
        </Button>
      )}
      {quotaAction === "cancelled" && <span role="status">Automatic continuation cancelled.</span>}
      {quotaAction === "changed" && <span role="status">This wait is no longer scheduled.</span>}
      {quotaAction === "error" && <span role="alert">Could not cancel the wait. Try again.</span>}
    </div>
  );
}

const renderQuotaWaitCancel = (conversationId: string, quotaCutId: string) => (
  <QuotaWaitCancelControl conversationId={conversationId} quotaCutId={quotaCutId} />
);

/** Provides interactive automatic-continuation cancellation for live chat bubbles. */
export function QuotaWaitCancelProvider({ children }: { children: ReactNode }) {
  return (
    <QuotaWaitCancelContext.Provider value={renderQuotaWaitCancel}>
      {children}
    </QuotaWaitCancelContext.Provider>
  );
}
