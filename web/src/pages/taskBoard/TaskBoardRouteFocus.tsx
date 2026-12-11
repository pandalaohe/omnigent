import { useState, useRef, useEffect, type CSSProperties } from "react";
import { ChevronDownIcon, ChevronRightIcon, XIcon } from "lucide-react";
import {
  eventMatchesShortcutAction,
  isPlainEnter,
  ownsShortcutKey,
} from "@/lib/keyboardShortcutPreferences";
import { t } from "./taskBoardText";
import { routeState, type MapGroup, type RouteEntry } from "./taskBoardRouteModel";

export function RouteGroupsPanel({
  entries,
  selected,
  projectLabel,
  onChange,
  onClose,
}: {
  entries: RouteEntry[];
  selected: string[];
  projectLabel: (id: string) => string;
  onChange: (ids: string[]) => void;
  onClose: () => void;
}) {
  const [query, setQuery] = useState("");
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    input.current?.focus();
  }, []);
  const needle = query.trim().toLocaleLowerCase();
  const projects = new Map<string, Map<string, { group: MapGroup; count: number }>>();
  for (const { project, group } of entries) {
    const label = group.name || t("group.default");
    if (
      ![projectLabel(project), label, group.badge].some((text) =>
        text.toLocaleLowerCase().includes(needle),
      )
    )
      continue;
    let groups = projects.get(project);
    if (!groups) {
      groups = new Map();
      projects.set(project, groups);
    }
    const row = groups.get(group.id);
    if (row) row.count += 1;
    else groups.set(group.id, { group, count: 1 });
  }
  return (
    <section className="rt-focus rt-project-groups" aria-label={t("routes.focus")}>
      <header>
        <b>{t("routes.focus")}</b>
        <input
          ref={input}
          type="search"
          value={query}
          aria-label={t("routes.groupSearch")}
          placeholder={t("routes.groupSearch")}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== "Escape") return;
            event.preventDefault();
            event.stopPropagation();
            if (query) setQuery("");
            else onClose();
          }}
        />
        <button type="button" onClick={() => onChange([])} disabled={!selected.length}>
          {t("routes.focusReset")}
        </button>
        <button
          type="button"
          className="rt-focus-close"
          aria-label={t("detail.close")}
          onClick={onClose}
        >
          <XIcon size={14} />
        </button>
      </header>
      <div className="rt-focus-list">
        {[...projects]
          .sort(([a], [b]) => projectLabel(a).localeCompare(projectLabel(b)))
          .map(([project, groups]) => {
            const label = projectLabel(project);
            const expanded = !collapsed.has(project);
            return (
              <section key={project}>
                <h3>
                  <button
                    type="button"
                    aria-expanded={expanded}
                    aria-label={t(expanded ? "routes.collapseProject" : "routes.expandProject", {
                      project: label,
                    })}
                    onClick={() => {
                      const next = new Set(collapsed);
                      if (expanded) next.add(project);
                      else next.delete(project);
                      setCollapsed(next);
                    }}
                  >
                    {expanded ? <ChevronDownIcon size={14} /> : <ChevronRightIcon size={14} />}
                    <span>{label}</span>
                    <small>{t("routes.groupCount", { count: groups.size })}</small>
                  </button>
                </h3>
                {expanded &&
                  [...groups.values()].map(({ group, count }) => (
                    <label key={group.id}>
                      <input
                        type="checkbox"
                        checked={selected.includes(group.id)}
                        onChange={(event) =>
                          onChange(
                            event.target.checked
                              ? [...selected, group.id]
                              : selected.filter((id) => id !== group.id),
                          )
                        }
                      />
                      <span>{group.name || t("group.default")}</span>
                      <small>{t("routes.stops", { count })}</small>
                    </label>
                  ))}
              </section>
            );
          })}
        {!projects.size && <p>{t("filter.noResults")}</p>}
      </div>
    </section>
  );
}

export function TaskBoardRouteFocus({
  groups,
  selected,
  onChange,
  sourceName,
  sourceColor,
  onClose,
}: {
  groups: MapGroup[];
  selected: string[];
  onChange: (ids: string[]) => void;
  sourceName: (source: string) => string;
  sourceColor: (source: string) => string;
  onClose: () => void;
}) {
  const [query, setQuery] = useState(""),
    [active, setActive] = useState(0),
    [page, setPage] = useState(0),
    input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    input.current?.focus();
  }, []);
  const open = (group: MapGroup) =>
    group.tasks.filter(
      (task) =>
        task["omnigent.ai:sourceDisplay"]?.historyState?.active !== false &&
        routeState(task) !== "done",
    ).length;
  const sources = [...new Set(groups.map((group) => group.source))]
    .map((source) => ({
      source,
      rows: groups
        .filter(
          (group) =>
            group.source === source &&
            (group.name + group.badge + source).toLowerCase().includes(query.trim().toLowerCase()),
        )
        .sort((a, b) => open(b) - open(a)),
    }))
    .filter((source) => source.rows.length);
  const visible = sources.flatMap((source) => source.rows.map((group) => group.id));
  const toggle = (ids: string[]) => {
    const held = new Set(selected),
      all = ids.every((id) => held.has(id));
    ids.forEach((id) => (all ? held.delete(id) : held.add(id)));
    onChange([...held]);
  };
  const bullet = (color: string, label: string) => (
    <i
      className={`rt-bullet${label.length === 1 ? " round" : ""}`}
      style={{ "--rt-color": color } as CSSProperties}
    >
      {label}
    </i>
  );
  return (
    <section className="rt-focus" aria-label={t("routes.focusTitle")}>
      <header>
        <b>{t("routes.focusTitle")}</b>
        <input
          ref={input}
          value={query}
          placeholder={t("routes.focusPlaceholder")}
          data-owns-command-enter
          onChange={(event) => {
            setQuery(event.target.value);
            setActive(0);
            setPage(0);
          }}
          onKeyDown={(event) => {
            if (!ownsShortcutKey(event.nativeEvent)) return;
            const selectAll = eventMatchesShortcutAction(event, "selectAllTaskBoardMatches");
            if (selectAll || isPlainEnter(event)) {
              event.preventDefault();
              event.stopPropagation();
              if (selectAll) toggle(visible);
              else if (visible[active]) toggle([visible[active]]);
              event.currentTarget.select();
              return;
            }
            if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault();
              if (visible.length)
                setActive(
                  (active + (event.key === "ArrowDown" ? 1 : -1) + visible.length) % visible.length,
                );
            }
            if (event.key === "Escape") {
              event.preventDefault();
              event.stopPropagation();
              if (query) {
                setQuery("");
                setActive(0);
                setPage(0);
              } else onClose();
            }
          }}
        />
        <button type="button" onClick={() => toggle(visible)}>
          {t(
            visible.length && visible.every((id) => selected.includes(id))
              ? "search.none"
              : "search.all",
          )}
        </button>
        <button
          type="button"
          onClick={() => {
            const held = new Set(selected);
            visible.forEach((id) => (held.has(id) ? held.delete(id) : held.add(id)));
            onChange([...held]);
          }}
        >
          {t("search.invert")}
        </button>
        <button
          type="button"
          onClick={() => {
            setQuery("");
            setActive(0);
            onChange([]);
          }}
        >
          {t("routes.focusReset")}
        </button>
        <button
          type="button"
          className="rt-focus-close"
          aria-label={t("detail.close")}
          onClick={onClose}
        >
          <XIcon size={14} />
        </button>
      </header>
      <div className="rt-focus-list">
        {sources.slice(page * 12, (page + 1) * 12).map(({ source, rows }) => (
          <section key={source}>
            <h6>
              <label>
                <input
                  type="checkbox"
                  checked={rows.every((group) => selected.includes(group.id))}
                  onChange={() => toggle(rows.map((group) => group.id))}
                />
                {bullet(sourceColor(source), sourceName(source).slice(0, 1).toUpperCase())}
                <b>{sourceName(source)}</b>
              </label>
            </h6>
            {rows.map((group) => (
              <label className={visible[active] === group.id ? "active" : ""} key={group.id}>
                <input
                  type="checkbox"
                  checked={selected.includes(group.id)}
                  onChange={() => toggle([group.id])}
                />
                {bullet(group.color, group.badge)}
                <span>{group.name}</span>
                {open(group) > 0 && <em>{open(group)}</em>}
              </label>
            ))}
          </section>
        ))}
        {sources.length > 12 && (
          <nav>
            <button type="button" disabled={!page} onClick={() => setPage(page - 1)}>
              {t("pager.previous")}
            </button>
            <span>
              {t("pager.page", { page: page + 1, pages: Math.ceil(sources.length / 12) })}
            </span>
            <button
              type="button"
              disabled={(page + 1) * 12 >= sources.length}
              onClick={() => setPage(page + 1)}
            >
              {t("pager.next")}
            </button>
          </nav>
        )}
      </div>
      <footer>
        {t(selected.length ? "routes.focusSelected" : "routes.focusAll", {
          count: selected.length,
        })}
      </footer>
    </section>
  );
}
