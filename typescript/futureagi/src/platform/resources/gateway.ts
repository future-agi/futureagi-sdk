// Hand-written additions to `client.gateway`.
//
// Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
// regeneration. The generated methods live in `./base`.
//
// Exposes full Gateway management CRUD families backed by `/agentcc/`:
// - `client.gateway.providers` (`/agentcc/provider-credentials/`)
// - `client.gateway.apiKeys` / `client.gateway.keys` (`/agentcc/api-keys/`)
// - `client.gateway.mcp` / `client.gateway.mcpRegistry` (`/agentcc/mcp-registry/`, `/agentcc/mcp/`)
// - `client.gateway.connectors` (`/agentcc/connectors/`)
// - `client.gateway.accountPools` (`/agentcc/account-pools/`)

import { Resource } from "../resource";
import type { RequestOptions, Transport } from "../transport";
import { GatewayResource } from "./base";

function seg(value: string | number, label: string): string {
  const text = String(value).trim();
  if (!text) {
    throw new Error(`${label} is required`);
  }
  return encodeURIComponent(text);
}

function compact(
  values: Record<string, unknown>,
  extra?: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(values)) {
    if (v !== undefined) {
      out[k] = v;
    }
  }
  if (extra) {
    Object.assign(out, extra);
  }
  return out;
}

function cleanQuery(
  values: Record<string, unknown>,
  extra?: Record<string, unknown>,
): Record<string, unknown> | undefined {
  const out = compact(values, extra);
  return Object.keys(out).length > 0 ? out : undefined;
}

function boolQuery(value: boolean | string | undefined): string | undefined {
  if (value === undefined) return undefined;
  if (typeof value === "boolean") return value ? "true" : "false";
  return value;
}

export interface GatewayProviderListParams {
  providerName?: string;
  provider_name?: string;
  extraQuery?: Record<string, unknown>;
}

export interface GatewayProviderCreateParams {
  provider_name: string;
  credentials: Record<string, string>;
  display_name?: string;
  base_url?: string;
  api_format?: string;
  models_list?: string[];
  default_timeout_seconds?: number;
  max_concurrent?: number;
  conn_pool_size?: number;
  extra_config?: Record<string, unknown>;
  extraBody?: Record<string, unknown>;
}

export interface GatewayProviderUpdateParams {
  display_name?: string;
  credentials?: Record<string, string>;
  base_url?: string;
  api_format?: string;
  models_list?: string[];
  default_timeout_seconds?: number;
  max_concurrent?: number;
  conn_pool_size?: number;
  extra_config?: Record<string, unknown>;
  is_active?: boolean;
  replace?: boolean;
  extraBody?: Record<string, unknown>;
}

export interface GatewayProviderRotateParams {
  credentials: Record<string, string>;
  replace_credentials?: boolean;
}

export interface GatewayProviderFetchModelsParams {
  provider_name?: string;
  base_url?: string;
  api_format?: string;
  api_key?: string;
  saved_models_only?: boolean;
  extraBody?: Record<string, unknown>;
}

export interface GatewayAPIKeyCreateParams {
  name: string;
  owner?: string;
  project_id?: string | null;
  allowed_models?: string[];
  allowed_providers?: string[];
  metadata?: Record<string, unknown>;
  expires_at?: string | null;
  log_content?: "full" | "metadata" | "none" | string;
  rotates_key_id?: string;
  revoke_rotated_key?: boolean;
  extraBody?: Record<string, unknown>;
}

export interface GatewayAPIKeyUpdateParams {
  name?: string;
  owner?: string;
  allowed_models?: string[];
  allowed_providers?: string[];
  metadata?: Record<string, unknown>;
  expires_at?: string | null;
  log_content?: "full" | "metadata" | "none" | string;
  extraBody?: Record<string, unknown>;
}

export interface GatewayMCPListParams {
  page?: number;
  limit?: number;
  extraQuery?: Record<string, unknown>;
}

export interface GatewayMCPCreateParams {
  name: string;
  version: string;
  description?: string;
  remote_url?: string;
  transport?: "streamable-http" | "sse" | string;
  review_status?: "approved" | "pending" | "rejected" | string;
  extraBody?: Record<string, unknown>;
}

export interface GatewayMCPUpdateParams {
  name?: string;
  version?: string;
  description?: string;
  remote_url?: string;
  transport?: "streamable-http" | "sse" | string;
  review_status?: "approved" | "pending" | "rejected" | string;
  extraBody?: Record<string, unknown>;
}

export interface GatewayMCPCredentialListParams {
  server_id?: string;
  page?: number;
  limit?: number;
  extraQuery?: Record<string, unknown>;
}

export interface GatewayMCPCredentialCreateParams {
  server_id: string;
  kind: string;
  value: string;
  header_name?: string;
  in?: string;
  placement?: string;
  name?: string;
  extraBody?: Record<string, unknown>;
}

export interface GatewayMCPCredentialRotateParams {
  value: string;
  header_name?: string;
  in?: string;
  placement?: string;
  name?: string;
  extraBody?: Record<string, unknown>;
}

export interface GatewayConnectorListParams {
  category?: string;
  q?: string;
  kind?: string;
  tier?: string;
  connected?: boolean | "true" | "false";
  page?: number;
  limit?: number;
  extraQuery?: Record<string, unknown>;
}

export interface GatewayConnectorAddParams {
  provider?: string;
  mode?: string;
  url_variables?: Record<string, string>;
  part_values?: Record<string, string>;
  credential?: { value?: string; parts?: Record<string, string> };
  extraBody?: Record<string, unknown>;
}

export interface GatewayConnectorReplaceCredentialParams {
  credential: { value?: string; parts?: Record<string, string> };
  part_values?: Record<string, string>;
  extraBody?: Record<string, unknown>;
}

export interface GatewayAccountPoolListParams {
  scope?: string;
  provider?: string;
  status?: string;
  extraQuery?: Record<string, unknown>;
}

/** `client.gateway.providers` — Gateway BYOK provider credentials (`/agentcc/provider-credentials/`). */
export class GatewayProviders extends Resource {
  list(params: GatewayProviderListParams = {}, options?: RequestOptions): Promise<unknown> {
    const providerName = params.provider_name ?? params.providerName;
    return this._t.raw(
      "GET",
      "/agentcc/provider-credentials/",
      { query: cleanQuery({ provider_name: providerName }, params.extraQuery) },
      options,
    );
  }

  get(credentialId: string, options?: RequestOptions): Promise<unknown> {
    const cid = seg(credentialId, "credentialId");
    return this._t.raw("GET", `/agentcc/provider-credentials/${cid}/`, {}, options);
  }

  create(params: GatewayProviderCreateParams, options?: RequestOptions): Promise<unknown> {
    const { extraBody, ...rest } = params;
    return this._t.raw(
      "POST",
      "/agentcc/provider-credentials/",
      { body: compact(rest, extraBody) },
      options,
    );
  }

  update(
    credentialId: string,
    params: GatewayProviderUpdateParams,
    options?: RequestOptions,
  ): Promise<unknown> {
    const cid = seg(credentialId, "credentialId");
    const { replace, extraBody, ...rest } = params;
    const method = replace ? "PUT" : "PATCH";
    return this._t.raw(
      method,
      `/agentcc/provider-credentials/${cid}/`,
      { body: compact(rest, extraBody) },
      options,
    );
  }

  delete(credentialId: string, options?: RequestOptions): Promise<unknown> {
    const cid = seg(credentialId, "credentialId");
    return this._t.raw("DELETE", `/agentcc/provider-credentials/${cid}/`, {}, options);
  }

  rotate(
    credentialId: string,
    params: GatewayProviderRotateParams,
    options?: RequestOptions,
  ): Promise<unknown> {
    const cid = seg(credentialId, "credentialId");
    return this._t.raw(
      "POST",
      `/agentcc/provider-credentials/${cid}/rotate/`,
      {
        body: {
          credentials: params.credentials,
          replace_credentials: Boolean(params.replace_credentials),
        },
      },
      options,
    );
  }

  test(credentialId: string, options?: RequestOptions): Promise<unknown> {
    const cid = seg(credentialId, "credentialId");
    return this._t.raw("POST", `/agentcc/provider-credentials/${cid}/test/`, { body: {} }, options);
  }

  fetchModels(
    params: GatewayProviderFetchModelsParams = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    const { extraBody, ...rest } = params;
    return this._t.raw(
      "POST",
      "/agentcc/provider-credentials/fetch_models/",
      { body: compact(rest, extraBody) },
      options,
    );
  }
}

/** `client.gateway.apiKeys` — Gateway API keys (`/agentcc/api-keys/`). */
export class GatewayAPIKeys extends Resource {
  list(params: { extraQuery?: Record<string, unknown> } = {}, options?: RequestOptions): Promise<unknown> {
    return this._t.raw("GET", "/agentcc/api-keys/", { query: cleanQuery({}, params.extraQuery) }, options);
  }

  get(keyId: string, options?: RequestOptions): Promise<unknown> {
    const kid = seg(keyId, "keyId");
    return this._t.raw("GET", `/agentcc/api-keys/${kid}/`, {}, options);
  }

  create(params: GatewayAPIKeyCreateParams, options?: RequestOptions): Promise<unknown> {
    const { extraBody, ...rest } = params;
    return this._t.raw("POST", "/agentcc/api-keys/", { body: compact(rest, extraBody) }, options);
  }

  update(
    keyId: string,
    params: GatewayAPIKeyUpdateParams,
    options?: RequestOptions,
  ): Promise<unknown> {
    const kid = seg(keyId, "keyId");
    const { extraBody, ...rest } = params;
    return this._t.raw("PATCH", `/agentcc/api-keys/${kid}/`, { body: compact(rest, extraBody) }, options);
  }

  delete(keyId: string, options?: RequestOptions): Promise<unknown> {
    const kid = seg(keyId, "keyId");
    return this._t.raw("DELETE", `/agentcc/api-keys/${kid}/`, {}, options);
  }

  revoke(keyId: string, options?: RequestOptions): Promise<unknown> {
    const kid = seg(keyId, "keyId");
    return this._t.raw("POST", `/agentcc/api-keys/${kid}/revoke/`, { body: {} }, options);
  }

  sync(options?: RequestOptions): Promise<unknown> {
    return this._t.raw("POST", "/agentcc/api-keys/sync/", { body: {} }, options);
  }
}

/** `client.gateway.mcp` — Gateway MCP registry, vault credentials, probe & connections. */
export class GatewayMCP extends Resource {
  list(params: GatewayMCPListParams = {}, options?: RequestOptions): Promise<unknown> {
    return this._t.raw(
      "GET",
      "/agentcc/mcp-registry/",
      {
        query: cleanQuery({ page: params.page, limit: params.limit }, params.extraQuery),
        unwrap: null,
      },
      options,
    );
  }

  get(entryId: number | string, options?: RequestOptions): Promise<unknown> {
    const eid = seg(entryId, "entryId");
    return this._t.raw("GET", `/agentcc/mcp-registry/${eid}/`, {}, options);
  }

  create(params: GatewayMCPCreateParams, options?: RequestOptions): Promise<unknown> {
    const { extraBody, ...rest } = params;
    return this._t.raw("POST", "/agentcc/mcp-registry/", { body: compact(rest, extraBody) }, options);
  }

  update(
    entryId: number | string,
    params: GatewayMCPUpdateParams,
    options?: RequestOptions,
  ): Promise<unknown> {
    const eid = seg(entryId, "entryId");
    const { extraBody, ...rest } = params;
    return this._t.raw("PATCH", `/agentcc/mcp-registry/${eid}/`, { body: compact(rest, extraBody) }, options);
  }

  delete(entryId: number | string, options?: RequestOptions): Promise<unknown> {
    const eid = seg(entryId, "entryId");
    return this._t.raw("DELETE", `/agentcc/mcp-registry/${eid}/`, {}, options);
  }

  listCredentials(
    params: GatewayMCPCredentialListParams = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    return this._t.raw(
      "GET",
      "/agentcc/mcp/credentials/",
      {
        query: cleanQuery(
          { server_id: params.server_id, page: params.page, limit: params.limit },
          params.extraQuery,
        ),
        unwrap: null,
      },
      options,
    );
  }

  getCredential(credentialId: string, options?: RequestOptions): Promise<unknown> {
    const cid = seg(credentialId, "credentialId");
    return this._t.raw("GET", `/agentcc/mcp/credentials/${cid}/`, {}, options);
  }

  createCredential(
    params: GatewayMCPCredentialCreateParams,
    options?: RequestOptions,
  ): Promise<unknown> {
    const { extraBody, placement, ...rest } = params;
    const body = compact({ ...rest, in: params.in ?? placement }, extraBody);
    return this._t.raw("POST", "/agentcc/mcp/credentials/", { body }, options);
  }

  rotateCredential(
    credentialId: string,
    params: GatewayMCPCredentialRotateParams,
    options?: RequestOptions,
  ): Promise<unknown> {
    const cid = seg(credentialId, "credentialId");
    const { extraBody, placement, ...rest } = params;
    const body = compact({ ...rest, in: params.in ?? placement }, extraBody);
    return this._t.raw("POST", `/agentcc/mcp/credentials/${cid}/rotate/`, { body }, options);
  }

  deleteCredential(credentialId: string, options?: RequestOptions): Promise<unknown> {
    const cid = seg(credentialId, "credentialId");
    return this._t.raw("DELETE", `/agentcc/mcp/credentials/${cid}/`, {}, options);
  }

  useManaged(serverId: string, options?: RequestOptions): Promise<unknown> {
    const sid = seg(serverId, "serverId");
    return this._t.raw("POST", `/agentcc/mcp/credentials/${sid}/use-managed/`, { body: {} }, options);
  }

  probe(body: Record<string, unknown>, options?: RequestOptions): Promise<unknown> {
    return this._t.raw("POST", "/agentcc/mcp/probe/", { body }, options);
  }

  listConnections(
    params: { extraQuery?: Record<string, unknown> } = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    return this._t.raw("GET", "/agentcc/mcp/connect/", { query: cleanQuery({}, params.extraQuery) }, options);
  }

  disconnect(serverId: string, options?: RequestOptions): Promise<unknown> {
    const sid = seg(serverId, "serverId");
    return this._t.raw("DELETE", `/agentcc/mcp/connect/${sid}/`, {}, options);
  }
}

/** `client.gateway.connectors` — Gateway connector catalog & app connections (`/agentcc/connectors/`). */
export class GatewayConnectors extends Resource {
  list(params: GatewayConnectorListParams = {}, options?: RequestOptions): Promise<unknown> {
    return this._t.raw(
      "GET",
      "/agentcc/connectors/catalog/",
      {
        query: cleanQuery(
          {
            category: params.category,
            q: params.q,
            kind: params.kind,
            tier: params.tier,
            connected: boolQuery(params.connected),
            page: params.page,
            limit: params.limit,
          },
          params.extraQuery,
        ),
        unwrap: null,
      },
      options,
    );
  }

  get(appId: string, options?: RequestOptions): Promise<unknown> {
    const aid = seg(appId, "appId");
    return this._t.raw("GET", `/agentcc/connectors/catalog/${aid}/`, {}, options);
  }

  add(
    appId: string,
    params: GatewayConnectorAddParams = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    const aid = seg(appId, "appId");
    const { extraBody, ...rest } = params;
    return this._t.raw(
      "POST",
      `/agentcc/connectors/apps/${aid}/add/`,
      { body: compact(rest, extraBody) },
      options,
    );
  }

  replaceCredential(
    appId: string,
    params: GatewayConnectorReplaceCredentialParams,
    options?: RequestOptions,
  ): Promise<unknown> {
    const aid = seg(appId, "appId");
    const { extraBody, ...rest } = params;
    return this._t.raw(
      "PUT",
      `/agentcc/connectors/apps/${aid}/add/`,
      { body: compact(rest, extraBody) },
      options,
    );
  }

  remove(appId: string, options?: RequestOptions): Promise<unknown> {
    const aid = seg(appId, "appId");
    return this._t.raw("DELETE", `/agentcc/connectors/apps/${aid}/add/`, {}, options);
  }

  delete(appId: string, options?: RequestOptions): Promise<unknown> {
    return this.remove(appId, options);
  }

  updatePartValues(
    appId: string,
    partValues: Record<string, string>,
    options?: RequestOptions,
  ): Promise<unknown> {
    const aid = seg(appId, "appId");
    return this._t.raw(
      "PUT",
      `/agentcc/connectors/apps/${aid}/part-values/`,
      { body: { part_values: partValues } },
      options,
    );
  }

  updateConnectionScope(
    appId: string,
    body: Record<string, unknown>,
    options?: RequestOptions,
  ): Promise<unknown> {
    const aid = seg(appId, "appId");
    return this._t.raw("PATCH", `/agentcc/connectors/apps/${aid}/connection/`, { body }, options);
  }

  router(
    params: { extraQuery?: Record<string, unknown> } = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    return this._t.raw("GET", "/agentcc/connectors/router/", { query: cleanQuery({}, params.extraQuery) }, options);
  }

  paritySummary(options?: RequestOptions): Promise<unknown> {
    return this._t.raw("GET", "/agentcc/connectors/parity-summary/", {}, options);
  }

  listVirtualBundles(options?: RequestOptions): Promise<unknown> {
    return this._t.raw("GET", "/agentcc/connectors/virtual-bundles/", {}, options);
  }

  createVirtualBundle(body: Record<string, unknown>, options?: RequestOptions): Promise<unknown> {
    return this._t.raw("POST", "/agentcc/connectors/virtual-bundles/", { body }, options);
  }
}

/** `client.gateway.accountPools` — Connected Accounts pools (`/agentcc/account-pools/`). */
export class GatewayAccountPools extends Resource {
  list(params: GatewayAccountPoolListParams = {}, options?: RequestOptions): Promise<unknown> {
    return this._t.raw(
      "GET",
      "/agentcc/account-pools/",
      {
        query: cleanQuery(
          { scope: params.scope, provider: params.provider, status: params.status },
          params.extraQuery,
        ),
        unwrap: null,
      },
      options,
    );
  }

  create(body: Record<string, unknown>, options?: RequestOptions): Promise<unknown> {
    return this._t.raw("POST", "/agentcc/account-pools/", { body, unwrap: null }, options);
  }

  update(
    accountId: string,
    body: Record<string, unknown>,
    options?: RequestOptions,
  ): Promise<unknown> {
    const aid = seg(accountId, "accountId");
    return this._t.raw("PATCH", `/agentcc/account-pools/${aid}/`, { body, unwrap: null }, options);
  }

  delete(accountId: string, options?: RequestOptions): Promise<unknown> {
    const aid = seg(accountId, "accountId");
    return this._t.raw("DELETE", `/agentcc/account-pools/${aid}/`, { unwrap: null }, options);
  }

  health(options?: RequestOptions): Promise<unknown> {
    return this._t.raw("GET", "/agentcc/account-pools/health/", { unwrap: null }, options);
  }

  getPolicy(options?: RequestOptions): Promise<unknown> {
    return this._t.raw("GET", "/agentcc/account-pools/policy/", { unwrap: null }, options);
  }

  updatePolicy(body: Record<string, unknown>, options?: RequestOptions): Promise<unknown> {
    return this._t.raw("POST", "/agentcc/account-pools/policy/", { body, unwrap: null }, options);
  }

  test(body: Record<string, unknown>, options?: RequestOptions): Promise<unknown> {
    return this._t.raw("POST", "/agentcc/account-pools/test/", { body, unwrap: null }, options);
  }

  models(options?: RequestOptions): Promise<unknown> {
    return this._t.raw("GET", "/agentcc/account-pools/models/", { unwrap: null }, options);
  }

  refreshModels(options?: RequestOptions): Promise<unknown> {
    return this._t.raw("POST", "/agentcc/account-pools/models/refresh/", { body: {}, unwrap: null }, options);
  }

  analytics(
    params: { extraQuery?: Record<string, unknown> } = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    return this._t.raw(
      "GET",
      "/agentcc/account-pools/analytics/",
      { query: cleanQuery({}, params.extraQuery), unwrap: null },
      options,
    );
  }

  refreshOAuth(
    accountId: string,
    body: Record<string, unknown> = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    const aid = seg(accountId, "accountId");
    return this._t.raw(
      "POST",
      `/agentcc/account-pools/${aid}/oauth/refresh/`,
      { body, unwrap: null },
      options,
    );
  }
}

/** `client.gateway`: generated gateway methods plus provider, key, MCP, connector, and account pool CRUD. */
export class Gateway extends GatewayResource {
  providers: GatewayProviders;
  apiKeys: GatewayAPIKeys;
  mcp: GatewayMCP;
  connectors: GatewayConnectors;
  accountPools: GatewayAccountPools;

  constructor(transport: Transport) {
    super(transport);
    this.providers = new GatewayProviders(transport);
    this.apiKeys = new GatewayAPIKeys(transport);
    this.mcp = new GatewayMCP(transport);
    this.connectors = new GatewayConnectors(transport);
    this.accountPools = new GatewayAccountPools(transport);
  }

  /** Alias for `client.gateway.apiKeys`. */
  get keys(): GatewayAPIKeys {
    return this.apiKeys;
  }

  /** Alias for `client.gateway.mcp`. */
  get mcpRegistry(): GatewayMCP {
    return this.mcp;
  }
}
