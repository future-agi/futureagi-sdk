// Hand-written additions to `client.optimizations`.
//
// Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
// regeneration. The generated methods live in `./base`.

import { RequestOptions } from "../transport";
import type * as models from "../models";
import { OptimizationsResource } from "./base";
import { COLUMN_TERMINAL } from "./datasets";

export const OPTIMIZATION_TERMINAL: ReadonlySet<string> = COLUMN_TERMINAL;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function unwrapOpt(res: unknown): Record<string, unknown> {
  if (isRecord(res) && "result" in res) {
    const inner = res.result;
    return isRecord(inner) ? { ...inner } : { result: inner };
  }
  return isRecord(res) ? { ...res } : { result: res };
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/** `client.optimizations`: every generated `optimizations.*` method, plus stop/wait lifecycle helpers. */
export class Optimizations extends OptimizationsResource {
  /** Stop a running dataset optimization job. */
  async stop(optimizationId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return unwrapOpt(
      await this._t.raw(
        "POST",
        `/model-hub/dataset-optimization/${encodeURIComponent(optimizationId)}/stop/`,
        { body: {}, unwrap: null },
        options,
      ),
    );
  }

  /** Poll `client.optimizations.get(...)` until it reaches a terminal state. */
  async wait(
    optimizationId: string,
    params: {
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly sleep?: (ms: number) => Promise<void>;
    } = {},
    options?: RequestOptions,
  ): Promise<models.DatasetOptimizationDetail> {
    const timeoutMs = params.timeoutMs ?? 600_000;
    const pollIntervalMs = params.pollIntervalMs ?? 2_000;
    const sleep = params.sleep ?? defaultSleep;
    if (timeoutMs <= 0 || pollIntervalMs <= 0) {
      throw new RangeError("timeoutMs and pollIntervalMs must be positive");
    }
    const deadline = Date.now() + timeoutMs;
    while (true) {
      const detail = await this.get(optimizationId, options);
      const raw = detail as unknown as Record<string, unknown>;
      const status = String(raw.status ?? raw.state ?? "").trim().toLowerCase();
      if (OPTIMIZATION_TERMINAL.has(status)) {
        return detail;
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        throw new Error(`optimization ${optimizationId} did not finish within ${timeoutMs}ms`);
      }
      await sleep(Math.min(pollIntervalMs, remaining));
    }
  }
}
