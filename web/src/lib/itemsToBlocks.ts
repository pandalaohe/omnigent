// Translate persisted `ConversationItem`s into a flat `AnyBlock[]` —
// the same shape the live `BlockStream` reducer produces during
// streaming. The store holds a single block list regardless of source
// (history vs live), and the renderer walks that list.
//
// Every emitted block carries `ctx.responseId` + `ctx.itemId` so the
// renderer can group by response for bubble layout and key by item id
// for stable React keys. User-message items become `UserMessageBlock`s
// in the same flat list (so the bubble walker doesn't special-case
// "where did the user input come from").

import {
  type AskUserQuestionPayload,
  castAskUserQuestionPayload,
  exitPlanModePlan,
} from "./askUserQuestion";
import { mcpAppFromItem } from "./mcpAppResource";
import { summaryFromItem } from "@/discussion/api";
import {
  type AnyBlock,
  type BlockContext,
  type CompactionBlock,
  type ElicitationBlock,
  type ErrorBlock,
  type HandoverNoteBlock,
  type NativeToolBlock,
  type ReasoningBlock,
  type RoutingDecisionBlock,
  type SlashCommandBlock,
  type TerminalCommandBlock,
  type TextDone,
  type ToolExecution,
  type ToolGroup,
  type ToolResultBlock,
  type UserMessageBlock,
  answeredElicitationItemId,
  slashCommandEchoItemId,
  slashCommandEchoText,
  structuredErrorFields,
} from "./blocks";
import { formatNativeLabel, formatToolArgsBrief } from "./blockStream";
import {
  type CompactionItem,
  type ConversationItem,
  type ErrorItem,
  type FunctionCallItem,
  type FunctionCallOutputItem,
  type MessageItem,
  type NativeToolItem,
  type ReasoningItem,
  type RoutingDecisionItem,
  type SlashCommandItem,
  type TerminalCommandItem,
  assistantMessagePhase,
  isCompactionItem,
  isErrorItem,
  isFunctionCallItem,
  isFunctionCallOutputItem,
  isMessageItem,
  isNativeToolItem,
  isReasoningItem,
  isRoutingDecisionItem,
  isSlashCommandItem,
  isTerminalCommandItem,
  terminalCommandSubmission,
} from "./conversationItems";
import { nativePolicyNameForAgentName } from "./nativeCodingAgents";
import { parsePermissionReviewRecord } from "./permissionReview";
import { routingExtrasFromWire } from "./routingDecision";
import {
  type ParsedSystemMessage,
  isClaudeAgentMessageContent,
  taskNotificationMarkerContent,
  codexQuestionReplyMarkerContent,
  questionAnswerFromContent,
  questionAnswerCoveredByReceipts,
  sameQuestionAnswer,
} from "./systemMessage";
import { readSubagentActivity } from "./subagentActivity";
import { subagentHandbackReport } from "./subagentHandback";
import { readTaskActivity } from "./taskActivity";

// Calls whose card asks the user a question rather than report work the
// agent did on its own. The elicitation that carried the card is never
// persisted, so history rebuilds it from the call and its result.
const ASK_USER_QUESTION_TOOL = "AskUserQuestion";
const EXIT_PLAN_MODE_TOOL = "ExitPlanMode";
// Codex's async question: the forwarder posts one call per question plus
// an output carrying the answer, so the same rebuild applies.
const ASYNC_QUESTION_TOOL = "request_user_input_async";

// Claude Code's ExitPlanMode result opens with this when the user
// approved; a rejection returns the feedback they typed instead.
const PLAN_APPROVED_PREFIX = "User has approved your plan";

// Each answer in an AskUserQuestion result is quoted against its question:
// `Your questions have been answered: "<question>"="<answer>", ...`.
const ANSWER_SEPARATOR = '"="';

/**
 * Walk persisted items in arrival order and emit a flat block list.
 *
 * Preserves item order. User-message items become `UserMessageBlock`s
 * carrying their full `content` (text + image + file) — attachment
 * rendering can read the content directly without going through a
 * pre-flattened `userText` string.
 *
 * Items without a `response_id` are silently skipped (defensive — the
 * server's persistence path always sets one).
 */
export function itemsToBlocks(items: ConversationItem[]): AnyBlock[] {
  const blocks: AnyBlock[] = [];
  const outputs = toolOutputsByCallId(items);
  const agents = agentNamesByResponseId(items);
  const handbacks = new Set<string>();
  const posted = new Map<string, FunctionCallItem | null>();
  const indexedAnswers = items.flatMap((item, index) => {
    if (
      isFunctionCallItem(item) &&
      (item.name === "ask_user_async" || item.name === "mcp__omnigent__ask_user_async")
    ) {
      // This tool returns immediately. Its output identifies the card, never the answer.
      const ref = /Question card #q([a-f\d]{6}) posted;/.exec(outputs.get(item.call_id) ?? "")?.[1];
      if (ref) posted.set(ref, posted.has(ref) ? null : item);
    }
    if (!isMessageItem(item) || item.role !== "user") return [];
    const message = questionAnswerFromContent(item.content);
    return message ? [{ index, message }] : [];
  });
  const answerRecords = indexedAnswers.map(({ message }) => message);
  const receipts = answerRecords.filter((message) => message.elicitationId !== undefined);
  const detached = detachedQuestionCards(posted, indexedAnswers, items);
  const answerOwners = questionAnswerOwners(items, outputs, indexedAnswers);
  const seenAnswers: typeof receipts = [];
  for (const [index, item] of items.entries()) {
    if (!item.response_id) continue;
    if (isMessageItem(item) && item.role === "user") {
      const answer = questionAnswerFromContent(item.content);
      if (answer) {
        if (
          (!answer.elicitationId && questionAnswerCoveredByReceipts(answer, receipts)) ||
          seenAnswers.some((seen) => sameQuestionAnswer(answer, seen))
        )
          continue;
        seenAnswers.push(answer);
      }
    }
    if (isFunctionCallItem(item)) {
      const report = handbackReportBlock(item);
      if (report !== null) {
        handbacks.add(item.call_id);
        blocks.push(report);
        continue;
      }
    }
    // The handback's result only confirms delivery; the report already shows.
    if (isFunctionCallOutputItem(item) && handbacks.has(item.call_id)) continue;
    if (isSlashCommandItem(item)) {
      const echo = skillEchoBlock(item);
      if (echo !== null) blocks.push(echo);
    }
    if (isFunctionCallItem(item)) {
      const history = detached.get(item);
      if (history) blocks.push(history);
      const card = answeredElicitationBlock(item, outputs.get(item.call_id));
      if (card !== null) {
        if (
          card.askUserQuestion &&
          card.response?.action === "accept" &&
          !hasAnswerRecord(
            card.response.content,
            indexedAnswers
              .filter((record) => answerOwners.get(record.index)?.has(index))
              .map((record) => record.message),
            item.name === ASYNC_QUESTION_TOOL ? item.call_id : undefined,
            secretQuestionTexts(card.askUserQuestion),
          )
        ) {
          card.response["_meta"] = { answerFallback: true };
        }
        blocks.push(card);
      }
    }
    const block = itemToBlock(item, agents.get(item.response_id));
    if (block !== null) blocks.push(block);
  }
  return blocks;
}

/** Only a unique posted reference and a matching, accepted receipt can
 * recover the original form. A split page or ambiguous short ID leaves
 * the standalone answer (including any attachments) intact. */
function detachedQuestionCards(
  posted: Map<string, FunctionCallItem | null>,
  records: { index: number; message: ParsedSystemMessage }[],
  items: ConversationItem[],
): Map<FunctionCallItem, ElicitationBlock> {
  const cards = new Map<FunctionCallItem, ElicitationBlock>();
  if (!posted.size) return cards;
  for (const { index, message } of records) {
    const receipt = items[index]!;
    const { elicitationId, answers } = message;
    if (
      !message.accepted ||
      message.cardRef ||
      !elicitationId ||
      !answers ||
      !isMessageItem(receipt) ||
      receipt.is_meta ||
      receipt.status !== "completed" ||
      !receipt.response_id ||
      !receipt.user_authored ||
      receipt.created_by ||
      receipt.origin ||
      receipt.web_stable_id ||
      receipt.workflow_receipt
    )
      continue;
    const ref = /^elicit_([a-f\d]{6})[a-f\d]{26}$/.exec(elicitationId)?.[1];
    if (!ref) continue;
    const call = posted.get(ref);
    if (!call || call.status !== "completed") continue;
    if (cards.has(call)) {
      cards.delete(call);
      posted.set(ref, null);
      continue;
    }
    const args = parsedArguments(call);
    const questions = castAskUserQuestionPayload(args)?.questions;
    if (
      !questions ||
      questions.length !== answers.length ||
      questions.some(
        (q, i) =>
          !q.question ||
          q.question !== answers[i]?.question ||
          (q.id && answers[i]?.id && q.id !== answers[i]?.id),
      )
    )
      continue;
    // The detached endpoint can expand a single prompt-keyed value into
    // multiple identical lines. Those copies cannot identify separate choices.
    const positions = new Map<string, number[]>();
    answers.forEach(({ id, question }, position) => {
      const key = id || question;
      const group = positions.get(key);
      if (group) group.push(position);
      else positions.set(key, [position]);
    });
    const content: Record<number, string> = {};
    for (const group of positions.values()) {
      const first = answers[group[0]!]!.answer;
      if (group.length > 1 && group.every((i) => answers[i]!.answer === first)) continue;
      for (const i of group) content[i] = answers[i]!.answer;
    }
    cards.set(call, {
      ...elicitationShell(call),
      // Keep the synthetic, unresolvable id from elicitationShell. A history
      // marker is display data, never proof that a live prompt was settled.
      asyncKind: "question",
      phase: "async_question",
      askUserQuestion: args,
      response: {
        action: "accept",
        _meta: { detachedReceiptId: elicitationId },
        // Only these synthetic cards have an ordered, fully matched receipt.
        // A question's text is not unique within a card.
        content,
      },
    });
  }
  return cards;
}

function questionAnswerOwners(
  items: ConversationItem[],
  outputs: Map<string, string>,
  records: { index: number; message: ParsedSystemMessage }[],
): Map<number, Set<number>> {
  const outputPositions = new Map<string, number>();
  items.forEach((item, index) => {
    if (isFunctionCallOutputItem(item)) outputPositions.set(item.call_id, index);
  });
  const calls = items.flatMap((item, index) => {
    if (!isFunctionCallItem(item)) return [];
    const outputIndex = outputPositions.get(item.call_id);
    const card = answeredElicitationBlock(item, outputs.get(item.call_id));
    return outputIndex !== undefined &&
      outputIndex > index &&
      card?.askUserQuestion &&
      card.response?.action === "accept"
      ? [{ index, outputIndex, item, card }]
      : [];
  });
  const owners = new Map<number, Set<number>>();
  for (const record of records) {
    const recordOwners = new Set<number>();
    for (const answer of record.message.answers ?? []) {
      if (!answer.id) continue;
      const exactCalls = calls.filter(
        ({ item, card }) =>
          item.name === ASYNC_QUESTION_TOOL &&
          item.call_id === answer.id &&
          recordFitsCall({ ...record.message, answers: [answer] }, card, item),
      );
      if (exactCalls.length === 1) recordOwners.add(exactCalls[0]!.index);
    }
    const candidates = calls.filter(({ index, outputIndex, item, card }) => {
      const inWindow = index < record.index && record.index < outputIndex;
      const exactCodexId =
        item.name === ASYNC_QUESTION_TOOL &&
        record.message.answers?.some((answer) => answer.id === item.call_id);
      return (inWindow || exactCodexId) && recordFitsCall(record.message, card, item);
    });
    if (candidates.length === 1) recordOwners.add(candidates[0]!.index);
    if (recordOwners.size) owners.set(record.index, recordOwners);
  }
  return owners;
}

function recordFitsCall(
  record: ParsedSystemMessage,
  card: ElicitationBlock,
  item: FunctionCallItem,
): boolean {
  const content = card.response?.content;
  if (!content) return false;
  const entries = Object.entries(content).map(([question, raw]) => ({
    question,
    answer: Array.isArray(raw) ? raw.join("; ") : String(raw),
  }));
  if (record.cardRef) {
    return (
      record.body === entries.map(({ question, answer }) => `${question} → ${answer}`).join("\n")
    );
  }
  const secrets = secretQuestionTexts(card.askUserQuestion ?? {});
  const knownQuestions = castAskUserQuestionPayload(card.askUserQuestion)?.questions ?? [];
  return Boolean(
    record.answers?.length &&
    record.answers.every((answer) =>
      entries.some((entry) => {
        const knownId = knownQuestions.find((question) => question.question === entry.question)?.id;
        return (
          entry.question === answer.question &&
          (secrets.has(entry.question) || entry.answer === answer.answer) &&
          (!answer.id || !knownId || answer.id === knownId) &&
          (item.name !== ASYNC_QUESTION_TOOL || !answer.id || answer.id === item.call_id)
        );
      }),
    ),
  );
}

function secretQuestionTexts(payload: Record<string, unknown>): Set<string> {
  const questions = Array.isArray(payload.questions) ? payload.questions : [];
  return new Set(
    questions.flatMap((entry: unknown) => {
      if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
      const question = entry as Record<string, unknown>;
      return question.isSecret === true && typeof question.question === "string"
        ? [question.question]
        : [];
    }),
  );
}

function hasAnswerRecord(
  content: Record<string, unknown> | undefined,
  records: ParsedSystemMessage[],
  expectedId?: string,
  secretQuestions = new Set<string>(),
): boolean {
  if (!content) return false;
  const entries = Object.entries(content).map(([question, raw]) => ({
    question,
    answer: Array.isArray(raw) ? raw.join("; ") : String(raw),
  }));
  if (entries.length === 0) return false;
  const legacyBody = entries.map(({ question, answer }) => `${question} → ${answer}`).join("\n");
  if (records.some((record) => record.cardRef && record.body === legacyBody)) return true;
  return entries.every(({ question, answer }) =>
    records.some((record) =>
      record.answers?.some(
        (candidate) =>
          candidate.question === question &&
          (secretQuestions.has(question) || candidate.answer === answer) &&
          (!expectedId || !candidate.id || candidate.id === expectedId),
      ),
    ),
  );
}

function agentNamesByResponseId(items: ConversationItem[]): Map<string, string | null> {
  const agents = new Map<string, string | null>();
  for (const item of items) {
    if (
      !item.response_id ||
      !(
        (isMessageItem(item) && item.role === "assistant") ||
        isFunctionCallItem(item) ||
        isReasoningItem(item)
      )
    ) {
      continue;
    }
    const name = item.model?.trim();
    if (!name) continue;
    const previous = agents.get(item.response_id);
    // A model id on routing/compaction items is not an agent identity. Multiple
    // speakers in one response are also insufficient to attribute its error.
    agents.set(item.response_id, previous === undefined || previous === name ? name : null);
  }
  return agents;
}

function toolOutputsByCallId(items: ConversationItem[]): Map<string, string> {
  const outputs = new Map<string, string>();
  for (const item of items) {
    if (isFunctionCallOutputItem(item)) outputs.set(item.call_id, item.output);
  }
  return outputs;
}

/**
 * Rebuild the answered question / plan card for a gated question call.
 *
 * The card the user answered rode an elicitation, which is never
 * persisted — so on reload the only trace of the exchange is the tool
 * call and the result carrying what the user picked. Reconstructing a
 * responded card from that pair puts the question and the answer back
 * in the transcript, alongside the tool row the live stream also shows.
 *
 * @param item - The persisted ``AskUserQuestion`` / ``ExitPlanMode`` /
 *   ``request_user_input_async`` call.
 * @param output - The paired tool result, or undefined when this batch of
 *   items doesn't hold it (still outstanding, or split across history
 *   pages). Without it the answer is unknown, so no card is rebuilt.
 * @returns The responded card, or ``null`` when this isn't a gated
 *   question / plan call or its answer can't be recovered.
 */
function answeredElicitationBlock(
  item: FunctionCallItem,
  output: string | undefined,
): ElicitationBlock | null {
  if (output === undefined) return null;
  if (
    item.name !== ASK_USER_QUESTION_TOOL &&
    item.name !== EXIT_PLAN_MODE_TOOL &&
    item.name !== ASYNC_QUESTION_TOOL
  ) {
    return null;
  }
  let args: Record<string, unknown>;
  try {
    args = JSON.parse(item.arguments) as Record<string, unknown>;
  } catch {
    return null;
  }
  if (item.name === EXIT_PLAN_MODE_TOOL) {
    if (exitPlanModePlan(args) === null) return null;
    return {
      ...elicitationShell(item),
      exitPlanMode: args,
      response: output.startsWith(PLAN_APPROVED_PREFIX)
        ? { action: "accept" }
        : { action: "decline", content: { feedback: output } },
    };
  }
  if (item.name === ASYNC_QUESTION_TOOL) {
    // Codex answers are read straight off the output: the question id in
    // the call names one instance, and the output is that instance's answer.
    const payload = castAskUserQuestionPayload(args);
    const question = payload?.questions[0]?.question;
    if (typeof question !== "string" || question === "") return null;
    return {
      ...elicitationShell(item),
      asyncKind: "question",
      askUserQuestion: args,
      response: { action: "accept", content: { [question]: output } },
    };
  }
  const payload = castAskUserQuestionPayload(args);
  if (payload === null) return null;
  const answers = answersFromToolResult(payload, output);
  if (Object.keys(answers).length === 0) return null;
  return {
    ...elicitationShell(item),
    askUserQuestion: args,
    response: { action: "accept", content: answers },
  };
}

/**
 * The fields a rebuilt card shares regardless of which built-in it came
 * from. The elicitation id is deliberately unresolvable — a responded
 * card renders no buttons, and the live id it was answered through is
 * long gone. ``policyName`` names the vendor so the card reads "Claude
 * Code" like the live one did.
 */
function elicitationShell(item: FunctionCallItem): Omit<ElicitationBlock, "response"> {
  const ctx = ctxFor(item);
  return {
    type: "elicitation",
    ctx: { ...ctx, itemId: answeredElicitationItemId(item.id) },
    elicitationId: `answered:${item.call_id}`,
    message: "",
    phase: "pre_tool_use",
    policyName: nativePolicyNameForAgentName(ctx.agent),
    contentPreview: "",
    requestedSchema: {},
    status: "responded",
  };
}

/**
 * Recover the answer the user picked for each question from Claude
 * Code's ``AskUserQuestion`` result text.
 *
 * The result quotes every answer against its question —
 * ``"<question>"="<answer>"`` — but neither side is escaped, so a
 * question containing a quote defeats generic parsing. Searching for
 * each known question verbatim sidesteps that: the questions come from
 * the call's own arguments, so they match exactly.
 *
 * @returns Question text → answer, keyed the way ``ApprovalCard``
 *   reads submitted answers. Empty when the result names no question.
 */
function answersFromToolResult(
  payload: AskUserQuestionPayload,
  output: string,
): Record<string, string> {
  const answers: Record<string, string> = {};
  for (const question of payload.questions) {
    const at = output.indexOf(`"${question.question}${ANSWER_SEPARATOR}`);
    if (at === -1) continue;
    const from = at + question.question.length + 1 + ANSWER_SEPARATOR.length;
    const end = answerEnd(output, from, payload.questions);
    answers[question.question] = output.slice(from, end);
  }
  return answers;
}

/**
 * Where the answer that starts at ``from`` ends. Answers are not escaped, so one can hold
 * quotes of its own (a session marker's title). It ends at the next answer's
 * ``", "<question>"=`` boundary; the last answer ends at the last quote, as the trailing
 * sentence has none.
 */
function answerEnd(
  output: string,
  from: number,
  questions: AskUserQuestionPayload["questions"],
): number {
  let next = -1;
  for (const question of questions) {
    const at = output.indexOf(`", "${question.question}${ANSWER_SEPARATOR}`, from);
    if (at !== -1 && (next === -1 || at < next)) next = at;
  }
  if (next !== -1) return next;
  const last = output.lastIndexOf('"');
  return last >= from ? last : output.length;
}

function itemToBlock(item: ConversationItem, agentName?: string | null): AnyBlock | null {
  const data = item as unknown as Record<string, unknown>;
  const app = mcpAppFromItem(data);
  const summary = summaryFromItem(data);
  if (summary) return { type: "discussion_summary", ctx: ctxFor(item), summary };
  if (app) return { type: "mcp_app", ctx: ctxFor(item), app };
  // Task markers place and fold like sub-agent markers, so they share the notice kind.
  if (readSubagentActivity(data) || readTaskActivity(data)) {
    return {
      type: "native_tool",
      ctx: ctxFor(item),
      toolType: "subagent_activity",
      label: formatNativeLabel("subagent_activity", data),
      data,
    };
  }
  if (isMessageItem(item) && item.role === "user") {
    // Claude Code's background-task wake: the CLI injects a
    // `<task-notification>` user entry (mirrored with `is_meta`) and
    // starts a new turn on it. Render it as a muted system marker so the
    // answer it interrupts keeps its own bubble instead of folding into
    // the follow-up work's "Worked for" row.
    const marker = taskNotificationMarkerContent(item.content);
    if (marker !== null) {
      return { ...userMessageToBlock(item), content: marker };
    }
    // A Codex question reply is protocol text, not prose — the raw tagged
    // JSON would otherwise render as a user bubble.
    const replyMarker = codexQuestionReplyMarkerContent(item.content);
    if (replyMarker !== null) {
      return { ...userMessageToBlock(item), content: replyMarker };
    }
    if (!item.is_meta && (item.created_by || item.user_authored === true)) {
      return userMessageToBlock(item);
    }
    if (isClaudeAgentMessageContent(item.content)) return null;
  }
  if (isMessageItem(item) && item.is_meta === true) {
    return null;
  }
  if (isMessageItem(item) && item.role === "user") {
    // Hide the compaction summary message injected by Claude Code
    // after /compact. It starts with a distinctive prefix and is
    // part of the model's context (needed for resume) but should
    // not be shown as a chat bubble in the web UI.
    if (isCompactionSummaryMessage(item)) {
      return null;
    }
    return userMessageToBlock(item);
  }
  if (isMessageItem(item) && item.role === "assistant") {
    return assistantMessageToBlock(item);
  }
  if (isFunctionCallItem(item)) {
    return functionCallToBlock(item);
  }
  if (isFunctionCallOutputItem(item)) {
    return functionCallOutputToBlock(item);
  }
  if (isErrorItem(item)) {
    return errorToBlock(item, agentName);
  }
  if (isReasoningItem(item)) {
    return reasoningToBlock(item);
  }
  if (isNativeToolItem(item)) {
    return nativeToolToBlock(item);
  }
  if (isCompactionItem(item)) {
    return compactionToBlock(item);
  }
  if (isSlashCommandItem(item)) {
    return slashCommandToBlock(item);
  }
  if (isRoutingDecisionItem(item)) {
    return routingDecisionToBlock(item);
  }
  if (isTerminalCommandItem(item)) {
    return terminalCommandToBlock(item);
  }
  // Unknown future item types — skip silently so the page still renders.
  return null;
}

/**
 * Detect the compaction summary message injected by Claude Code after
 * `/compact`. The message carries the conversation summary for the
 * model's context but should not render as a user chat bubble.
 */
function isCompactionSummaryMessage(item: MessageItem): boolean {
  const prefix = "This session is being continued from a previous conversation";
  for (const block of item.content) {
    if (block.type === "input_text" && typeof block.text === "string") {
      if (block.text.startsWith(prefix)) {
        return true;
      }
    }
  }
  return false;
}

function userMessageToBlock(item: MessageItem): UserMessageBlock {
  return {
    type: "user_message",
    ctx: ctxFor(item),
    // Forward the full content array verbatim so the renderer can
    // pluck text, images, and files without the translator imposing
    // an interpretation. Cast restricts to the user-input subset
    // (input_text / input_image / input_file); output_text would only
    // appear on assistant messages and is excluded here.
    content: item.content.filter(
      (
        c,
      ): c is Extract<
        MessageItem["content"][number],
        { type: "input_text" | "input_image" | "input_file" }
      > => c.type === "input_text" || c.type === "input_image" || c.type === "input_file",
    ),
    ...(item.workflow_receipt?.journal_entry_id && item.workflow_receipt.elicitation_id
      ? {
          workflowReceipt: {
            entryId: item.workflow_receipt.journal_entry_id,
            elicitationId: item.workflow_receipt.elicitation_id,
          },
        }
      : {}),
    ...(item.runtime_notice === true ? { runtimeNotice: true as const } : {}),
    ...(typeof item.origin === "string" ? { origin: item.origin } : {}),
  };
}

function assistantMessageToBlock(item: MessageItem): TextDone | HandoverNoteBlock {
  const phase = assistantMessagePhase(item.phase);
  const text = item.content
    .filter((b): b is { type: "output_text"; text: string } => b.type === "output_text")
    .map((b) => b.text)
    .join("");
  if (item.is_handover_note === true) {
    return { type: "handover_note", ctx: ctxFor(item), text };
  }
  return {
    type: "text_done",
    ctx: ctxFor(item),
    fullText: text,
    hasCodeBlocks: text.includes("```"),
    ...(item.interrupted === true ? { interrupted: true } : {}),
    ...(phase !== undefined ? { phase } : {}),
  };
}

function parsedArguments(item: FunctionCallItem): Record<string, unknown> {
  try {
    return JSON.parse(item.arguments) as Record<string, unknown>;
  } catch {
    return {};
  }
}

/** A sub-agent's handback call rendered as its final answer, or ``null``. */
function handbackReportBlock(item: FunctionCallItem): TextDone | null {
  const report = subagentHandbackReport(item.name, parsedArguments(item));
  if (report === null) return null;
  return {
    type: "text_done",
    ctx: ctxFor(item),
    fullText: report,
    hasCodeBlocks: report.includes("```"),
  };
}

function functionCallToBlock(item: FunctionCallItem): ToolGroup {
  const args = parsedArguments(item);
  const permissionReview = parsePermissionReviewRecord(item.permission_review);
  const execution: ToolExecution = {
    name: item.name,
    arguments: args,
    argsSummary: formatToolArgsBrief(item.name, args),
    callId: item.call_id,
    agentName: item.model ?? "",
    executedBy: "server",
    output: null,
    ...(permissionReview ? { permissionReview } : {}),
  };
  return {
    type: "tool_group",
    ctx: ctxFor(item),
    executions: [execution],
    iteration: 0,
  };
}

function functionCallOutputToBlock(item: FunctionCallOutputItem): ToolResultBlock {
  const ctx = ctxFor(item);
  return {
    type: "tool_result",
    ctx,
    name: "",
    callId: item.call_id,
    agentName: ctx.agent ?? "",
    output: item.output,
  };
}

function errorToBlock(item: ErrorItem, agentName?: string | null): ErrorBlock {
  return {
    type: "error",
    ctx: ctxFor(item),
    source: item.source,
    code: item.code,
    message: item.message,
    ...(item.level ? { level: item.level } : {}),
    ...structuredErrorFields(item, agentName),
  };
}

function reasoningToBlock(item: ReasoningItem): ReasoningBlock {
  return {
    type: "reasoning_block",
    ctx: ctxFor(item),
    reasoningText: (item.content ?? []).map((block) => block.text).join("\n\n"),
    summaryText: item.summary.map((block) => block.text).join("\n\n"),
  };
}

function nativeToolToBlock(item: NativeToolItem): NativeToolBlock {
  // Native tool items carry provider-specific fields directly on the
  // item. Forward the whole record as `data` so the renderer can pluck
  // out provider-specific fields. The `formatNativeLabel` helper
  // matches the live reducer's output for consistency.
  const data = item as unknown as Record<string, unknown>;
  return {
    type: "native_tool",
    ctx: ctxFor(item),
    toolType: item.type,
    label: formatNativeLabel(item.type, data),
    data,
  };
}

function compactionToBlock(item: CompactionItem): CompactionBlock {
  return {
    type: "compaction",
    ctx: ctxFor(item),
  };
}

/**
 * Re-materialize a skill receipt's typed text as a user bubble. The
 * skill `slash_command` item is the only transcript record of the
 * user's send, so without this echo the message vanishes behind the
 * Skill indicator. Command receipts (`/effort`, `/model`, …) stay
 * indicator-only — they are state changes, not prose. A missing
 * ``kind`` defaults to skill, matching ``slashCommandToBlock``.
 */
function skillEchoBlock(item: SlashCommandItem): UserMessageBlock | null {
  if (item.kind === "command") return null;
  return {
    type: "user_message",
    ctx: { ...ctxFor(item), itemId: slashCommandEchoItemId(item.id) },
    content: [{ type: "input_text", text: slashCommandEchoText(item.name, item.arguments) }],
  };
}

function slashCommandToBlock(item: SlashCommandItem): SlashCommandBlock {
  // Coerce a missing ``output`` (server-side exclude_none) to null.
  // Default ``kind`` to ``"skill"`` for items persisted before the
  // field was added — matches the SSE shim in ``sse.ts``.
  return {
    type: "slash_command",
    ctx: ctxFor(item),
    kind: item.kind === "command" ? "command" : "skill",
    name: item.name,
    arguments: item.arguments,
    output: typeof item.output === "string" ? item.output : null,
  };
}

function routingDecisionToBlock(item: RoutingDecisionItem): RoutingDecisionBlock {
  return {
    type: "routing_decision",
    ctx: ctxFor(item),
    model: item.model,
    applied: item.applied,
    rationale: typeof item.rationale === "string" ? item.rationale : "",
    ...(item.agent !== undefined && { agent: item.agent }),
    routing: routingExtrasFromWire(item as unknown as Record<string, unknown>),
  };
}

function terminalCommandToBlock(item: TerminalCommandItem): TerminalCommandBlock {
  return {
    type: "terminal_command",
    submission: terminalCommandSubmission(item.submission),
    ctx: ctxFor(item),
    kind: item.kind,
    input: item.input ?? null,
    stdout: item.stdout ?? null,
    stderr: item.stderr ?? null,
  };
}

function ctxFor(item: ConversationItem): BlockContext {
  // `BlockContext.timestamp` is the page-relative live-streaming clock —
  // use 0 as a stable sentinel for historical items so timer affordances
  // stay live-only. The server's epoch `created_at` travels separately as
  // `createdAtS` (drives the completed-turn "Worked for" duration).
  // `agent` comes from the item's `model` field when present.
  const agent = "model" in item && typeof item.model === "string" ? item.model : null;
  const depth = agent ? (agent.match(/\./g)?.length ?? 0) : 0;
  // Preserve human authorship only when the server sent it.
  const createdBy =
    "created_by" in item && typeof item.created_by === "string" ? item.created_by : undefined;
  const webStableId =
    "web_stable_id" in item && typeof item.web_stable_id === "string"
      ? item.web_stable_id
      : undefined;
  return {
    agent,
    depth,
    turn: 0,
    timestamp: 0,
    responseId: item.response_id,
    itemId: item.id,
    ...(webStableId !== undefined ? { webStableId } : {}),
    ...(item.type === "message" && item.role === "user" && item.status === "failed"
      ? { deliveryUnconfirmed: true }
      : {}),
    ...(createdBy !== undefined ? { createdBy } : {}),
    ...(typeof item.created_at === "number" && item.created_at > 0
      ? { createdAtS: item.created_at }
      : {}),
  };
}
