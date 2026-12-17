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
  };
}

/** Map a dictated segment across an edit; touching or overlapping text drops it. */
export function mapSpanThroughEdit(span: Span, edit: TextEdit): Span | null {
  if (span.length === 0) return null;
  const end = span.start + span.length;
  if (edit.insertion) {
    if (edit.changeStart <= span.start)
      return { start: span.start + edit.delta, length: span.length };
    if (edit.changeStart >= end) return span;
    return null;
  }
  if (end <= edit.changeStart) return span;
  if (span.start >= edit.changeEnd) return { start: span.start + edit.delta, length: span.length };
  return null;
}

/** Map the edited boundaries of a span touched by an edit (for preserving user edits). */
export function mapSpanBounds(span: Span, edit: TextEdit): { start: number; end: number } {
  const end = span.start + span.length;
  const mapStart = (position: number) =>
    position <= edit.changeStart
      ? position
      : position >= edit.changeEnd
        ? position + edit.delta
        : edit.changeStart;
  const mapEnd = (position: number) =>
    position <= edit.changeStart
      ? position
      : position >= edit.changeEnd
        ? position + edit.delta
        : edit.replacementEnd;
  return { start: mapStart(span.start), end: mapEnd(end) };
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
