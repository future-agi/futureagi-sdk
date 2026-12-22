// Hand-written read-only resource for `client.insights`.
//
// Wraps the platform Insights read endpoints under `/tracer/insights/`:
// - `listConfigs(projectId)` -> `GET /tracer/insights/configs/?project_id=...`
// - `getConfig(configId)` -> `GET /tracer/insights/configs/{configId}/`
// - `listRuns(configId)` -> returns `runs` from `GET /tracer/insights/configs/{configId}/`
// - `getRun(runId)` -> `GET /tracer/insights/runs/{runId}/`
// - `listRunUnits(runId, params)` -> `GET /tracer/insights/runs/{runId}/units/`

import { Resource } from "../resource";
import type { RequestOptions } from "../transport";

export interface InsightListRunUnitsParams {
  categoryId?: string;
  subCategoryId?: string;
  unitIds?: string | readonly string[];
  offset?: number;
  limit?: number;
  includeContent?: boolean;
  extraQuery?: Record<string, unknown>;
}

function requireId(value: string, label: string): string {
  const text = String(value).trim();
  if (!text) {
    throw new Error(`${label} is required`);
  }
  return text;
}

function seg(value: string, label: string): string {
  return encodeURIComponent(requireId(value, label));
}

function cleanQuery(
  values: Record<string, unknown>,
  extra?: Record<string, unknown>,
): Record<string, unknown> | undefined {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(values)) {
    if (v !== undefined && v !== null) {
      out[k] = v;
    }
  }
  if (extra) {
    for (const [k, v] of Object.entries(extra)) {
      if (v !== undefined && v !== null) {
        out[k] = v;
      }
    }
  }
  return Object.keys(out).length > 0 ? out : undefined;
}

/** Read-only `client.insights` resource for saved Insights configs, runs, and units. */
export class Insights extends Resource {
  /** List saved Insights report configs for a project, newest first. */
  async listConfigs(
    projectId: string,
    params: { extraQuery?: Record<string, unknown> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const query = cleanQuery({ project_id: requireId(projectId, "projectId") }, params.extraQuery);
    return (await this._t.raw("GET", "/tracer/insights/configs/", { query, unwrap: "result" }, options)) as Record<
      string,
      unknown
    >;
  }

  /** Fetch one saved Insights report config with its latest runs. */
  async getConfig(
    configId: string,
    params: { extraQuery?: Record<string, unknown> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return (await this._t.raw(
      "GET",
      `/tracer/insights/configs/${seg(configId, "configId")}/`,
      { query: params.extraQuery, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }

  /** Return the latest runs recorded under a saved Insights report config. */
  async listRuns(
    configId: string,
    params: { extraQuery?: Record<string, unknown> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>[]> {
    const config = await this.getConfig(configId, params, options);
    const runs = config?.runs;
    return Array.isArray(runs) ? (runs as Record<string, unknown>[]) : [];
  }

  /** Fetch one Insights run's status, progress, and full report. */
  async getRun(
    runId: string,
    params: { extraQuery?: Record<string, unknown> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return (await this._t.raw(
      "GET",
      `/tracer/insights/runs/${seg(runId, "runId")}/`,
      { query: params.extraQuery, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }

  /** List analysed units for an Insights run, optionally filtered by category or unit IDs. */
  async listRunUnits(
    runId: string,
    params: InsightListRunUnitsParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const formattedUnitIds =
      params.unitIds === undefined
        ? undefined
        : typeof params.unitIds === "string"
          ? params.unitIds
          : params.unitIds.map((u) => String(u).trim()).filter(Boolean).join(",");
    const formattedIncludeContent =
      params.includeContent === undefined ? undefined : params.includeContent ? "true" : "false";
    const query = cleanQuery(
      {
        category_id: params.categoryId,
        sub_category_id: params.subCategoryId,
        unit_ids: formattedUnitIds,
        offset: params.offset,
        limit: params.limit,
        include_content: formattedIncludeContent,
      },
      params.extraQuery,
    );
    return (await this._t.raw(
      "GET",
      `/tracer/insights/runs/${seg(runId, "runId")}/units/`,
      { query, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }
}
