import { describe, expect, it } from "vitest";
import type { ChildSessionInfo } from "@/hooks/useChildSessions";
import { childStatus } from "./subagentStatus";

describe("subagentStatus router quota recovery", () => {
  it("sanitizes raw router forbid text into plain recovery wording", () => {
    const child: ChildSessionInfo = {
      id: "child-1",
      title: "Worker",
      task_summary: null,
      tool: "Claude",
      session_name: null,
      current_task_status: "failed",
      busy: false,
      last_message_preview: null,
      pending_elicitations_count: 0,
      last_task_error: {
        code: "router_quota_exhausted",
        message: "agrouter: no AG account ready (acc-1:forbid:7d)",
      },
    };
    const status = childStatus(child);
    expect(status.activity).toBe("failed");
    expect(status.details).not.toContain("forbid:7d");
    expect(status.details?.toLowerCase()).toContain("quota");
  });
});
