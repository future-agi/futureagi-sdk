// Hand-written additions to `client.usage`.
//
// Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
// regeneration. The generated methods live in `./base`.
//
// Every method on `client.usage` is strictly read-only (`GET`):
// - Usage v2 analytics: `overview`, `timeSeries`, `workspaceBreakdown`
// - Billing v2 reads: `billingOverview`, `plansAndAddons`, `pricingCatalog`,
//   `effectiveLimits`, `budgets`, `invoices`, `getInvoice`
// - Billing ledger v1 reads: `balance`, `ledgerUsage`, `ledgerEntries`,
//   `ledgerInvoices`, `workspaceUsage`, `workspaceEntries`

import { NotFoundError } from "../errors";
import type { UsageOverviewResult } from "../models";
import type { RequestOptions } from "../transport";
import { UsageResource, type UsageOverviewParams as OverviewParams } from "./base";

export interface UsageOverviewParams extends OverviewParams {
  /** @deprecated The overview is for the whole organization: a server that cannot limit it to a workspace says so. */
  workspace_id?: string | null;
}

/** The deployment does not provide the requested billing or usage endpoint. */
export class UsageEndpointUnavailableError extends NotFoundError {}

/** The deployment does not provide the usage overview endpoint. */
export class UsageOverviewUnavailableError extends UsageEndpointUnavailableError {}

/** The text of a 404 when the server has no such route. With any other text the route exists and the server gives a reason. */
const NO_SUCH_ROUTE = /^404 (?:HTTP 404|not found\.?)?$/i;

function isMissingRoute(error: unknown): error is NotFoundError {
  return error instanceof NotFoundError && NO_SUCH_ROUTE.test(error.message);
}

export type LedgerExportFormat = "json" | "csv";

export interface UsagePeriodParams {
  period?: string;
  periodEnd?: string;
  extraQuery?: Record<string, unknown>;
}

export interface ExtraQueryParams {
  extraQuery?: Record<string, unknown>;
}

export interface LedgerUsageParams {
  period?: string;
  groupBy?: string | readonly string[];
  product?: string;
  format?: LedgerExportFormat;
  extraQuery?: Record<string, unknown>;
}

export interface LedgerEntriesParams {
  from?: string;
  to?: string;
  period?: string;
  kind?: string | readonly string[];
  product?: string;
  dimension?: string;
  funding?: string;
  agentId?: string;
  apiKeyId?: string;
  purpose?: string;
  cursor?: string;
  limit?: number;
  format?: LedgerExportFormat;
  extraQuery?: Record<string, unknown>;
}

export interface LedgerInvoicesParams {
  cursor?: string;
  limit?: number;
  kind?: string | readonly string[];
  extraQuery?: Record<string, unknown>;
}

export interface BillingBalanceRemaining {
  promotional_micros: number;
  commit_micros: number;
  purchased_micros: number;
}

export interface BillingGatewayBalance {
  state: string;
  granted_total_micros: number | null;
  granted_version: number | null;
  spent_micros: number | null;
  held_micros: number | null;
  available_micros: number | null;
}

export interface BillingAutoTopup {
  enabled: boolean;
  threshold_micros: number | null;
  amount_micros: number | null;
  daily_count_cap: number | null;
  daily_amount_cap_micros: number | null;
  disabled_reason: string | null;
}

export interface BillingBalance {
  org_id: string;
  as_of: string;
  currency: string;
  billing_channel: string;
  funding: string;
  billing_path: string;
  cutover_at: string | null;
  balance_micros: number;
  debt_micros: number;
  remaining: BillingBalanceRemaining;
  promotional_expiring: Array<{ amount_micros: number; expires_at: string }>;
  refusing: boolean;
  gateway: BillingGatewayBalance;
  low_balance_threshold_micros: number | null;
  auto_topup: BillingAutoTopup;
  [key: string]: unknown;
}

export interface BillingEntriesPage {
  items: Record<string, unknown>[];
  next_cursor: string | null;
  [key: string]: unknown;
}

export interface BillingUsageReport {
  period?: string;
  rows?: Record<string, unknown>[];
  totals?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface BillingInvoicesPage {
  items: Record<string, unknown>[];
  next_cursor: string | null;
  [key: string]: unknown;
}

function requireNonEmpty(value: string, label: string): string {
  const text = String(value).trim();
  if (!text) {
    throw new Error(`${label} is required`);
  }
  return text;
}

const DOT_SEGMENT = /^(?:\.|%2e){1,2}$/i;

function seg(value: string, label: string): string {
  const text = requireNonEmpty(value, label);
  if (DOT_SEGMENT.test(text)) {
    throw new Error(`${label} cannot be a dot path segment (${JSON.stringify(text)})`);
  }
  return encodeURIComponent(text);
}

function csvParam(value?: string | readonly string[]): string | undefined {
  if (value === undefined) return undefined;
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed || undefined;
  }
  const parts = value.map((item) => String(item).trim()).filter(Boolean);
  return parts.length > 0 ? parts.join(",") : undefined;
}

function validateFormat(value?: string): LedgerExportFormat | undefined {
  if (value === undefined) return undefined;
  const normalized = String(value).trim().toLowerCase();
  if (normalized !== "json" && normalized !== "csv") {
    throw new Error("format must be 'json' or 'csv'");
  }
  return normalized;
}

function validateLimit(value?: number): number | undefined {
  if (value === undefined) return undefined;
  if (!Number.isInteger(value) || value < 1) {
    throw new Error("limit must be a positive integer");
  }
  return value;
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

function buildEntriesRequest(params: LedgerEntriesParams): {
  query: Record<string, unknown> | undefined;
  decode: "json" | "text";
} {
  const format = validateFormat(params.format);
  const query = cleanQuery(
    {
      from: params.from,
      to: params.to,
      period: params.period,
      kind: csvParam(params.kind),
      product: params.product,
      dimension: params.dimension,
      funding: params.funding,
      agent_id: params.agentId,
      api_key_id: params.apiKeyId,
      purpose: params.purpose,
      cursor: params.cursor,
      limit: validateLimit(params.limit),
      format,
    },
    params.extraQuery,
  );
  return { query, decode: format === "csv" ? "text" : "json" };
}

function buildLedgerUsageRequest(params: LedgerUsageParams): {
  query: Record<string, unknown> | undefined;
  decode: "json" | "text";
} {
  const format = validateFormat(params.format);
  const query = cleanQuery(
    {
      period: params.period,
      group_by: csvParam(params.groupBy),
      product: params.product,
      format,
    },
    params.extraQuery,
  );
  return { query, decode: format === "csv" ? "text" : "json" };
}

/** `client.usage`: read-only usage analytics, billing summaries, and billing ledger queries. */
export class Usage extends UsageResource {
  async overview(params: UsageOverviewParams = {}, options?: RequestOptions): Promise<UsageOverviewResult> {
    const { workspace_id } = params;
    const scoped = workspace_id == null ? options : { ...options, extraQuery: { workspace_id, ...options?.extraQuery } };
    try {
      return await super.overview(params, scoped);
    } catch (error) {
      if (!isMissingRoute(error)) throw error;
      throw new UsageOverviewUnavailableError(
        "This deployment does not provide the usage overview endpoint (GET /usage/v2/usage-overview/).",
        error.status,
        error.body,
        error.requestId,
      );
    }
  }

  private async getOptional(
    path: string,
    args: { query?: Record<string, unknown>; unwrap?: string | null; decode?: "json" | "text" } = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    try {
      return await this._t.raw("GET", path, args, options);
    } catch (error) {
      if (!isMissingRoute(error)) throw error;
      throw new UsageEndpointUnavailableError(
        `This deployment does not provide the requested billing/usage endpoint (GET ${path}).`,
        error.status,
        error.body,
        error.requestId,
      );
    }
  }

  /** Return daily or monthly usage time-series for a dimension. */
  async timeSeries(
    dimension: string,
    params: UsagePeriodParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const query = cleanQuery(
      {
        dimension: requireNonEmpty(dimension, "dimension"),
        period: params.period,
        period_end: params.periodEnd,
      },
      params.extraQuery,
    );
    return (await this.getOptional("/usage/v2/usage-time-series/", { query, unwrap: "result" }, options)) as Record<
      string,
      unknown
    >;
  }

  /** Return per-workspace usage breakdown for a dimension. */
  async workspaceBreakdown(
    dimension: string,
    params: UsagePeriodParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const query = cleanQuery(
      {
        dimension: requireNonEmpty(dimension, "dimension"),
        period: params.period,
        period_end: params.periodEnd,
      },
      params.extraQuery,
    );
    return (await this.getOptional(
      "/usage/v2/usage-workspace-breakdown/",
      { query, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }

  /** Return the current billing period cost breakdown for the organization. */
  async billingOverview(
    params: ExtraQueryParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return (await this.getOptional(
      "/usage/v2/billing-overview/",
      { query: params.extraQuery, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }

  /** Return available plans, add-ons, and current subscription details. */
  async plansAndAddons(
    params: ExtraQueryParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return (await this.getOptional(
      "/usage/v2/plans-and-addons/",
      { query: params.extraQuery, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }

  /** Return the public pricing catalog (plans, add-ons, credit policy). */
  async pricingCatalog(
    params: ExtraQueryParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return (await this.getOptional(
      "/usage/v2/pricing-catalog/",
      { query: params.extraQuery, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }

  /** Return effective plan limits, entitlements, and wallet status. */
  async effectiveLimits(
    params: ExtraQueryParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return (await this.getOptional(
      "/usage/v2/effective-limits/",
      { query: params.extraQuery, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }

  /** List configured usage budgets for the organization. */
  async budgets(
    params: ExtraQueryParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return (await this.getOptional(
      "/usage/v2/budgets/",
      { query: params.extraQuery, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }

  /** List organization invoices (read-only). */
  async invoices(
    params: ExtraQueryParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return (await this.getOptional(
      "/usage/v2/invoices/",
      { query: params.extraQuery, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }

  /** Fetch one invoice's details and line items. */
  async getInvoice(
    invoiceId: string,
    params: ExtraQueryParams = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return (await this._t.raw(
      "GET",
      `/usage/v2/invoices/${seg(invoiceId, "invoiceId")}/`,
      { query: params.extraQuery, unwrap: "result" },
      options,
    )) as Record<string, unknown>;
  }

  /** Return the organization's billing ledger balance, funding buckets, and gateway state. */
  async balance(params: ExtraQueryParams = {}, options?: RequestOptions): Promise<BillingBalance> {
    return (await this.getOptional(
      "/usage/ledger/v1/balance/",
      { query: params.extraQuery, unwrap: null },
      options,
    )) as BillingBalance;
  }

  /** Return grouped billing-ledger usage for a UTC period (JSON report or CSV text). */
  async ledgerUsage(
    params: LedgerUsageParams & { format: "csv" },
    options?: RequestOptions,
  ): Promise<string>;
  async ledgerUsage(
    params?: LedgerUsageParams & { format?: "json" },
    options?: RequestOptions,
  ): Promise<BillingUsageReport>;
  async ledgerUsage(
    params: LedgerUsageParams = {},
    options?: RequestOptions,
  ): Promise<BillingUsageReport | string> {
    const { query, decode } = buildLedgerUsageRequest(params);
    return (await this.getOptional(
      "/usage/ledger/v1/usage/",
      { query, unwrap: null, decode },
      options,
    )) as BillingUsageReport | string;
  }

  /** List organization billing-ledger entries (cursor-paginated JSON or CSV text). */
  async ledgerEntries(
    params: LedgerEntriesParams & { format: "csv" },
    options?: RequestOptions,
  ): Promise<string>;
  async ledgerEntries(
    params?: LedgerEntriesParams & { format?: "json" },
    options?: RequestOptions,
  ): Promise<BillingEntriesPage>;
  async ledgerEntries(
    params: LedgerEntriesParams = {},
    options?: RequestOptions,
  ): Promise<BillingEntriesPage | string> {
    const { query, decode } = buildEntriesRequest(params);
    return (await this.getOptional(
      "/usage/ledger/v1/entries/",
      { query, unwrap: null, decode },
      options,
    )) as BillingEntriesPage | string;
  }

  /** List billing-ledger invoices (cursor-paginated JSON, no payment-provider calls). */
  async ledgerInvoices(
    params: LedgerInvoicesParams = {},
    options?: RequestOptions,
  ): Promise<BillingInvoicesPage> {
    const query = cleanQuery(
      {
        cursor: params.cursor,
        limit: validateLimit(params.limit),
        kind: csvParam(params.kind),
      },
      params.extraQuery,
    );
    return (await this.getOptional(
      "/usage/ledger/v1/invoices/",
      { query, unwrap: null },
      options,
    )) as BillingInvoicesPage;
  }

  /** Return grouped billing-ledger usage scoped to one workspace (JSON or CSV). */
  async workspaceUsage(
    workspaceId: string,
    params: LedgerUsageParams & { format: "csv" },
    options?: RequestOptions,
  ): Promise<string>;
  async workspaceUsage(
    workspaceId: string,
    params?: LedgerUsageParams & { format?: "json" },
    options?: RequestOptions,
  ): Promise<BillingUsageReport>;
  async workspaceUsage(
    workspaceId: string,
    params: LedgerUsageParams = {},
    options?: RequestOptions,
  ): Promise<BillingUsageReport | string> {
    const { query, decode } = buildLedgerUsageRequest(params);
    return (await this._t.raw(
      "GET",
      `/usage/ledger/v1/workspaces/${seg(workspaceId, "workspaceId")}/usage/`,
      { query, unwrap: null, decode },
      options,
    )) as BillingUsageReport | string;
  }

  /** List billing-ledger entries scoped to one workspace (JSON or CSV). */
  async workspaceEntries(
    workspaceId: string,
    params: LedgerEntriesParams & { format: "csv" },
    options?: RequestOptions,
  ): Promise<string>;
  async workspaceEntries(
    workspaceId: string,
    params?: LedgerEntriesParams & { format?: "json" },
    options?: RequestOptions,
  ): Promise<BillingEntriesPage>;
  async workspaceEntries(
    workspaceId: string,
    params: LedgerEntriesParams = {},
    options?: RequestOptions,
  ): Promise<BillingEntriesPage | string> {
    const { query, decode } = buildEntriesRequest(params);
    return (await this._t.raw(
      "GET",
      `/usage/ledger/v1/workspaces/${seg(workspaceId, "workspaceId")}/entries/`,
      { query, unwrap: null, decode },
      options,
    )) as BillingEntriesPage | string;
  }
}
