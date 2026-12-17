/** Span reconciliation shared by dictation insertion and cleanup consumers. */

export interface Span {
  start: number;
  length: number;
}

export interface TextEdit {
  changeStart: number;
  changeEnd: number;
  replacementEnd: number;
  delta: number;
  insertion: boolean;
  inserted: string;
}

/** Locate one external edit between the text dictation produced and the draft now. */
export function editDiff(oldText: string, newText: string): TextEdit {
  const shortest = Math.min(oldText.length, newText.length);
  let prefix = 0;
  while (prefix < shortest && oldText[prefix] === newText[prefix]) prefix += 1;
  let suffix = 0;
  while (
    suffix < shortest - prefix &&
    oldText[oldText.length - 1 - suffix] === newText[newText.length - 1 - suffix]
  )
    suffix += 1;
  const changeStart = prefix;
  const changeEnd = oldText.length - suffix;
  const replacementEnd = newText.length - suffix;
  return {
    changeStart,
    changeEnd,
    replacementEnd,
    delta: newText.length - oldText.length,
    insertion: changeStart === changeEnd,
    inserted: newText.slice(changeStart, replacementEnd),
  };
}

/** Map a dictated segment across an edit; touching, overlapping, or fused boundary text drops it. */
export function mapSpanThroughEdit(span: Span, edit: TextEdit): Span | null {
  if (span.length === 0) return null;
  const end = span.start + span.length;
  if (edit.insertion) {
    if (edit.changeStart < span.start) {
      return { start: span.start + edit.delta, length: span.length };
    }
    if (edit.changeStart === span.start) {
      return /\s$/.test(edit.inserted)
        ? { start: span.start + edit.delta, length: span.length }
        : null;
    }
    if (edit.changeStart > end) return span;
    if (edit.changeStart === end) {
      return /^\s/.test(edit.inserted) ? span : null;
    }
    return null;
  }
  if (end <= edit.changeStart) return span;
  if (span.start >= edit.changeEnd) return { start: span.start + edit.delta, length: span.length };
  return null;
}

/** Keep a live caret where it was while a background replacement lands elsewhere. */
export function shiftCaretAcrossReplacement(
  position: number,
  start: number,
  end: number,
  replacementLength: number,
): number {
  const delta = replacementLength - (end - start);
  if (position <= start) return position;
  if (position >= end) return position + delta;
  return start + replacementLength;
}
