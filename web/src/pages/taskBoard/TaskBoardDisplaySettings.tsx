import { Segmented } from "@/components/ui/segmented";
import { useEffect, useState, type CSSProperties, type ReactNode } from "react";
import { MonitorIcon, MoonIcon, SunIcon } from "lucide-react";
import { Combobox, COMBOBOX_OPTION_THRESHOLD } from "@/components/ui/combobox";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import type { SystemStatusHost } from "@/hooks/useSystemStatus";
import { useUsageContextPreferences } from "@/hooks/useUsageContextPreferences";
import { PALETTES, PALETTE_TOKEN_CSS_NAMES } from "@/lib/themePalette";
import {
  boardDefaults,
  boardViews,
  type BoardPreferenceChange,
  type BoardPreferences,
  type BoardView,
} from "./taskBoardPreferences";
import type { TaskSource } from "./taskBoardData";
import type { UsageAccountView } from "@/pages/usageBoard/usageBoardData";
import { formatDate, t } from "./taskBoardText";
import { BoardIdentityMark, BoardProjectBullet } from "./BoardIdentityMark";
import {
  moveQuotaOrder,
  QuotaDragHandle,
  QuotaMoveButtons,
  QuotaSortableList,
  quotaAccounts,
  railEligibleAccounts,
  reorderQuotaOrder,
  useQuotaSortable,
} from "./TaskBoardQuota";
import { hostLabel } from "./boardTags";
import { PersonalAttentionSettingsSection } from "./TaskAttentionSettings";
import { TestNoticeSettings } from "./TestNoticeSettings";
import { TaskBoardOrganizerSettings } from "./TaskBoardOrganizerSettings";

type Update = (change: BoardPreferenceChange) => boolean | void;
const EMPTY_HOSTS: SystemStatusHost[] = [];
const EMPTY_PROJECTS: { key: string; name: string }[] = [];
export function useBoardAppearance(preferences: BoardPreferences) {
  const [systemDark, setDark] = useState(
    () => window.matchMedia?.("(prefers-color-scheme: dark)").matches ?? false,
  );
  useEffect(() => {
    const media = window.matchMedia?.("(prefers-color-scheme: dark)");
    if (!media) return;
    const change = () => setDark(media.matches);
    change();
    media.addEventListener("change", change);
    return () => media.removeEventListener("change", change);
  }, []);
  const dark = preferences.theme === "dark" || (preferences.theme === "system" && systemDark);
  const tokens = (PALETTES.find((palette) => palette.id === preferences.palette) ?? PALETTES[0])
    .tokens[dark ? "dark" : "light"];
  return {
    dark,
    style: Object.fromEntries(
      Object.entries(PALETTE_TOKEN_CSS_NAMES).map(([key, name]) => [
        `--${name}`,
        tokens[key as keyof typeof tokens],
      ]),
    ) as CSSProperties,
  };
}
export function BoardAppearanceControls({
  preferences,
  update,
  part = "all",
  labelled = false,
}: {
  preferences: BoardPreferences;
  update: Update;
  part?: "all" | "theme" | "palette";
  labelled?: boolean;
}) {
  return (
    <>
      {part !== "palette" && (
        <Segmented
          label={t("display.theme")}
          value={preferences.theme}
          onChange={(theme) => update({ theme })}
          options={(
            [
              ["system", MonitorIcon],
              ["light", SunIcon],
              ["dark", MoonIcon],
            ] as const
          ).map(([value, Icon]) => ({
            value,
            label: labelled ? (
              t(`display.${value}`)
            ) : (
              <Icon size={15} aria-label={t(`display.${value}`)} />
            ),
            title: t(`display.${value}`),
          }))}
        />
      )}
      {part !== "theme" &&
        (PALETTES.length > COMBOBOX_OPTION_THRESHOLD ? (
          <Combobox
            mode="select"
            options={PALETTES.map((palette) => ({ key: palette.id, label: palette.label }))}
            value={preferences.palette}
            onValueChange={(palette) => update({ palette: palette as BoardPreferences["palette"] })}
            aria-label={t("display.palette")}
            className="h-auto w-36 rounded-none! bg-transparent p-0"
          />
        ) : (
          <select
            aria-label={t("display.palette")}
            value={preferences.palette}
            onChange={(event) =>
              update({ palette: event.target.value as BoardPreferences["palette"] })
            }
          >
            {PALETTES.map((palette) => (
              <option key={palette.id} value={palette.id}>
                {palette.label}
              </option>
            ))}
          </select>
        ))}
    </>
  );
}
export function BoardClock() {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  return (
    <time className="tb-clock" dateTime={new Date(now).toISOString()}>
      <b>{formatDate(now, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" })}</b>
      <span>{formatDate(now, { weekday: "short", month: "long", day: "numeric" })}</span>
    </time>
  );
}
function Row({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <div className="tb-setting-row">
      <div>
        <b>{label}</b>
        {hint && <small>{hint}</small>}
      </div>
      <div className="tb-setting-control">{children}</div>
    </div>
  );
}
function QuotaOrderRow({
  account,
  first,
  last,
  onMove,
  itemRef,
  style,
  dragging,
  dragHandle,
}: {
  account: UsageAccountView;
  first: boolean;
  last: boolean;
  onMove: (step: -1 | 1) => void;
  itemRef?: (node: HTMLLIElement | null) => void;
  style?: CSSProperties;
  dragging?: boolean;
  dragHandle?: ReactNode;
}) {
  return (
    <li ref={itemRef} style={style} data-quota-dragging={dragging || undefined}>
      {dragHandle}
      <BoardIdentityMark id={account.id} label={account.display_name} product={account.product} />
      <span className="tb-quota-order-name" title={account.display_name}>
        {account.display_name}
      </span>
      <QuotaMoveButtons name={account.display_name} first={first} last={last} onMove={onMove} />
    </li>
  );
}
function SortableQuotaOrderRow({
  account,
  first,
  last,
  onMove,
}: {
  account: UsageAccountView;
  first: boolean;
  last: boolean;
  onMove: (step: -1 | 1) => void;
}) {
  const { setNodeRef, handleRef, attributes, listeners, style, isDragging } = useQuotaSortable(
    account.id,
  );
  return (
    <QuotaOrderRow
      account={account}
      first={first}
      last={last}
      onMove={onMove}
      itemRef={setNodeRef}
      style={style}
      dragging={isDragging}
      dragHandle={
        <QuotaDragHandle
          name={account.display_name}
          handleRef={handleRef}
          attributes={attributes}
          listeners={listeners}
        />
      }
    />
  );
}
export function TaskBoardDisplaySettings({
  preferences,
  update,
  storage,
  sources,
  accounts,
  hosts = EMPTY_HOSTS,
  projects = EMPTY_PROJECTS,
  digestAvailable = false,
}: {
  preferences: BoardPreferences;
  update: Update;
  storage: string;
  sources: TaskSource[];
  accounts: UsageAccountView[];
  hosts?: SystemStatusHost[];
  projects?: { key: string; name: string }[];
  digestAvailable?: boolean;
}) {
  useEffect(() => {
    if (!digestAvailable || typeof window === "undefined") return;
    if (!window.location.hash.includes("section=organizer")) return;
    document.getElementById("organizer-settings")?.scrollIntoView?.({ block: "start" });
  }, [digestAvailable]);
  const usageBoard = useUsageContextPreferences().board;
  const ordered = quotaAccounts(railEligibleAccounts(accounts, usageBoard), preferences.quotaOrder);
  const orderedIds = ordered.map((account) => account.id);
  const orderedNames = new Map(ordered.map((account) => [account.id, account.display_name]));
  const pick = (
    key: "lodStation" | "lodPhase" | "boardHours" | "watch",
    options: number[],
    unit: string,
  ) =>
    options.length > COMBOBOX_OPTION_THRESHOLD ? (
      <Combobox
        mode="select"
        options={options.map((value) => ({ key: String(value), label: `${value}${unit}` }))}
        value={String(preferences[key])}
        onValueChange={(value) => update({ [key]: Number(value) })}
        aria-label={t(`display.${key}`)}
        className="h-auto w-28 rounded-none! bg-transparent p-0"
      />
    ) : (
      <select
        aria-label={t(`display.${key}`)}
        value={preferences[key]}
        onChange={(event) => update({ [key]: Number(event.target.value) })}
      >
        {options.map((value) => (
          <option key={value} value={value}>
            {value}
            {unit}
          </option>
        ))}
      </select>
    );
  return (
    <section className="tb-display-settings" aria-label={t("display.settings")}>
      <div>
        <section>
          <h2>{t("display.opening")}</h2>
          <Row label={t("display.defaultView")} hint={t("display.nextOpen")}>
            <Segmented
              label={t("display.defaultView")}
              value={
                (boardViews as readonly string[]).includes(preferences.defaultView)
                  ? (preferences.defaultView as BoardView)
                  : "overview"
              }
              onChange={(defaultView) => update({ defaultView })}
              options={boardViews.map((value) => ({ value, label: t(`view.${value}`) }))}
              className="flex-wrap"
            />
          </Row>
        </section>
        <section>
          <h2>{t("display.appearance")}</h2>
          <Row label={t("display.theme")}>
            <BoardAppearanceControls
              preferences={preferences}
              update={update}
              part="theme"
              labelled
            />
          </Row>
          <Row label={t("display.palette")}>
            <BoardAppearanceControls preferences={preferences} update={update} part="palette" />
          </Row>
          <Row label={t("display.refresh")}>
            <Segmented
              label={t("display.refresh")}
              value={String(preferences.refresh)}
              onChange={(refresh) => update({ refresh: Number(refresh) })}
              options={[30, 60, 300, 0].map((refresh) => ({
                value: String(refresh),
                label: t(`display.refresh${refresh}`),
              }))}
            />
          </Row>
        </section>
      </div>
      <div>
        <section>
          <h2>{t("display.hostAliases")}</h2>
          {hosts.length === 0 && <p>{t("display.noHosts")}</p>}
          {hosts.map(({ host_id: id, name }) => (
            <Row key={id} label={name} hint={t("display.hostAliasHint")}>
              <Input
                type="text"
                key={preferences.hostAliases[id] ?? ""}
                aria-label={t("display.hostAlias", { host: name })}
                placeholder={hostLabel({ id, name }, {})}
                defaultValue={preferences.hostAliases[id] ?? ""}
                maxLength={24}
                onKeyDown={(event) => {
                  if (event.key === "Enter") event.currentTarget.blur();
                }}
                onBlur={({ currentTarget }) => {
                  const value = currentTarget.value.trim();
                  currentTarget.value = value;
                  if (value === (preferences.hostAliases[id] ?? "")) return;
                  update({ hostAliases: { [id]: value || null } });
                }}
              />
            </Row>
          ))}
        </section>
        <section>
          <h2>{t("view.sessions")}</h2>
          <Row label={t("display.askPrefixes")} hint={t("display.askPrefixesHint")}>
            <Input
              key={preferences.askPrefixes.join(", ")}
              className="min-w-0"
              aria-label={t("display.askPrefixes")}
              defaultValue={preferences.askPrefixes.join(", ")}
              onKeyDown={(event) => {
                if (event.key === "Enter") event.currentTarget.blur();
              }}
              onBlur={({ currentTarget }) => {
                const askPrefixes = [
                  ...new Set(
                    currentTarget.value
                      .split(",")
                      .map((value) => value.trim().slice(0, 80))
                      .filter(Boolean),
                  ),
                ].slice(0, 10);
                currentTarget.value = askPrefixes.join(", ");
                if (currentTarget.value !== preferences.askPrefixes.join(", "))
                  update({ askPrefixes });
              }}
            />
          </Row>
          <Row label={t("display.replyTier")} hint={t("display.replyTierHint")}>
            <Switch
              aria-label={t("display.replyTier")}
              checked={preferences.replyTier}
              onCheckedChange={(replyTier) => update({ replyTier })}
            />
          </Row>
        </section>
        <PersonalAttentionSettingsSection />
        <TestNoticeSettings />
        {digestAvailable && <TaskBoardOrganizerSettings projects={projects} />}
        <section>
          <h2>{t("band.quota")}</h2>
          <Row label={t("display.quotaOrder")} hint={t("display.quotaOrderHint")}>
            {ordered.length ? (
              <QuotaSortableList
                ids={orderedIds}
                names={orderedNames}
                disabled={ordered.length <= 1}
                onReorder={(fromId, toId) =>
                  update({
                    quotaOrder: reorderQuotaOrder(preferences.quotaOrder, orderedIds, fromId, toId),
                  })
                }
              >
                <ol className="tb-quota-order" aria-label={t("display.quotaOrder")}>
                  {ordered.map((account, index) => {
                    const onMove = (step: -1 | 1) =>
                      update({
                        quotaOrder: moveQuotaOrder(
                          preferences.quotaOrder,
                          orderedIds,
                          account.id,
                          step,
                        ),
                      });
                    return ordered.length > 1 ? (
                      <SortableQuotaOrderRow
                        key={account.id}
                        account={account}
                        first={index === 0}
                        last={index === ordered.length - 1}
                        onMove={onMove}
                      />
                    ) : (
                      <QuotaOrderRow
                        key={account.id}
                        account={account}
                        first={index === 0}
                        last={index === ordered.length - 1}
                        onMove={onMove}
                      />
                    );
                  })}
                </ol>
              </QuotaSortableList>
            ) : (
              <span>{t("quota.empty")}</span>
            )}
          </Row>
          <Row label={t("display.watch")} hint={t("display.watchHint")}>
            {pick("watch", [60, 70, 75, 80, 85, 90], "%")}
          </Row>
        </section>
        <section>
          <h2>{t("display.hidden")}</h2>
          <Row label={t("display.hideLabel")} hint={t("display.hideHint")}>
            <div className="tb-setting-chips">
              {sources.map((source, index) => (
                <button
                  type="button"
                  key={source.id}
                  aria-pressed={preferences.hiddenSources.includes(source.id)}
                  onClick={() =>
                    update({
                      hiddenSources: preferences.hiddenSources.includes(source.id)
                        ? preferences.hiddenSources.filter((id) => id !== source.id)
                        : [...preferences.hiddenSources, source.id],
                    })
                  }
                >
                  <BoardProjectBullet
                    index={index}
                    label={preferences.aliases[source.id] || source.name || source.id}
                  />
                  {preferences.aliases[source.id] || source.name || source.id}
                </button>
              ))}
            </div>
          </Row>
        </section>
      </div>
      <footer>
        <span role="status">{t(`display.storage.${storage}`)}</span>
        <button
          type="button"
          onClick={() => {
            const {
              aliases: _aliases,
              hostAliases: _hostAliases,
              pins: _pins,
              laneOrder: _laneOrder,
              savedViews: _savedViews,
              savedFilters: _savedFilters,
              ...display
            } = boardDefaults;
            update({ ...display, view: "settings" });
          }}
        >
          {t("display.reset")}
        </button>
      </footer>
    </section>
  );
}
