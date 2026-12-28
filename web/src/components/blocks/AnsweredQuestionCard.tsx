import { CheckIcon, ChevronLeftIcon, ChevronRightIcon } from "lucide-react";
import { useRef, useState } from "react";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import type { AskUserQuestionPayload, ClaudeQuestion } from "@/lib/askUserQuestion";
import { interfaceText } from "@/lib/interfaceText";
import { eventMatchesShortcutAction } from "@/lib/keyboardShortcutPreferences";
import { ARCHIVE_TRANSCRIPT_ENTRY } from "@/pages/settings/search/catalog/archived";
import { SettingsDataRegion } from "@/pages/settings/search/settingsOwnership";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";

function answerText(value: unknown): string {
  // The receipt joins multi-select answers this way. Do not split it back
  // into guesses: both labels and typed answers can contain semicolons.
  if (Array.isArray(value) && value.every((item) => typeof item === "string"))
    return value.join("; ");
  return typeof value === "string" ? value : interfaceText("questionAnswerUnavailable");
}

interface AnsweredQuestionCardProps {
  payload: AskUserQuestionPayload;
  fromReceipt?: boolean;
  context?: string;
  answers?: Record<string, unknown>;
}

export function AnsweredQuestionCard(props: AnsweredQuestionCardProps) {
  const [page, setPage] = useState(0);
  const { questions } = props.payload;
  const index = Math.min(page, questions.length - 1);
  if (index < 0) return null;
  return (
    <SettingsDataRegion entry={ARCHIVE_TRANSCRIPT_ENTRY} region="answers" className="contents">
      {/* Only the current row is mounted. Keep its controls focused across page changes. */}
      {questions.slice(index, index + 1).map((question) => (
        <div key="current" data-settings-region-row="" className="contents">
          <AnswerPage {...props} question={question} index={index} setPage={setPage} />
        </div>
      ))}
    </SettingsDataRegion>
  );
}

function AnswerPage({
  payload,
  fromReceipt = false,
  context,
  answers,
  question,
  index,
  setPage,
}: AnsweredQuestionCardProps & {
  question: ClaudeQuestion;
  index: number;
  setPage: (page: number) => void;
}) {
  const [open, setOpen] = useState(false);
  const start = useRef<{ x: number; y: number; time: number } | null>(null);
  const { questions } = payload;
  const last = questions.length - 1;
  // Live forms key answers by protocol id or prompt. A shared key cannot
  // tell us which question the user answered, even if a value is present.
  // Reloaded Codex calls retain the ID but store the answer by prompt.
  function answerKey(item: ClaudeQuestion) {
    return item.id && answers && Object.hasOwn(answers, item.id) ? item.id : item.question;
  }
  const key = answerKey(question);
  // A sibling with its own ID answer still makes a legacy prompt fallback ambiguous.
  const byPrompt = key !== question.id;
  const ambiguous =
    open &&
    !fromReceipt &&
    questions.some(
      (other, i) =>
        i !== index && (answerKey(other) === key || (byPrompt && other.question === key)),
    );
  const value = ambiguous ? undefined : answers?.[fromReceipt ? index : key];
  function move(step: number) {
    setPage(Math.max(0, Math.min(last, index + step)));
  }
  return (
    <Collapsible
      open={open}
      onOpenChange={setOpen}
      onKeyDown={(event) => {
        if (
          !open ||
          !last ||
          event.defaultPrevented ||
          event.nativeEvent.isComposing ||
          !(
            event.target instanceof HTMLElement && event.target.hasAttribute("data-question-nav")
          ) ||
          window.getSelection()?.isCollapsed === false
        )
          return;
        if (eventMatchesShortcutAction(event, "questionCardPreviousQuestion")) move(-1);
        else if (eventMatchesShortcutAction(event, "questionCardNextQuestion")) move(1);
        else return;
        event.preventDefault();
        event.stopPropagation();
      }}
      data-testid="answered-question"
      className="min-w-0 rounded-lg border border-border text-sm"
    >
      <CollapsibleTrigger asChild>
        <button
          type="button"
          data-settings-row-action="toggle"
          data-question-nav=""
          className="group flex min-h-10 w-full cursor-pointer items-center gap-2 rounded-lg px-3 text-left hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
        >
          {!fromReceipt && <CheckIcon aria-hidden className="size-4 shrink-0 text-success" />}
          <span className="shrink-0 font-medium">
            {interfaceText(fromReceipt ? "questionAnswerRecord" : "questionAnswered")}
          </span>
          <span className="min-w-0 flex-1 truncate text-muted-foreground">
            {payload.questions[0]?.question}
          </span>
          <ChevronRightIcon
            aria-hidden
            className="size-4 shrink-0 text-muted-foreground group-data-[state=open]:rotate-90"
          />
        </button>
      </CollapsibleTrigger>
      <CollapsibleContent className="min-w-0 space-y-3 border-t border-border p-3 wrap-anywhere">
        {context && (
          <FilePathAwareMessageResponse sendCodeBlocks={false} allowShellCommands={false}>
            {context}
          </FilePathAwareMessageResponse>
        )}
        <div
          data-sidebar-swipe-ignore={last ? "" : undefined}
          onTouchStart={(event) => {
            const touch = event.touches[0];
            start.current =
              last &&
              event.touches.length === 1 &&
              touch &&
              window.getSelection()?.isCollapsed !== false
                ? { x: touch.clientX, y: touch.clientY, time: event.timeStamp }
                : null;
          }}
          onTouchMove={(event) => {
            const touch = event.touches[0];
            if (
              start.current &&
              (!touch ||
                event.touches.length !== 1 ||
                Math.abs(touch.clientY - start.current.y) > 28)
            )
              start.current = null;
          }}
          onTouchCancel={() => {
            start.current = null;
          }}
          onTouchEnd={(event) => {
            const origin = start.current;
            start.current = null;
            const touch = event.changedTouches[0];
            if (
              !origin ||
              !touch ||
              event.touches.length ||
              event.timeStamp - origin.time > 450 ||
              window.getSelection()?.isCollapsed === false
            )
              return;
            const dx = touch.clientX - origin.x;
            if (Math.abs(dx) >= 48 && Math.abs(dx) > 2 * Math.abs(touch.clientY - origin.y))
              move(dx < 0 ? 1 : -1);
          }}
        >
          {last > 0 && (
            <div className="mb-2 flex items-center justify-between gap-2">
              <button
                type="button"
                data-settings-row-action="previous"
                data-question-nav=""
                aria-disabled={index === 0}
                className="flex min-h-10 items-center gap-1 rounded-md px-1 hover:bg-muted aria-disabled:opacity-50"
                onClick={() => move(-1)}
              >
                <ChevronLeftIcon aria-hidden className="size-4" />
                {interfaceText("questionPrevious")}
              </button>
              <span aria-live="polite" className="shrink-0 tabular-nums">
                {index + 1} / {questions.length}
              </span>
              <button
                type="button"
                data-settings-row-action="next"
                data-question-nav=""
                aria-disabled={index === last}
                className="flex min-h-10 items-center gap-1 rounded-md px-1 hover:bg-muted aria-disabled:opacity-50"
                onClick={() => move(1)}
              >
                {interfaceText("questionNext")}
                <ChevronRightIcon aria-hidden className="size-4" />
              </button>
            </div>
          )}
          <section key={index} className="space-y-1.5 whitespace-pre-wrap">
            <p className="font-medium">
              {question.header && (
                <span className="mr-2 text-muted-foreground">{question.header}</span>
              )}
              {question.question}
            </p>
            {!question.isSecret && question.options.length > 0 && (
              <ul className="list-disc space-y-1 pl-5 text-muted-foreground">
                {question.options.map((option) =>
                  typeof option?.label === "string" ? (
                    <li key={option.label}>
                      {option.label}
                      {typeof option.description === "string" &&
                        option.description &&
                        ` · ${option.description}`}
                    </li>
                  ) : null,
                )}
              </ul>
            )}
            <div className="rounded-md bg-muted px-3 py-2">
              <p className="text-xs text-muted-foreground">{interfaceText("questionAnswer")}</p>
              <p>{question.isSecret ? "[redacted]" : answerText(value)}</p>
            </div>
          </section>
        </div>
      </CollapsibleContent>
    </Collapsible>
  );
}
