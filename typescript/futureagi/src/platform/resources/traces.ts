// Hand-written additions to `client.traces`.
//
// Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
// regeneration. The generated methods live in `./base`.

import type { RequestOptions } from "../transport";
import { TracesResource } from "./base";
import { Evals, type ScoreTracesParams, type ScoreTracesTask, type TraceScore } from "./evals";

/** `client.traces`: every generated `traces.*` method, plus the hand-written additions in this file. */
export class Traces extends TracesResource {
  /**
   * Evaluate stored traces with a saved eval template via a historical eval task.
   *
   * Delegates to `client.evals.scoreTraces(...)` so callers can evaluate stored traces
   * directly from `client.traces.evaluate(...)` and inspect per-trace scores, status,
   * and any per-row errors.
   */
  async evaluate(params: ScoreTracesParams, options?: RequestOptions): Promise<TraceScore[] | ScoreTracesTask> {
    return new Evals(this._t).scoreTraces(params, options);
  }
}
