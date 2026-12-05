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

/** Keep membership stable while expanded, while still rendering current row data. */
export function usePackedPages<T>(
  items: T[],
  keyOf: (item: T) => string,
  unitsOf: (item: T) => number,
  maxUnits: number,
  frozen: boolean,
) {
  const [frozenKeys, setFrozenKeys] = useState<string[][] | null>(null);
  const packed = packPages(items, unitsOf, maxUnits);
  if (frozen && frozenKeys === null) setFrozenKeys(packed.map((page) => page.map(keyOf)));
  if (!frozen && frozenKeys !== null) setFrozenKeys(null);
  if (!frozen || frozenKeys === null) return packed;
  const current = new Map(items.map((item) => [keyOf(item), item]));
  return frozenKeys.map((page) =>
    page.flatMap((key) => (current.has(key) ? [current.get(key)!] : [])),
  );
}
