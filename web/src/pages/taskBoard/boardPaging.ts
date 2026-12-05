import { useLayoutEffect, useState, type RefObject } from "react";

export const DEFAULT_PAGE_UNITS = 10;

export function packPages<T>(items: T[], unitsOf: (item: T) => number, maxUnits: number): T[][] {
  const pages: T[][] = [];
  let page: T[] = [];
  let units = 0;
  for (const item of items) {
    const size = unitsOf(item);
    if (page.length && units + size > maxUnits) {
      pages.push(page);
      page = [];
      units = 0;
    }
    page.push(item);
    units += size;
  }
  if (page.length) pages.push(page);
  return pages;
}

/** Attach to the collapsed row or its persistent collapsed header. */
export function useRestingUnits(
  ref: RefObject<HTMLElement | null>,
  report: (units: 1 | 2) => void,
  frozen = false,
) {
  useLayoutEffect(() => {
    const row = ref.current;
    if (!row || frozen || typeof ResizeObserver === "undefined") return;
    const measure = () => {
      const unit = Number.parseFloat(getComputedStyle(row).getPropertyValue("--tb-line-unit"));
      if (unit > 0) report(row.getBoundingClientRect().height > unit + 1 ? 2 : 1);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(row);
    return () => observer.disconnect();
  }, [ref, report, frozen]);
}

function useBoardPageSlots<T>(
  items: T[],
  keyOf: (item: T) => string,
  unitsOf: (item: T) => number,
  maxUnits: number,
  frozen: boolean,
  filterKey = "",
) {
  const [snapshot, setSnapshot] = useState<{ filterKey: string; keys: string[][] } | null>(null);
  const pack = () =>
    packPages(items, unitsOf, maxUnits).map((page, slot) => ({ items: page, slot }));
  if (!frozen) {
    if (snapshot) setSnapshot(null);
    return pack();
  }
  if (snapshot?.filterKey === filterKey) {
    const current = new Map(items.map((item) => [keyOf(item), item]));
    const retained = snapshot.keys
      .map((keys, slot) => ({
        items: keys.flatMap((key) => (current.has(key) ? [current.get(key)!] : [])),
        slot,
      }))
      .filter((page) => page.items.length);
    if (retained.length) return retained;
  }
  const packed = pack();
  if (snapshot?.filterKey !== filterKey || packed.length) {
    setSnapshot({ filterKey, keys: packed.map((page) => page.items.map(keyOf)) });
  }
  return packed;
}

/** Keep membership stable while expanded, while still rendering current row data. */
export function usePackedPages<T>(
  items: T[],
  keyOf: (item: T) => string,
  unitsOf: (item: T) => number,
  maxUnits: number,
  frozen: boolean,
  filterKey = "",
) {
  return useBoardPageSlots(items, keyOf, unitsOf, maxUnits, frozen, filterKey).map(
    (page) => page.items,
  );
}

export function clampBoardPage(page: number, count: number) {
  return Math.max(0, Math.min(Number.isFinite(page) ? Math.trunc(page) : 0, count - 1));
}

export function useBoardPagination<T>(
  items: T[],
  keyOf: (item: T) => string,
  unitsOf: (item: T) => number,
  {
    maxUnits = DEFAULT_PAGE_UNITS,
    filterKey,
    frozen,
  }: { maxUnits?: number; filterKey: string; frozen: boolean },
) {
  const slots = useBoardPageSlots(items, keyOf, unitsOf, maxUnits, frozen, filterKey);
  const [selection, setSelection] = useState({ filterKey, slot: 0 });
  const matching = slots.findIndex(({ slot }) => slot >= selection.slot);
  const page =
    selection.filterKey === filterKey
      ? clampBoardPage(matching === -1 ? slots.length - 1 : matching, slots.length)
      : 0;
  const slot = slots[page]?.slot ?? 0;
  if (selection.filterKey !== filterKey || selection.slot !== slot)
    setSelection({ filterKey, slot });
  return {
    pages: slots.map((entry) => entry.items),
    page,
    setPage: (index: number) =>
      setSelection({ filterKey, slot: slots[clampBoardPage(index, slots.length)]?.slot ?? 0 }),
  };
}
