/** Display-column width and clipping helpers matching the server's 20-column rule. */

export const MAX_DISPLAY_COLUMNS = 20;

const ZERO_WIDTH_RE = /^[\p{Mn}\p{Me}\p{Cf}]$/u;

function isWideCodePoint(cp: number): boolean {
  return (
    (cp >= 0x1100 && cp <= 0x115f) ||
    cp === 0x231a ||
    cp === 0x231b ||
    cp === 0x2329 ||
    cp === 0x232a ||
    (cp >= 0x23e9 && cp <= 0x23ec) ||
    cp === 0x23f0 ||
    cp === 0x23f3 ||
    (cp >= 0x25fd && cp <= 0x25fe) ||
    (cp >= 0x2614 && cp <= 0x2615) ||
    (cp >= 0x2648 && cp <= 0x2653) ||
    cp === 0x267f ||
    cp === 0x2693 ||
    cp === 0x26a1 ||
    (cp >= 0x26aa && cp <= 0x26ab) ||
    (cp >= 0x26bd && cp <= 0x26be) ||
    (cp >= 0x26c4 && cp <= 0x26c5) ||
    cp === 0x26ce ||
    cp === 0x26d4 ||
    cp === 0x26ea ||
    (cp >= 0x26f2 && cp <= 0x26f3) ||
    cp === 0x26f5 ||
    cp === 0x26fa ||
    cp === 0x26fd ||
    cp === 0x2705 ||
    (cp >= 0x270a && cp <= 0x270b) ||
    cp === 0x2728 ||
    cp === 0x274c ||
    cp === 0x274e ||
    (cp >= 0x2753 && cp <= 0x2755) ||
    cp === 0x2757 ||
    (cp >= 0x2795 && cp <= 0x2797) ||
    cp === 0x27b0 ||
    cp === 0x27bf ||
    (cp >= 0x2b1b && cp <= 0x2b1c) ||
    cp === 0x2b50 ||
    cp === 0x2b55 ||
    (cp >= 0x2e80 && cp <= 0x303e) ||
    (cp >= 0x3041 && cp <= 0xa4cf) ||
    (cp >= 0xa960 && cp <= 0xa97c) ||
    (cp >= 0xac00 && cp <= 0xd7a3) ||
    (cp >= 0xf900 && cp <= 0xfaff) ||
    (cp >= 0xfe10 && cp <= 0xfe19) ||
    (cp >= 0xfe30 && cp <= 0xfe6f) ||
    (cp >= 0xff00 && cp <= 0xff60) ||
    (cp >= 0xffe0 && cp <= 0xffe6) ||
    cp === 0x16fe0 ||
    cp === 0x16fe1 ||
    (cp >= 0x16fe3 && cp <= 0x16fe4) ||
    (cp >= 0x17000 && cp <= 0x18d08) ||
    (cp >= 0x1aff0 && cp <= 0x1b2fb) ||
    cp === 0x1f004 ||
    cp === 0x1f0cf ||
    cp === 0x1f18e ||
    (cp >= 0x1f191 && cp <= 0x1f19a) ||
    (cp >= 0x1f200 && cp <= 0x1f2ff) ||
    (cp >= 0x1f300 && cp <= 0x1f64f) ||
    (cp >= 0x1f680 && cp <= 0x1f6ff) ||
    (cp >= 0x1f900 && cp <= 0x1faff) ||
    (cp >= 0x20000 && cp <= 0x3fffd)
  );
}

function charDisplayWidth(ch: string): number {
  if (ZERO_WIDTH_RE.test(ch)) return 0;
  const cp = ch.codePointAt(0);
  if (cp === undefined) return 0;
  return isWideCodePoint(cp) ? 2 : 1;
}

export function displayWidth(value: string): number {
  let total = 0;
  for (const ch of value) {
    total += charDisplayWidth(ch);
  }
  return total;
}

export function isClippedDisplayWidth(value: string, limit = MAX_DISPLAY_COLUMNS): boolean {
  return displayWidth(value) > limit;
}

export function clipDisplayWidth(value: string, limit = MAX_DISPLAY_COLUMNS): string {
  if (displayWidth(value) <= limit) return value;
  if (limit <= 1) return "…".slice(0, Math.max(0, limit));
  let out = "";
  let used = 0;
  for (const ch of value) {
    const chWidth = charDisplayWidth(ch);
    if (used + chWidth > limit - 1) break;
    out += ch;
    used += chWidth;
  }
  return `${out.trimEnd()}…`;
}

export function hasInvalidDisplayChars(value: string): boolean {
  for (const ch of value) {
    const cp = ch.codePointAt(0);
    if (cp !== undefined && (cp < 0x20 || cp === 0x7f || cp === 0x2028 || cp === 0x2029)) {
      return true;
    }
  }
  return false;
}
