import { describe, expect, it } from "vitest";
import {
  foldCommandText,
  isTruncatedJsonPreview,
  parseApprovalCommandReview,
} from "./approvalCommand";
import { parseEventLines } from "./sse";

describe("approvalCommand", () => {
  it("keeps short commands complete and unfolded", () => {
    const command = "echo '准备启动另一个程序'\necho ok";
    const review = parseApprovalCommandReview({
      phase: "permission_tier",
      toolName: "sys_os_shell",
      fullCommand: command,
      contentPreview: JSON.stringify({ command }),
    });
    expect(review?.status).toBe("complete");
    expect(review?.command).toBe(command);
    expect(foldCommandText(command).folded).toBe(false);
  });

  it.each([1200, 4400, 16600])(
    "folds complete multiline command of length > %i without marking incomplete",
    (size) => {
      const command = `echo '准备启动另一个程序'\n${"a".repeat(size)}\necho TAIL_${size}`;
      const review = parseApprovalCommandReview({
        phase: "permission_tier",
        toolName: "sys_os_shell",
        fullCommand: command,
        contentPreview: JSON.stringify({ command }).slice(0, 1024),
        toolInput:
          size > 16000
            ? {
                truncated: true,
                preview: JSON.stringify({ command }).slice(0, 16384),
              }
            : { command },
      });
      expect(review).not.toBeNull();
      expect(review?.status).toBe("complete");
      expect(review?.requestTruncated).toBe(false);
      expect(review?.command).toContain(`TAIL_${size}`);
      const folded = foldCommandText(review!.command);
      expect(folded.folded).toBe(true);
      expect(folded.preview.length).toBeLessThan(command.length);
    },
  );

  it("handles surrogate pairs safely when folding long commands", () => {
    const command = "🧪".repeat(500);
    const folded = foldCommandText(command);
    expect(folded.folded).toBe(true);
    expect(Array.from(folded.preview).length).toBe(360);
    expect(folded.preview.endsWith("\uD83E")).toBe(false);
  });

  it("marks cut JSON previews as incomplete with decoded prefix or missing when cut early", () => {
    const cutCommand = `Bash(${JSON.stringify({
      command: "echo '准备启动另一个程序'\n" + "x".repeat(1200),
      dangerouslyDisableSandbox: true,
    }).slice(0, 200)}`;
    const incomplete = parseApprovalCommandReview({
      phase: "pre_tool_use",
      toolName: "Bash",
      contentPreview: cutCommand,
    });
    expect(incomplete?.status).toBe("incomplete");
    expect(incomplete?.requestTruncated).toBe(true);
    expect(incomplete?.command).toContain("准备启动另一个程序");
    expect(incomplete?.rawPreview).toBe(cutCommand);

    const cutBeforeCmd = 'Bash({"description":"long metadata ' + "m".repeat(50);
    const missing = parseApprovalCommandReview({
      phase: "pre_tool_use",
      toolName: "Bash",
      contentPreview: cutBeforeCmd,
    });
    expect(missing?.status).toBe("missing");
    expect(missing?.command).toBe("");
    expect(missing?.requestTruncated).toBe(true);
  });

  it("prioritizes command_incomplete and truncated tool_input sentinel over previews", () => {
    const explicitIncomplete = parseApprovalCommandReview({
      phase: "permission_tier",
      toolName: "sys_os_shell",
      commandIncomplete: true,
      contentPreview: JSON.stringify({ command: "echo prefix" }),
    });
    expect(explicitIncomplete?.status).toBe("incomplete");
    expect(explicitIncomplete?.requestTruncated).toBe(true);

    const truncatedInput = parseApprovalCommandReview({
      phase: "permission_tier",
      toolName: "sys_os_shell",
      toolInput: { truncated: true, preview: '{"command":"echo partial' },
      contentPreview: JSON.stringify({ command: "echo partial" }),
    });
    expect(truncatedInput?.status).toBe("incomplete");
    expect(truncatedInput?.command).toBe("echo partial");
  });

  it("returns null for legacy empty Bash({}) and handles missing permission_tier payload", () => {
    expect(
      parseApprovalCommandReview({
        phase: "pre_tool_use",
        toolName: "Bash",
        contentPreview: "Bash({})",
      }),
    ).toBeNull();

    const missing = parseApprovalCommandReview({
      phase: "permission_tier",
      toolName: "sys_os_shell",
      contentPreview: "",
    });
    expect(missing?.status).toBe("missing");
  });

  it("detects sandbox override and extra fields on complete previews", () => {
    const review = parseApprovalCommandReview({
      phase: "pre_tool_use",
      toolName: "Bash",
      contentPreview:
        'Bash({"command":"echo ok","description":"check","dangerouslyDisableSandbox":true})',
    });
    expect(review?.status).toBe("complete");
    expect(review?.sandboxDisabled).toBe(true);
    expect(review?.fields).toEqual([
      { name: "description", value: "check" },
      { name: "dangerouslyDisableSandbox", value: "true" },
    ]);
  });

  it("detects truncated non-shell JSON previews", () => {
    expect(isTruncatedJsonPreview('Write({"file_path":"/opt/work/a.txt","content":"cut')).toBe(
      true,
    );
    expect(isTruncatedJsonPreview('Write({"file_path":"/opt/work/a.txt"})')).toBe(false);
    expect(isTruncatedJsonPreview("plain prompt (not json)")).toBe(false);
  });

  it("parses commandReview via SSE for full_command and command_incomplete events", () => {
    const fullCmd = `echo '准备启动另一个程序'\n${"z".repeat(1300)}\necho SSE_TAIL`;
    const [fullEvt, incompleteEvt] = Array.from(
      parseEventLines([
        JSON.stringify({
          event: "response.elicitation_request",
          data: {
            elicitation_id: "el_full",
            params: {
              message: "Run command",
              phase: "permission_tier",
              policy_name: "permission_tier_once",
              tool_name: "sys_os_shell",
              cwd: "/opt/work/project",
              content_preview: JSON.stringify({ command: fullCmd }).slice(0, 1024),
              full_command: fullCmd,
            },
          },
        }),
        JSON.stringify({
          event: "response.elicitation_request",
          data: {
            elicitation_id: "el_inc",
            params: {
              message: "Run command",
              phase: "permission_tier",
              policy_name: "permission_tier_once",
              tool_name: "sys_os_shell",
              command_incomplete: true,
              content_preview: '{"command":"echo half',
            },
          },
        }),
      ]),
    );
    expect(fullEvt?.type).toBe("elicitation_request");
    if (fullEvt?.type === "elicitation_request") {
      expect(fullEvt.commandReview?.status).toBe("complete");
      expect(fullEvt.commandReview?.command).toBe(fullCmd);
    }
    expect(incompleteEvt?.type).toBe("elicitation_request");
    if (incompleteEvt?.type === "elicitation_request") {
      expect(incompleteEvt.commandReview?.status).toBe("incomplete");
    }
  });
});
