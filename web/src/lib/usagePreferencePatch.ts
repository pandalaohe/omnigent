const keyedBoardFields = new Set(["windows", "renewals", "fees"]);

export function usagePreferenceObject(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function mergeUsageBoard(previous: unknown, patch: unknown, apply: boolean) {
  const board = { ...usagePreferenceObject(previous) };
  for (const [key, value] of Object.entries(usagePreferenceObject(patch))) {
    if (keyedBoardFields.has(key) && value !== null) {
      const fields = { ...usagePreferenceObject(board[key]), ...usagePreferenceObject(value) };
      board[key] = apply
        ? Object.fromEntries(Object.entries(fields).filter(([, row]) => row !== null))
        : fields;
    } else if (key === "hidden" && value && typeof value === "object" && !Array.isArray(value)) {
      const changes = usagePreferenceObject(value);
      if (apply) {
        const hidden = new Set(Array.isArray(board.hidden) ? board.hidden : []);
        for (const [pool, shown] of Object.entries(changes)) {
          if (shown === true) hidden.delete(pool);
          if (shown === false) hidden.add(pool);
        }
        board.hidden = [...hidden];
      } else {
        board.hidden = { ...usagePreferenceObject(board.hidden), ...changes };
      }
    } else if (apply && value === null) {
      Reflect.deleteProperty(board, key);
    } else {
      board[key] = value;
    }
  }
  return board;
}

export function mergeUsagePreferencePatch(previous: unknown, next: unknown, apply = false) {
  if (next === null) return null;
  const before = usagePreferenceObject(previous);
  const changes = usagePreferenceObject(next);
  const merged = { ...before, ...changes };
  if (changes.board !== undefined)
    merged.board = mergeUsageBoard(before.board, changes.board, apply);
  return merged;
}

function difference(previous: unknown, next: unknown, includeRemoved: boolean) {
  const before = usagePreferenceObject(previous);
  const after = usagePreferenceObject(next);
  const keys = includeRemoved
    ? new Set([...Object.keys(before), ...Object.keys(after)])
    : Object.keys(after);
  return Object.fromEntries(
    [...keys].flatMap((key) =>
      JSON.stringify(before[key]) === JSON.stringify(after[key]) ? [] : [[key, after[key] ?? null]],
    ),
  );
}

export function usagePreferenceDifference(
  previous: unknown,
  next: unknown,
  includeRemoved: boolean,
) {
  const before = usagePreferenceObject(previous);
  const after = usagePreferenceObject(next);
  const result = difference(before, after, includeRemoved);
  if (result.board !== undefined) {
    const oldBoard = usagePreferenceObject(before.board);
    const newBoard = usagePreferenceObject(after.board);
    const board = difference(oldBoard, newBoard, includeRemoved);
    for (const key of Object.keys(board)) {
      const value = newBoard[key];
      if (
        (keyedBoardFields.has(key) || (key === "hidden" && !Array.isArray(value))) &&
        value !== null &&
        value !== undefined
      ) {
        const fields = difference(oldBoard[key], newBoard[key], includeRemoved);
        if (Object.keys(fields).length) board[key] = fields;
        else Reflect.deleteProperty(board, key);
      }
    }
    if (Object.keys(board).length) result.board = board;
    else Reflect.deleteProperty(result, "board");
  }
  return result;
}
