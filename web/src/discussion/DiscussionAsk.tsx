import { useState } from "react";
import { isRecord } from "@/lib/toolValue";
import type { Answer, AskOption } from "./api";

export function schemaOptions(schema: Record<string, unknown>): AskOption[] {
  const choice = isRecord(schema.properties) && schema.properties.choice;
  if (!isRecord(choice) || !Array.isArray(choice.enum)) return [];
  const labels = choice.enumNames;
  return choice.enum.flatMap((value, index) => {
    const label = Array.isArray(labels) ? labels[index] : undefined;
    return typeof value === "string"
      ? [{ choice: value, label: typeof label === "string" ? label : value }]
      : [];
  });
}

export function DiscussionAsk({
  options,
  onAnswer,
  onDismiss,
  disabled = false,
  hitLimits,
}: {
  options: AskOption[];
  onAnswer: (answer: Answer) => void;
  onDismiss?: () => void;
  disabled?: boolean;
  hitLimits?: string[];
}) {
  const [custom, setCustom] = useState(false);
  const [rounds, setRounds] = useState("");
  const [minutes, setMinutes] = useState("");
  const r = Number(rounds),
    m = Number(minutes);
  const valid =
    Number.isSafeInteger(r) &&
    Number.isSafeInteger(m) &&
    r >= 0 &&
    m >= 0 &&
    ((r > 0 && (!hitLimits || hitLimits.includes("rounds"))) ||
      (m > 0 && (!hitLimits || hitLimits.includes("time"))));
  return (
    <fieldset disabled={disabled} className="min-w-0 space-y-2 text-sm disabled:opacity-60">
      <div className="flex flex-wrap gap-2">
        {options.map(({ choice, label }) => (
          <button
            type="button"
            key={choice}
            className="rounded-lg border bg-background px-3 py-2 hover:bg-accent first:bg-foreground first:text-background"
            aria-expanded={choice === "custom" ? custom : undefined}
            onClick={() => (choice === "custom" ? setCustom(!custom) : onAnswer({ choice }))}
          >
            {choice === "custom" ? "自定义" : choice === "wrap_up" ? "收尾散会" : label}
          </button>
        ))}
        {onDismiss && (
          <button
            type="button"
            className="px-2 text-muted-foreground hover:underline"
            onClick={onDismiss}
          >
            稍后决定
          </button>
        )}
      </div>
      {custom && (
        <div className="flex flex-wrap items-center gap-2">
          {(["轮", "分钟"] as const).map((unit, index) => (
            <label key={unit} className="flex items-center gap-1">
              追加
              <input
                className="w-16 rounded border bg-background p-1"
                type="number"
                min="0"
                step="1"
                value={index ? minutes : rounds}
                onChange={(e) => (index ? setMinutes : setRounds)(e.target.value)}
              />
              {unit}
            </label>
          ))}
          <button
            type="button"
            disabled={!valid}
            className="rounded-lg bg-primary px-3 py-2 text-primary-foreground disabled:opacity-50"
            onClick={() => onAnswer({ choice: "custom", rounds: r, minutes: m })}
          >
            确认追加
          </button>
        </div>
      )}
      <p className="text-xs text-muted-foreground">
        决定前暂停计时，席位等待发言。{onDismiss ? "稍后仍可在讨论中回答。" : ""}
      </p>
    </fieldset>
  );
}
