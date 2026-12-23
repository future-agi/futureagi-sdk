// Hand-written additions to `client.dashboards`.
//
// Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
// regeneration. The generated methods live in `./base`.

import type { RequestOptions } from "../transport";
import { DashboardsResource } from "./base";

export const DASHBOARD_EXPORT_SCHEMA_VERSION = 1;

export interface DashboardWidgetExport {
  name: string;
  description?: string;
  position?: number;
  width?: number;
  height?: number;
  query_config?: Record<string, unknown>;
  chart_config?: Record<string, unknown>;
}

export interface DashboardExportBody {
  name: string;
  description?: string;
  widgets?: DashboardWidgetExport[];
}

export interface DashboardExportPayload {
  schema_version: number;
  exported_at?: string;
  dashboard: DashboardExportBody;
}

function requireDashboardId(dashboardId: string): string {
  const text = String(dashboardId).trim();
  if (!text) {
    throw new Error("dashboardId is required");
  }
  return encodeURIComponent(text);
}

function validateImportPayload(payload: DashboardExportPayload): Record<string, unknown> {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    throw new Error("payload must be an object");
  }
  if (payload.schema_version !== DASHBOARD_EXPORT_SCHEMA_VERSION) {
    throw new Error(
      `Unsupported schema_version: ${String(payload.schema_version)}. Supported version: ${DASHBOARD_EXPORT_SCHEMA_VERSION}.`,
    );
  }
  if (
    !payload.dashboard ||
    typeof payload.dashboard !== "object" ||
    Array.isArray(payload.dashboard)
  ) {
    throw new Error("payload.dashboard must be an object");
  }
  return { ...payload };
}

/** `client.dashboards`: every generated `dashboards.*` method, plus the hand-written additions in this file. */
export class Dashboards extends DashboardsResource {
  /** Export a dashboard and its active widgets as a versioned JSON payload. */
  async exportDashboard(
    dashboardId: string,
    options?: RequestOptions,
  ): Promise<DashboardExportPayload> {
    const encodedId = requireDashboardId(dashboardId);
    return (await this._t.raw(
      "GET",
      `/tracer/dashboard/${encodedId}/export/`,
      { unwrap: "result" },
      options,
    )) as DashboardExportPayload;
  }

  /** Import a versioned dashboard JSON payload into the active workspace. */
  async importDashboard(
    payload: DashboardExportPayload,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body = validateImportPayload(payload);
    return (await this._t.raw(
      "POST",
      "/tracer/dashboard/import/",
      { body, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }
}
