import type { AnyBlock, ElicitationBlock } from "@/lib/blocks";

interface WaitFacts {
  questions: Map<string, ElicitationBlock>;
  answers: Map<string, string>;
  delivered: Set<string>;
  confirmed: Set<string>;
}

const byBlocks = new WeakMap<readonly AnyBlock[], WaitFacts>();

// Only the assistant's preview changed. The immutable input and question facts still apply.
export function retainWaitFacts(previous: readonly AnyBlock[], next: readonly AnyBlock[]) {
  const facts = byBlocks.get(previous);
  if (facts) byBlocks.set(next, facts);
}

export function indexWaits(blocks: readonly AnyBlock[]) {
  const cached = byBlocks.get(blocks);
  if (cached) return cached;
  const facts: WaitFacts = {
    questions: new Map(),
    answers: new Map(),
    delivered: new Set(),
    confirmed: new Set(),
  };
  for (const block of blocks) {
    if (block.type === "elicitation" && block.journalEntryId) {
      facts.questions.set(block.journalEntryId, block);
    } else if (block.type === "user_message" && !block.ctx.deliveryUnconfirmed) {
      if (block.ctx.webStableId) facts.confirmed.add(block.ctx.webStableId);
      if (block.ctx.itemId) facts.delivered.add(block.ctx.itemId);
      const answer = block.workflowReceipt;
      if (answer) facts.answers.set(answer.entryId, answer.elicitationId);
    }
  }
  byBlocks.set(blocks, facts);
  return facts;
}
