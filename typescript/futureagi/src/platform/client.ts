// `Client`: one config, every resource hangs off it.
//
// Extending the client
//   - Add methods to a resource in `./resources/<name>.ts` (hand-written, never regenerated).
//   - Swap or add a resource class: `new Client({ resources: { datasets: MyDatasets } })`.
//   - Call an endpoint the catalog lacks: `client.request("GET", "/some/path/", { query })`.
//   - Per call: `client.datasets.get(id, { timeout: 5000, headers: { ... } })`.

import { API_KEY_ENVVAR_NAME, SECRET_KEY_ENVVAR_NAME, get_base_url } from "../utils/constants";
import { MissingAuthError } from "../utils/errors";
import { createResources, ResourceClasses, Resources } from "./resources";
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
  /** Retries for 429 on every call and for timeouts/5xx on calls that are safe to repeat (default 2). */
  maxRetries?: number;
  /** Allow API keys over http:// to a host that is not loopback (not set by the environment; not for a Future AGI host or a request an HTTP(S) proxy routes). */
  allowInsecureHttp?: boolean;
  /** Sent with every request. */
  defaultHeaders?: Record<string, string>;
  /** Validate responses from generated operations with a strict wire contract. Default: false. */
  strictResponses?: boolean;
  /** Replace the global `fetch` (tests, proxies, custom agents). Keys go through it only with `customFetchReceivesKeys: true`;
   * a `globalThis.fetch` other than the runtime's own at the time the SDK loaded counts as a fetch of your own. */
  fetch?: FetchLike;
  /**
   * Send API keys through `fetch`: you own the transport, so the proxy rules do not apply to that fetch; the destination
   * rules do (plain HTTP to a host that is not loopback needs `allowInsecureHttp`, a Future AGI host is refused over
   * HTTP, and the URL-shape refusals). Without it a call through a supplied `fetch` is refused with code
   * `custom_fetch_not_opted_in`: a ProxyAgent inside an opaque fetch cannot be inspected.
   */
  customFetchReceivesKeys?: boolean;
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
    const missing = [
      ...(apiKey ? [] : [`${API_KEY_ENVVAR_NAME} (apiKey)`]),
      ...(secretKey ? [] : [`${SECRET_KEY_ENVVAR_NAME} (secretKey)`]),
    ];
    throw new MissingAuthError(apiKey, secretKey, undefined,
      `pass apiKey and secretKey, or set ${API_KEY_ENVVAR_NAME} and ${SECRET_KEY_ENVVAR_NAME}. Missing: ${missing.join(" and ")}.`);
  }
  if (config.maxRetries !== undefined && config.maxRetries < 0) {
    throw new Error("maxRetries must be >= 0");
  }
  // `globalThis.fetch` is read once here: the value checked is the value kept.
  const global = config.fetch === undefined ? globalThis.fetch : undefined;
  const fetchImpl = config.fetch ?? (typeof global === "function" ? global : undefined);
  if (!fetchImpl) {
    throw new Error("no global fetch: pass `fetch` in the client config (Node >= 18 has one)");
  }
  return {
    apiKey,
    secretKey,
    auth: config.auth,
    baseUrl: (config.baseUrl ?? get_base_url()).replace(/\/+$/, ""),
    workspaceId: config.auth?.type === "context" ? config.workspaceId : config.workspaceId ?? env.FI_WORKSPACE_ID,
    timeout: config.timeout ?? 60_000,
    maxRetries: config.maxRetries ?? 2,
    allowInsecureHttp: config.allowInsecureHttp,
    defaultHeaders: config.defaultHeaders,
    strictResponses: config.strictResponses ?? false,
    fetch: fetchImpl,
    customFetchReceivesKeys: config.customFetchReceivesKeys === true,
  };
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

  constructor(config: ClientConfig = {}) {
    this.transport = new Transport(resolveConfig(config));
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
}

// The generated resources (`client.datasets`, ...) are declared through interface merging, so
// `client.ts` never changes when the catalog does.
// eslint-disable-next-line @typescript-eslint/no-empty-interface
export interface Client extends Resources {}
