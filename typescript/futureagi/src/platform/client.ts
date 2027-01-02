// `Client`: one config, every resource hangs off it.
//
// Extending the client
//   - Add methods to a resource in `./resources/<name>.ts` (hand-written, never regenerated).
//   - Swap or add a resource class: `new Client({ resources: { datasets: MyDatasets } })`.
//   - Call an endpoint the catalog lacks: `client.request("GET", "/some/path/", { query })`.
//   - Per call: `client.datasets.get(id, { timeout: 5000, headers: { ... } })`.

import { API_KEY_ENVVAR_NAME, SECRET_KEY_ENVVAR_NAME, get_base_url } from "../utils/constants";
import { markRuntimeFetch } from "../utils/plain-http";
import { createResources, ResourceClasses, Resources } from "./resources";
import { Insights } from "./resources/insights";
import { Auth, FetchLike, Operation, RequestArgs, RequestOptions, ResolvedConfig, Transport } from "./transport";

/** Explicit auth is exclusive; legacy top-level pairs keep their environment defaults. */
export type ClientConfig = ClientOptions & (
  | { auth: Auth; apiKey?: never; secretKey?: never }
  | { auth?: never; apiKey?: string; secretKey?: string }
);

export interface ClientOptions {
  /** Defaults to FI_BASE_URL, then https://api.futureagi.com. */
  baseUrl?: string;
  /** Defaults to FI_WORKSPACE_ID. */
  workspaceId?: string;
  /** Per-request timeout in milliseconds (default 60 000). */
  timeout?: number;
  /** Retries for 429, timeouts and 5xx on calls that are safe to repeat (default 2). A POST or PATCH answered 429 is
   * retried only by generated methods whose Idempotency-Key the server deduplicates, never for a caller's own key. */
  maxRetries?: number;
  /** Sent with every request. */
  defaultHeaders?: Record<string, string>;
  /** Validate responses from generated operations with a strict wire contract. Default: false. */
  strictResponses?: boolean;
  /** Send keyed requests over plain http to hosts that are not loopback (also FI_ALLOW_INSECURE_HTTP=1). */
  allowInsecureHttp?: boolean;
  /** Replace the global `fetch` (tests, proxies, custom agents). */
  fetch?: FetchLike;
  /** Replace or add resource classes: `{ datasets: MyDatasets }`. */
  resources?: Partial<ResourceClasses>;
}

function resolveConfig(config: ClientConfig): ResolvedConfig {
  const env = typeof process !== "undefined" ? process.env : {};
  if (config.auth !== undefined && (config.apiKey !== undefined || config.secretKey !== undefined)) {
    throw new Error("auth cannot be combined with apiKey or secretKey");
  }
  const apiKey = config.auth !== undefined ? undefined : config.apiKey ?? env[API_KEY_ENVVAR_NAME];
  const secretKey = config.auth !== undefined ? undefined : config.secretKey ?? env[SECRET_KEY_ENVVAR_NAME];
  if (config.auth === undefined && (!apiKey || !secretKey)) {
    throw new Error(`pass apiKey and secretKey, or set ${API_KEY_ENVVAR_NAME} and ${SECRET_KEY_ENVVAR_NAME}`);
  }
  if (config.maxRetries !== undefined && config.maxRetries < 0) {
    throw new Error("maxRetries must be >= 0");
  }
  const fetchImpl = config.fetch ?? (typeof fetch === "function" ? fetch : undefined);
  if (!fetchImpl) {
    throw new Error("no global fetch: pass `fetch` in the client config (Node >= 18 has one)");
  }
  const resolved: ResolvedConfig = {
    apiKey,
    secretKey,
    auth: config.auth,
    baseUrl: (config.baseUrl ?? get_base_url()).replace(/\/+$/, ""),
    workspaceId: config.auth?.type === "context" ? config.workspaceId : config.workspaceId ?? env.FI_WORKSPACE_ID,
    timeout: config.timeout ?? 60_000,
    maxRetries: config.maxRetries ?? 2,
    defaultHeaders: config.defaultHeaders,
    strictResponses: config.strictResponses ?? false,
    allowInsecureHttp: config.allowInsecureHttp,
    fetch: fetchImpl,
  };
  // Without a fetch from the caller, keyed plain-http requests that are sent go straight to their host (see transport).
  return config.fetch === undefined ? markRuntimeFetch(resolved) : resolved;
}

/**
 * Future AGI platform client.
 *
 *     import { Client } from "@future-agi/sdk";
 *     const client = new Client();            // FI_API_KEY / FI_SECRET_KEY / FI_BASE_URL
 *     for await (const ds of client.datasets.list()) console.log(ds.name);
 */
export class Client {
  /** The HTTP layer, for hand-written resource methods and tests. */
  readonly transport: Transport;
  /** Read-only Insights resource for saved configs, runs, and analysed units. */
  readonly insights: Insights;

  constructor(config: ClientConfig = {}) {
    this.transport = new Transport(resolveConfig(config));
    this.insights = new Insights(this.transport);
    Object.assign(this, createResources(this.transport, config.resources));
  }

  /**
   * Call any endpoint under the base URL with the client's auth, retries and errors, for
   * endpoints the catalog does not describe yet. Resolves to the decoded JSON with the
   * `unwrap` key (the backend's `{status, result}` envelope) removed when present, or the whole body
   * as sent with `unwrap: null`.
   */
  request(method: string, path: string, args: RequestArgs & { unwrap?: string | null; multipart?: boolean; decode?: Operation["decode"] } = {}, options?: RequestOptions): Promise<unknown> {
    return this.transport.raw(method, path, args, options);
  }

  /** The settings, with `[REDACTED]` for the credentials and for the values of the default headers. */
  toJSON(): Record<string, unknown> {
    return this.transport.toJSON().config as Record<string, unknown>;
  }

  [Symbol.for("nodejs.util.inspect.custom")](): string {
    const { baseUrl, workspaceId, timeout, maxRetries } = this.toJSON();
    return `Client(baseUrl=${JSON.stringify(baseUrl)}, workspaceId=${JSON.stringify(workspaceId)}, timeout=${timeout}, maxRetries=${maxRetries})`;
  }
}

// The generated resources (`client.datasets`, ...) are declared through interface merging, so
// `client.ts` never changes when the catalog does.
// eslint-disable-next-line @typescript-eslint/no-empty-interface
export interface Client extends Resources {}
