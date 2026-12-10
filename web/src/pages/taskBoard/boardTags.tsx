import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { t } from "./taskBoardText";

export type TagKind = "host" | "project" | "kind" | "from" | "source" | "dim";

export function Tag({ kind, text, title = text }: { kind: TagKind; text: string; title?: string }) {
  const label =
    text || (kind === "host" ? t("tag.allHosts") : kind === "project" ? t("tag.noProject") : "");
  if (!label) return null;
  const characters = Array.from(label);
  return (
    <span className="tb-tag" data-kind={kind} title={title || label}>
      {characters.length > 24 ? `${characters.slice(0, 23).join("")}…` : label}
    </span>
  );
}

export function hostLabel(
  host: { id?: string; name?: string },
  aliases: Record<string, string>,
): string {
  const alias = host.id && Object.hasOwn(aliases, host.id) ? aliases[host.id]?.trim() : "";
  const name = host.name?.trim() || host.id || "";
  return (
    alias ||
    Array.from(name.split(".")[0])
      .slice(0, 8)
      .join("")
      .replace(/[-.]+$/, "")
  );
}

const taskGlyphs = {
  waiting: "!",
  needsReply: "?",
  forReview: "◇",
  stopped: "⏸",
  failed: "×",
  running: "▶",
  scheduled: "◔",
  idle: "◌",
  stalled: "⏸",
  blocked: "▮",
  ready: "◉",
  queued: "○",
  shelved: "–",
  done: "✓",
} as const;
const sessionGlyphs = {
  running: "▶",
  idle: "○",
  waiting: "!",
  archived: "□",
  disconnected: "×",
} as const;

export type BoardTaskState = keyof typeof taskGlyphs;
export type BoardSessionState = keyof typeof sessionGlyphs;
type BoardStateGlyphProps =
  { kind: "task"; state: BoardTaskState } | { kind: "session"; state: BoardSessionState };

export function BoardStateGlyph(props: BoardStateGlyphProps) {
  return (
    <span aria-hidden="true" className="tb-state-glyph" data-state={props.state}>
      {props.kind === "task" ? taskGlyphs[props.state] : sessionGlyphs[props.state]}
    </span>
  );
}

export function BoardLegend() {
  return (
    <Popover>
      <PopoverTrigger asChild>
        <button type="button" className="tb-filter-control">
          {t("legend.title")}
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" className="max-h-[70dvh] overflow-auto">
        <div className="tb-legend">
          <section aria-label={t("legend.tasks")}>
            <strong>{t("legend.tasks")}</strong>
            <ul>
              {(Object.keys(taskGlyphs) as BoardTaskState[]).map((state) => (
                <li key={state}>
                  <BoardStateGlyph kind="task" state={state} /> {t(`legend.task.${state}`)}
                </li>
              ))}
            </ul>
          </section>
          <section aria-label={t("legend.sessions")}>
            <strong>{t("legend.sessions")}</strong>
            <ul>
              {(Object.keys(sessionGlyphs) as BoardSessionState[]).map((state) => (
                <li key={state}>
                  <BoardStateGlyph kind="session" state={state} /> {t(`legend.session.${state}`)}
                </li>
              ))}
            </ul>
          </section>
        </div>
      </PopoverContent>
    </Popover>
  );
}
