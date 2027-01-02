/** The items of a list argument. A value given on its own is a list of one: spread, a text would become its letters. */
export function asList<T>(value: Iterable<T> | T): T[] {
  if (value === undefined || value === null) {
    throw new TypeError(`A list is needed, not ${String(value)}.`);
  }
  return typeof value === "object" && Symbol.iterator in value ? [...(value as Iterable<T>)] : [value as T];
}

/** The list given under one of several names. Two at once are refused, because only one of them could be sent. */
export function oneList<T>(given: Record<string, Iterable<T> | T | null | undefined>): T[] | undefined {
  const names = Object.keys(given).filter((name) => given[name] !== undefined && given[name] !== null);
  if (names.length > 1) {
    throw new Error(`Give only one of ${names.join(" and ")}.`);
  }
  return names.length === 0 ? undefined : asList(given[names[0]!] as Iterable<T> | T);
}
