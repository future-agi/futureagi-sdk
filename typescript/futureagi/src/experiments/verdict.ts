/** A verdict as `client.evals.test` and the results of evaluations write it. The case of the letters does not matter. */
export type VerdictWord = "Pass" | "Passed" | "Fail" | "Failed";

const VERDICTS = new Map([
  ["pass", true],
  ["passed", true],
  ["true", true],
  ["fail", false],
  ["failed", false],
  ["false", false],
]);

/** Whether a value says passed or failed. Undefined for everything else, such as "N/A", "running", null or a number. */
function verdictOf(value: unknown): boolean | undefined {
  if (typeof value === "boolean") return value;
  return typeof value === "string" ? VERDICTS.get(value.trim().toLowerCase()) : undefined;
}

/**
 * The score and the verdict in what an evaluator or a test gives: a number, a verdict, or an object with `score` or
 * `passed`. The score is null when there is no result, which counts neither as passed nor as 0.
 */
export function readScore(raw: unknown): { score: number | null; passed?: boolean } {
  if (typeof raw === "number") return { score: Number.isFinite(raw) ? raw : null };
  const verdict = verdictOf(raw);
  if (verdict !== undefined) return { score: Number(verdict), passed: verdict };
  if (typeof raw !== "object" || raw === null) return { score: null };
  const { score, passed } = raw as { score?: unknown; passed?: unknown };
  const said = verdictOf(passed);
  if (score === undefined || score === null) return said === undefined ? { score: null } : { score: Number(said), passed: said };
  const read = typeof score === "object" ? { score: null } : readScore(score);
  // A score that is given and is none, such as NaN, is no result, and the verdict made from it is none either.
  return said === undefined || read.score === null ? read : { ...read, passed: said };
}
