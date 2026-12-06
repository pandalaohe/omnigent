import { ChevronLeftIcon, ChevronRightIcon } from "lucide-react";
import type { CSSProperties, ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { clampBoardPage, DEFAULT_PAGE_UNITS } from "./boardPaging";
import { useBoardKeyboard } from "./boardKeyboard";
import { t } from "./taskBoardText";

export function FixedPane({
  children,
  pager,
  units = DEFAULT_PAGE_UNITS,
  label,
}: {
  children: ReactNode;
  pager?: ReactNode;
  units?: number;
  label: string;
}) {
  return (
    <section
      className="tb-fixed-pane"
      aria-label={label}
      style={{ "--tb-pane-units": units } as CSSProperties}
    >
      <div className="tb-fixed-pane-body" tabIndex={0}>
        {children}
      </div>
      {pager && <div className="tb-fixed-pane-footer">{pager}</div>}
    </section>
  );
}

export function PinnedPager({
  page: requestedPage,
  pages,
  onChange,
  total,
  formatValue = String,
  keyboard = true,
}: {
  page: number;
  pages: number;
  onChange: (page: number) => void;
  total?: number;
  formatValue?: (value: number) => string;
  keyboard?: boolean;
}) {
  const page = clampBoardPage(requestedPage, pages);
  useBoardKeyboard(
    {
      ArrowLeft: page > 0 ? () => onChange(page - 1) : undefined,
      ArrowRight: page + 1 < pages ? () => onChange(page + 1) : undefined,
    },
    keyboard && pages > 1,
  );
  if (pages <= 1) return null;
  return (
    <nav className="tb-pager" aria-label={t("pager.title")}>
      <Button
        size="icon-sm"
        variant="ghost"
        disabled={page <= 0}
        onClick={() => onChange(page - 1)}
        aria-label={t("pager.previous")}
      >
        <ChevronLeftIcon className="size-4" />
      </Button>
      <span role="status">
        {t("pager.page", { page: formatValue(page + 1), pages: formatValue(pages) })}
      </span>
      <Button
        size="icon-sm"
        variant="ghost"
        disabled={page + 1 >= pages}
        onClick={() => onChange(page + 1)}
        aria-label={t("pager.next")}
      >
        <ChevronRightIcon className="size-4" />
      </Button>
      {total !== undefined && (
        <small>{t("routes.pagerTotal", { count: formatValue(total) })}</small>
      )}
    </nav>
  );
}

export function BoardPager(props: Omit<Parameters<typeof PinnedPager>[0], "keyboard">) {
  return <PinnedPager {...props} keyboard={false} />;
}
