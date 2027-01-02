// Hand-written additions to `client.projects`.
//
// Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
// regeneration. The generated methods live in `./base`.

import type { ProjectDetailResult } from "../models";
import type { RequestOptions } from "../transport";
import { ProjectsResource, type ProjectsGetParams } from "./base";

export interface SetProjectSamplingRateParams {
  name?: string;
  samplingContactAttribute?: string;
}

function requireProjectId(projectId: string): string {
  const text = String(projectId).trim();
  if (!text) {
    throw new Error("projectId is required");
  }
  return text;
}

function validateSamplingRate(samplingRate: number): number {
  if (typeof samplingRate !== "number" || !Number.isFinite(samplingRate) || samplingRate < 0 || samplingRate > 1) {
    throw new RangeError("samplingRate must be a finite number between 0 and 1");
  }
  return samplingRate;
}

/** `client.projects`: every generated `projects.*` method, plus the hand-written additions in this file. */
export class Projects extends ProjectsResource {
  /**
   * Return a tracing project by its identifier. The request options are the third argument; without one, they are also
   * read from the second, where they were in 0.4.0.
   */
  override get(id: string, params?: ProjectsGetParams | RequestOptions, options?: RequestOptions): Promise<ProjectDetailResult> {
    return super.get(id, (params ?? {}) as ProjectsGetParams, options ?? (params as RequestOptions));
  }

  /** Return the current trace scan sampling rate (0 to 1) for a project. */
  async getSamplingRate(projectId: string, options?: RequestOptions): Promise<number> {
    const pid = requireProjectId(projectId);
    const project = await this.get(pid, {}, options);
    return typeof project?.sampling_rate === "number" ? project.sampling_rate : 0;
  }

  /**
   * Update a project's trace scan sampling rate (0 to 1).
   * When `params.name` is omitted, fetches the project first so its existing name is preserved.
   */
  async setSamplingRate(
    projectId: string,
    samplingRate: number,
    params: SetProjectSamplingRateParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const pid = requireProjectId(projectId);
    const rate = validateSamplingRate(samplingRate);
    let resolvedName = typeof params.name === "string" ? params.name.trim() : "";
    if (!resolvedName) {
      const project = await this.get(pid, {}, options);
      resolvedName = typeof project?.name === "string" ? project.name.trim() : "";
      if (!resolvedName) {
        throw new Error("project name could not be resolved; pass name explicitly");
      }
    }
    const body: Record<string, unknown> = {
      project_id: pid,
      name: resolvedName,
      sampling_rate: rate,
    };
    if (params.samplingContactAttribute !== undefined) {
      body.sampling_contact_attribute = params.samplingContactAttribute;
    }
    return (await this._t.raw(
      "POST",
      "/tracer/project/update_project_name/",
      { body, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }
}
