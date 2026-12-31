// Hand-written additions to `client.evals.tasks`.

import type { EvalTaskCreateResult } from "../models";
import type { RequestOptions } from "../transport";
import { EvalsTasksResource, type EvalsTasksCreateParams as TaskCreateParams } from "./base";

export interface EvalsTasksCreateParams extends TaskCreateParams {
  /** @deprecated The server sets the start of a task itself. */
  start_time?: string | null;
  /** @deprecated The server sets the end of a task itself. */
  end_time?: string | null;
}

let timesWarned = false;

/** `client.evals.tasks`: every generated `evals.tasks.*` method, plus the hand-written additions in this file. */
export class EvalsTasks extends EvalsTasksResource {
  /** Create an online evaluation task. */
  override create(params: EvalsTasksCreateParams, options?: RequestOptions): Promise<EvalTaskCreateResult> {
    const { start_time, end_time } = params;
    if (start_time === undefined && end_time === undefined) return super.create(params, options);
    if (!timesWarned) {
      timesWarned = true;
      console.warn("[futureagi] evals.tasks.create: the server sets the start and the end of a task itself and does not use start_time and end_time.");
    }
    return super.create(params, { ...options, extraBody: { start_time, end_time, ...options?.extraBody } });
  }
}
