import { useRef, useState } from "react";
import { ApprovalCard, type SubmitApprovalFn } from "@/components/blocks/ApprovalCard";
import { approve } from "@/lib/sessionsApi";
import { parseEvent } from "@/lib/sse";
import type { SeatApproval } from "./api";

export function DiscussionApproval({
  approval,
  refresh,
}: {
  approval: SeatApproval;
  refresh: () => void;
}) {
  const pending = useRef(false);
  const [result, setResult] = useState<"sending" | "sent" | "failed" | null>(null);
  const { seat_session_id: session, seat_letter: letter, seat_title: title } = approval;
  const event = parseEvent("response.elicitation_request", approval.event);
  if (
    event?.type !== "elicitation_request" ||
    event.elicitationId !== approval.elicitation_id ||
    (event.targetSessionId && event.targetSessionId !== session)
  )
    return null;

  const submit: SubmitApprovalFn = async (id, action, content, meta) => {
    if (pending.current) return false;
    pending.current = true;
    setResult("sending");
    try {
      await approve(session, id, { action, content, _meta: meta });
      setResult("sent");
      return true;
    } catch {
      pending.current = false;
      setResult("failed");
      return false;
    } finally {
      refresh();
    }
  };
  return (
    <div>
      {result === "failed" && (
        <p role="alert" className="text-destructive">
          提交失败，请重试
        </p>
      )}
      {result === "sent" ? (
        <p role="status">已提交席位 {letter} 的回复</p>
      ) : (
        <fieldset className="min-w-0" disabled={result === "sending"}>
          <ApprovalCard
            {...event}
            discussionSeat={{ letter, title }}
            cardSessionId={session}
            status="pending"
            response={null}
            onSubmit={submit}
            keyboardActive={false}
          />
        </fieldset>
      )}
    </div>
  );
}
