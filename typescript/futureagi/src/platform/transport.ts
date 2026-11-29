// The one HTTP layer every resource uses: auth, retries, envelope unwrap, errors.
// Mirrors the Python `fi/platform/_transport.py`; the same catalog drives both.

import { headerRecord, normalizeHeaders } from "../_core/key-headers";
import { isProxyAuthorization } from "../_core/proxy-authorization";
import { checkHttpSecurity, customFetchRefusal, plainHttpRouting, writtenUrl } from "../_core/http-security";
import { loopbackInit } from "../_core/loopback";
import { maskedPlainText } from "../_core/mask";
import { isRuntimeFetch, setRuntimeFetch } from "../_core/runtime-fetch";
import { APIConnectionError, APIError, errorFromResponse, isRecord } from "./errors";
import { getPath, Pager, Pagination } from "./pagination";
import { SDK_VERSION } from "../telemetry/version";

/** What generated code passes in for each call (emitted from the catalog). */
export interface Operation {
  id: string;
  method: string;
  path: string;
  unwrap: string | null;
  pagination: Pagination | null;
  /** Body fields go as form data, file params as uploads. */
  multipart?: boolean;
  /** JSON (default), text, auto (JSON when indicated), or bytes (lossless downloads). */
  decode?: "json" | "text" | "auto" | "bytes";
  /** The contract leaves the `{status, result}` envelope out of many responses, so by default one is removed
   * whenever present even when `unwrap` names no key. `client.request(..., { unwrap: null })` turns that off. */
  autoUnwrap?: boolean;
  /** Generated only for operations that opt in to schema validation. */
  wireModel?: string;
}

/** A file parameter: a path (Node only), raw bytes, a Blob, or an explicit name + content. */
export type FileInput = string | Uint8Array | Blob | { name: string; data: Uint8Array | Blob | string };

/** Any JSON value, for the request fields the backend accepts as such (`x-json-value` in the contract):
 * a string or number is as valid there as an object. */
export type JsonValue = string | number | boolean | null | JsonValue[] | { [key: string]: JsonValue };

/** Explicit credentials never fall back to environment keys. Purpose/grants are server-enforced. */
export type Auth =
  | { type: "api_key"; apiKey: string; secretKey: string; credential?: never }
  | { type: "context"; credential: string; apiKey?: never; secretKey?: never };

const AUTH_HEADERS = new Set(["authorization", "x-api-key", "x-secret-key", "proxy-authorization", "cookie"]);

/** The headers whose values `sentCredentials` reads. */
const SENT_KEY_HEADERS = new Set(["authorization", "x-api-key", "x-secret-key"]);
/** A sent value shorter than this is not looked for in server text: a short value would match ordinary words. */
const MIN_SENT_CREDENTIAL = 8;

/**
 * The credential values a request's headers carried, which may differ from the configured ones: each `X-Api-Key`,
 * `X-Secret-Key` and `Authorization` value (the token after a scheme word such as `Bearer`), when it is at least
 * `MIN_SENT_CREDENTIAL` characters long.
 */
function sentCredentials(headers: Record<string, string>): string[] {
  return Object.entries(headers)
    .filter(([name]) => SENT_KEY_HEADERS.has(name.toLowerCase()))
    .map(([, value]) => {
      const text = String(value).trim();
      return /^[A-Za-z][A-Za-z0-9-]*\s+(\S.*)$/u.exec(text)?.[1] ?? text;
    })
    .filter((value) => value.length >= MIN_SENT_CREDENTIAL);
}
const OPERATION_HEADERS = new Set(["idempotency-key", "x-context-resolution"]);

function headerToken(value: unknown, name: string): asserts value is string {
  if (typeof value !== "string" || !/^[\x21-\x7e]+$/.test(value)) {
    throw new Error(`${name} must be a nonempty ASCII token without whitespace`);
  }
}

export function validateAuth(auth: Auth): void {
  if (!auth || (auth.type !== "api_key" && auth.type !== "context")) {
    throw new Error("auth must have type api_key or context");
  }
  if (auth.type === "context") {
    if (auth.apiKey !== undefined || auth.secretKey !== undefined) throw new Error("Context auth cannot include API keys");
    headerToken(auth.credential, "credential");
  } else {
    if (auth.credential !== undefined) throw new Error("API key auth cannot include a Context credential");
    headerToken(auth.apiKey, "apiKey");
    headerToken(auth.secretKey, "secretKey");
  }
}

/** Per-call overrides, accepted by every generated method as its last argument. */
export interface RequestOptions {
  /** Credential-bound immutable lease; never silently renewed by resolving a moving label. */
  resolutionId?: string;
  /** Caller-owned operation identity, unchanged on retries. */
  idempotencyKey?: string;
  /** Added to (and overriding) the client's headers. */
  headers?: Record<string, string>;
  /** Milliseconds. */
  timeout?: number;
  maxRetries?: number;
  /** Validate a generated strict-wire response and retain its declared type. Cannot disable client strict mode. */
  strictResponse?: true;
  /** Query fields the contract does not describe yet. */
  extraQuery?: Record<string, unknown>;
  /** Body fields the contract does not describe yet (JSON and form bodies). */
  extraBody?: Record<string, unknown>;
}

/**
 * The call's options with an `Idempotency-Key` header: the key given, else one already in the headers, else a new
 * one. Set once per call, so every retry of it sends the same key.
 */
export function withIdempotencyKey(options: RequestOptions | undefined, key: string | undefined): RequestOptions {
  const headers: Record<string, string> = {};
  let given: string | undefined;
  for (const [name, value] of Object.entries(options?.headers ?? {})) {
    if (name.toLowerCase() === "idempotency-key") given = value;
    else headers[name] = value;
  }
  headers["Idempotency-Key"] = key || given || newKey();
  return { ...options, headers };
}

// A random v4 UUID. Web Crypto where the runtime has it (browsers, Node 19+); on Node 18, where it is not global,
// Math.random, which is enough for a key that only has to differ between calls. No top-level Node import, so the
// client still loads in a browser.
function newKey(): string {
  const webCrypto = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto;
  if (webCrypto?.randomUUID) return webCrypto.randomUUID();
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
  });
}

export interface RequestArgs {
  path?: Record<string, string | number>;
  query?: Record<string, unknown>;
  body?: unknown;
  files?: Record<string, FileInput | FileInput[] | undefined>;
}

export type FetchLike = (url: string, init: RequestInit) => Promise<Response>;

export interface ResolvedConfig {
  apiKey?: string;
  secretKey?: string;
  auth?: Auth;
  baseUrl: string;
  workspaceId?: string;
  /** Milliseconds. */
  timeout: number;
  maxRetries: number;
  /** Allow API keys over http:// to a host that is not loopback; the environment does not set it; it does not apply to a Future AGI host or when HTTP_PROXY or ALL_PROXY routes the request. */
  allowInsecureHttp?: boolean;
  defaultHeaders?: Record<string, string>;
  strictResponses?: boolean;
  fetch: FetchLike;
  /** Keys go through a supplied `fetch` only with this set. */
  customFetchReceivesKeys?: boolean;
}

/** The runtime's own `fetch` is the one captured when the SDK loaded (`_core/runtime-fetch.ts`, shared by every
 * sender). A `fetch` that is any other function, a replacement somebody installed on `globalThis` included, is a
 * transport the SDK cannot inspect. `setRuntimeFetch` is the test seam of that rule. */
export { setRuntimeFetch };

// 429 means the server did not process the request, so any method may retry it. A
// timeout, a 5xx or a dropped connection may have happened after a write was applied,
// so those are retried only for methods that are safe to repeat.
const RETRY_ANY_METHOD = new Set([429]);
const RETRY_IDEMPOTENT = new Set([408, 500, 502, 503, 504]);
const IDEMPOTENT_METHODS = new Set(["GET", "HEAD", "OPTIONS", "PUT", "DELETE"]);

/** Later layers replace earlier ones whatever the letter case: `x-workspace-id` set per call replaces the
 * client's `X-Workspace-Id` instead of being sent next to it (header names are case-insensitive, and a
 * server given both may combine or reject them). */
function mergeHeaders(...layers: Record<string, string>[]): Record<string, string> {
  const byName = new Map<string, [string, string]>();
  for (const layer of layers) {
    for (const [key, value] of Object.entries(layer)) {
      byName.set(key.toLowerCase(), [key, value]);
    }
  }
  return Object.fromEntries(byName.values());
}

/** A record of header fields, as opposed to a `Headers`, a `Map` or a list of pairs. */
function isPlainRecord(layer: unknown): layer is Record<string, string> {
  if (typeof layer !== "object" || layer === null || Array.isArray(layer)) return false;
  const methods = layer as { forEach?: unknown; get?: unknown; [Symbol.iterator]?: unknown };
  return typeof methods.forEach !== "function" && typeof methods.get !== "function" && typeof methods[Symbol.iterator] !== "function";
}

/** Merge generated allowlisted headers without replacing a caller's operation/lease identity. */
export function operationOptions(options: RequestOptions | undefined, headers: Record<string, unknown>, required: string[] = []): RequestOptions {
  const { headers: perCall, resolutionId, idempotencyKey, ...rest } = options ?? {};
  let merged = { ...perCall };
  for (const [name, value] of Object.entries(headers)) {
    if (!OPERATION_HEADERS.has(name.toLowerCase())) throw new Error("operation headers may only carry idempotency or resolution IDs");
    if (value === undefined || value === null) {
      if (required.includes(name)) throw new Error(`${name} is required`);
      continue;
    }
    headerToken(value, name);
    const typed = name.toLowerCase() === "x-context-resolution" ? resolutionId : idempotencyKey;
    if ((typed !== undefined && typed !== value) || Object.entries(merged).some(([k, v]) => k.toLowerCase() === name.toLowerCase() && v !== value)) {
      throw new Error(`conflicting ${name} values`);
    }
    merged = mergeHeaders(merged, { [name]: value });
  }
  return { ...rest, resolutionId, idempotencyKey, headers: merged };
}

/** The refusal of a 3xx answer to a call that carries keys. The keys travel in custom headers (`X-Api-Key`,
 * `X-Secret-Key`) that fetch does not strip on a redirect the way it strips `Authorization`, so no redirect is followed,
 * same origin included. The message does not name the target. */
class RedirectRefused extends APIConnectionError {}
const redirectRefusal = (op: Operation, status: number): RedirectRefused =>
  new RedirectRefused(`${op.id}: Redirect was not followed: the server answered ${status}, and a call that carries keys does not follow a redirect, not even within the configured origin`);

/** Release a response we will not read, so its connection is free for the next attempt. Not awaited:
 * cancelling one branch of a cloned body settles only when the other is done too, which would hang. */
function discard(response: Response): void {
  response.body?.cancel().catch(() => undefined);
}

function canRetry(op: Operation, status: number | null, attempt: number, maxRetries: number): boolean {
  if (attempt >= maxRetries) {
    return false;
  }
  if (status === null) {
    return IDEMPOTENT_METHODS.has(op.method); // transport error: the request may have reached the server
  }
  return RETRY_ANY_METHOD.has(status) || (RETRY_IDEMPOTENT.has(status) && IDEMPOTENT_METHODS.has(op.method));
}

function backoffMs(attempt: number, retryAfter: string | null): number {
  if (retryAfter) {
    const seconds = Number(retryAfter);
    if (!Number.isNaN(seconds)) {
      return Math.min(seconds, 30) * 1000;
    }
  }
  return Math.min(500 * 2 ** attempt, 8000) * (0.75 + Math.random() / 2);
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/** An ad-hoc operation for an endpoint the catalog does not describe (`client.request`). */
export function rawOperation(method: string, path: string, unwrap: string | null = "result", multipart = false, decode: Operation["decode"] = "json"): Operation {
  if (!path.startsWith("/")) {
    throw new Error(`path must start with '/', got ${JSON.stringify(path)}`);
  }
  // unwrap: null is an explicit "give me the whole body"
  return { id: `raw:${method.toUpperCase()} ${path}`, method: method.toUpperCase(), path, unwrap, pagination: null, multipart, decode, autoUnwrap: unwrap !== null };
}

function buildUrl(config: ResolvedConfig, op: Operation, args: RequestArgs, options?: RequestOptions): string {
  let path = op.path;
  for (const [name, value] of Object.entries(args.path ?? {})) {
    // An empty value drops a path segment, which reaches another route (often a list) instead of failing.
    if (!String(value ?? "").trim()) throw new TypeError(`${op.id}: ${name} is empty`);
    path = path.replace(`{${name}}`, encodeURIComponent(String(value)));
  }
  const url = new URL(config.baseUrl + path);
  for (const [key, value] of Object.entries({ ...(args.query ?? {}), ...(options?.extraQuery ?? {}) })) {
    if (value === undefined || value === null) {
      continue;
    }
    for (const item of Array.isArray(value) ? value : [value]) {
      url.searchParams.append(key, formValue(item));
    }
  }
  return url.toString();
}

function formValue(value: unknown): string {
  if (typeof value === "boolean") {
    return value ? "true" : "false"; // the way DRF parses them
  }
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

function cleanBody(body: unknown, extra?: Record<string, unknown>): unknown {
  if (!isRecord(body)) {
    return body; // a non-object body (e.g. a list) is sent as is
  }
  const merged: Record<string, unknown> = { ...body, ...(extra ?? {}) };
  for (const key of Object.keys(merged)) {
    if (merged[key] === undefined) {
      delete merged[key]; // not passed; an explicit null is sent, that is how a nullable field is cleared
    }
  }
  return merged;
}

async function toBlob(file: FileInput): Promise<{ name: string; blob: Blob }> {
  if (typeof file === "string") {
    const { readFile } = await import("node:fs/promises");
    const { basename } = await import("node:path");
    return { name: basename(file), blob: new Blob([new Uint8Array(await readFile(file))]) };
  }
  if (file instanceof Uint8Array) {
    return { name: "upload", blob: new Blob([file]) };
  }
  if (file instanceof Blob) {
    return { name: (file as File).name ?? "upload", blob: file };
  }
  const data = file.data instanceof Blob ? file.data : new Blob([typeof file.data === "string" ? file.data : new Uint8Array(file.data)]);
  return { name: file.name, blob: data };
}

async function buildBody(op: Operation, args: RequestArgs, options?: RequestOptions): Promise<{ body?: RequestInit["body"]; headers: Record<string, string> }> {
  if (!op.multipart) {
    if (args.files && Object.values(args.files).some((v) => v !== undefined)) {
      throw new TypeError(`${op.id}: files are only accepted by multipart operations`);
    }
    if (args.body === undefined) {
      return { headers: {} };
    }
    return { body: JSON.stringify(cleanBody(args.body, options?.extraBody)), headers: { "Content-Type": "application/json" } };
  }
  const form = new FormData();
  const fields = cleanBody(args.body ?? {}, options?.extraBody);
  if (isRecord(fields)) {
    for (const [key, value] of Object.entries(fields)) {
      if (value === null) {
        continue; // a form field cannot carry null
      }
      if (Array.isArray(value) && value.every((item) => item === null || typeof item !== "object")) {
        // A list of plain values is a repeated field (DRF reads it with getlist), the way
        // Python's httpx sends one; an array of objects still travels as one JSON string.
        for (const item of value) {
          if (item !== null) {
            form.append(key, formValue(item));
          }
        }
        continue;
      }
      form.append(key, formValue(value));
    }
  }
  for (const [field, value] of Object.entries(args.files ?? {})) {
    if (value === undefined || value === null) {
      continue;
    }
    for (const item of Array.isArray(value) ? value : [value]) {
      const { name, blob } = await toBlob(item);
      form.append(field, blob, name);
    }
  }
  return { body: form, headers: {} }; // fetch sets the multipart boundary itself
}

/** The decoded result of a response; `keys` are the call's credential values, masked in any error it builds. */
function decode(op: Operation, status: number, headers: Headers, text: string, keys: readonly (string | undefined)[] = []): unknown {
  if (status === 204 || text.length === 0) {
    return null;
  }
  const contentType = headers.get("content-type") ?? "";
  if (op.decode === "text" || (op.decode === "auto" && !contentType.includes("json"))) {
    return text; // e.g. a CSV export: the body is the result
  }
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    throw new APIError(`${status} non-JSON response (${maskedPlainText(contentType, keys) || "unknown"})`, status, text, headers.get("x-request-id"), undefined, keys);
  }
  if (op.unwrap && isRecord(data) && op.unwrap in data) {
    return data[op.unwrap];
  }
  // The backend wraps most successes in {status, result}, but the contract often leaves
  // the envelope out, so unwrap it whenever it is exactly that shape.
  if (op.autoUnwrap !== false && isRecord(data) && Object.keys(data).length === 2 && data.status === true && "result" in data) {
    return data.result;
  }
  return data;
}

export class Transport {
  constructor(readonly config: ResolvedConfig) {
    if (config.auth !== undefined) {
      validateAuth(config.auth);
      if (config.apiKey !== undefined || config.secretKey !== undefined) throw new Error("auth cannot be combined with apiKey or secretKey");
      const url = new URL(config.baseUrl);
      if (url.username || url.password) throw new Error("explicit auth does not allow URL credentials");
      this.config = { ...config, auth: Object.freeze({ ...config.auth }), defaultHeaders: { ...config.defaultHeaders } };
    } else if (!config.apiKey || !config.secretKey) {
      throw new Error("apiKey and secretKey are required without auth");
    }
    this.headers();
  }

  private validateHeaders(headers?: Record<string, string>): void {
    if (!this.config.auth) return; // Preserve legacy overrides for existing paired-key clients.
    for (const [name, value] of Object.entries(headers ?? {})) {
      if (AUTH_HEADERS.has(name.toLowerCase())) throw new Error("explicit auth does not allow authentication header overrides");
      if (this.config.auth.type === "context" && name.toLowerCase() === "x-workspace-id" &&
          (this.config.workspaceId === undefined || value !== this.config.workspaceId)) {
        throw new Error("Context auth does not allow workspace header overrides");
      }
    }
  }

  headers(options?: RequestOptions): Record<string, string> {
    return this.attemptHeaders(options);
  }

  private attemptHeaders(options?: RequestOptions, pinnedIdentity?: Record<string, string>): Record<string, string> {
    // Materialize getters only once per attempt. On replay even the *absence* of
    // an identity header is pinned; only ordinary headers are read again.
    // A plain record is copied name by name, so each getter is read once (and a pinned name not at all); every name
    // as written, letter-case variants included, is checked before the layer is reduced to one value per name.
    const snapshot = (layer?: Record<string, string>) => {
      const read = isPlainRecord(layer) ? Object.fromEntries(Object.keys(layer)
        .filter(name => !pinnedIdentity || !OPERATION_HEADERS.has(name.toLowerCase()))
        .map(name => [name, layer[name]])) : layer;
      const written = Object.entries(normalizeHeaders(read))
        .filter(([name]) => !pinnedIdentity || !OPERATION_HEADERS.has(name.toLowerCase()));
      this.validateHeaders(Object.fromEntries(written) as Record<string, string>);
      const merged = Object.fromEntries(Object.entries(headerRecord(read))
        .filter(([name]) => !pinnedIdentity || !OPERATION_HEADERS.has(name.toLowerCase())));
      return { written, merged };
    };
    const defaultLayer = snapshot(this.config.defaultHeaders);
    const perCallLayer = snapshot(options?.headers);
    const defaults = defaultLayer.merged;
    const perCall = perCallLayer.merged;
    const headers: Record<string, string> = { "User-Agent": `futureagi-typescript/${SDK_VERSION}` };
    if (this.config.auth?.type === "context") {
      headers.Authorization = `Context ${this.config.auth.credential}`;
    } else {
      const pair = this.config.auth ?? this.config;
      headers["X-Api-Key"] = pair.apiKey!;
      headers["X-Secret-Key"] = pair.secretKey!;
    }
    if (this.config.workspaceId) headers["X-Workspace-Id"] = this.config.workspaceId;
    let merged = mergeHeaders(headers, defaults, perCall);
    if (pinnedIdentity) return mergeHeaders(merged, pinnedIdentity);
    for (const [name, value] of Object.entries({ "X-Context-Resolution": options?.resolutionId, "Idempotency-Key": options?.idempotencyKey })) {
      if (value === undefined) continue;
      headerToken(value, name);
      for (const layer of [defaultLayer.written, perCallLayer.written]) {
        if (layer.some(([k, v]) => k.toLowerCase() === name.toLowerCase() && v !== value)) throw new Error(`conflicting ${name} values`);
      }
      merged = mergeHeaders(merged, { [name]: value });
    }
    return merged;
  }

  /** The destination rules for one send to `written`, the URL text as the caller wrote it: they throw before any connection. */
  private judge(written: string): void {
    if (!isRuntimeFetch(this.config.fetch)) {
      // A fetch the caller supplied is the caller's own transport: keys go through it only with the opt-in, and then
      // the destination rules apply (plain http, Future AGI host, URL shape) but not the proxy rules.
      if (this.config.customFetchReceivesKeys !== true) throw customFetchRefusal();
      checkHttpSecurity(written, "keys", this.config.allowInsecureHttp, false, true);
    } else {
      const routing = plainHttpRouting(written, { fetchSupplied: false });
      checkHttpSecurity(written, "keys", this.config.allowInsecureHttp, routing.callerProxied, routing.proxiesDisabled, routing.refusal);
    }
  }

  /** One HTTP call for `op`: auth, retries, envelope unwrap, typed errors. Resolves to decoded JSON. */
  async request(op: Operation, args: RequestArgs = {}, options?: RequestOptions): Promise<unknown> {
    // A typed strict read must not change mode while its HTTP request is pending.
    const strictResponse = this.config.strictResponses || options?.strictResponse === true;
    let url: string;
    try {
      url = buildUrl(this.config, op, args, options);
    } catch (error) {
      // A base URL the runtime cannot make a request of (no host, say) is refused by the SDK's own rule, not by the
      // parser's error; a URL the rule lets through keeps the parser's error.
      this.judge(`${this.config.baseUrl}${op.path}`);
      throw error;
    }
    const timeout = options?.timeout ?? this.config.timeout;
    const maxRetries = options?.maxRetries ?? this.config.maxRetries;
    let pinnedIdentity: Record<string, string> | undefined;
    let attempt = 0;
    for (;;) {
      // Released clients use keys; share the lane's policy and warning budget.
      this.judge(writtenUrl(url, this.config.baseUrl));
      // A caller option error must not be wrapped or retried as a network failure.
      const requestHeaders = this.attemptHeaders(options, pinnedIdentity);
      pinnedIdentity ??= Object.fromEntries(Object.entries(requestHeaders).filter(([name]) => OPERATION_HEADERS.has(name.toLowerCase())));
      // Rebuilt per attempt: a FormData stream is single-use.
      const { body, headers } = await buildBody(op, args, options);
      // read before the send: headers that cannot be read are a configuration error, not a connection failure
      const sendHeaders = mergeHeaders(requestHeaders, headers);
      // The runtime's own fetch reaches a loopback host directly, not through an environment proxy; a keyed loopback
      // request with no direct route the SDK can prove or build is a configuration error, refused before the send.
      const extra = loopbackInit(url, isRuntimeFetch(this.config.fetch), true) as RequestInit;
      let response: Response;
      let text: string;
      try {
        for (const name of Object.keys(sendHeaders)) {
          if (isProxyAuthorization(name)) delete sendHeaders[name];
        }
        response = await this.config.fetch(url, {
          ...extra,
          method: op.method,
          headers: sendHeaders,
          ...(this.config.auth ? { credentials: "omit" as const } : {}),
          body,
          signal: AbortSignal.timeout(timeout),
          redirect: "manual", // a 3xx is refused below
        });
        if (response.type === "opaqueredirect" || (response.status >= 300 && response.status < 400)) {
          discard(response);
          if (this.config.auth?.type === "context" || Object.keys(requestHeaders).some(k => k.toLowerCase() === "x-context-resolution")) {
            throw new RedirectRefused("Context credentials and resolution leases cannot follow redirects");
          }
          throw redirectRefusal(op, response.status);
        }
        if (canRetry(op, response.status, attempt, maxRetries)) {
          discard(response); // release the connection before waiting, not after
          await sleep(backoffMs(attempt, response.headers.get("retry-after")));
          attempt++;
          continue;
        }
        if (op.decode === "bytes" && response.status < 300 && response.status !== 204) {
          return new Uint8Array(await response.arrayBuffer());
        }
        text = await response.text(); // the connection can drop or time out mid-body: a transport error like any other
      } catch (error) {
        if (error instanceof RedirectRefused) {
          throw error; // a refused redirect: a decision, not a transport failure
        }
        if (canRetry(op, null, attempt, maxRetries)) {
          await sleep(backoffMs(attempt, null));
          attempt++;
          continue;
        }
        throw new APIConnectionError(error instanceof Error ? error.message : String(error));
      }
      const pair = this.config.auth?.type === "context" ? undefined : this.config.auth ?? this.config;
      const configured = this.config.auth?.type === "context" ? [this.config.auth.credential] : [pair?.apiKey, pair?.secretKey];
      const callKeys = [...configured, ...sentCredentials(sendHeaders)];
      if (response.status >= 300) {
        // a redirect without a target is not a result
        throw errorFromResponse(response.status, text, response.headers.get("x-request-id"), pair !== undefined, callKeys);
      }
      const result = decode(op, response.status, response.headers, text, callKeys);
      if (strictResponse && op.wireModel) {
        const { validateResponse } = await import("./wire-validation");
        validateResponse(op.id, op.wireModel, result);
      }
      return result;
    }
  }

  /** Call an endpoint the catalog does not describe; the usual auth, retries and errors apply. */
  raw(method: string, path: string, args: RequestArgs & { unwrap?: string | null; multipart?: boolean; decode?: Operation["decode"] } = {}, options?: RequestOptions): Promise<unknown> {
    const { unwrap, multipart, decode: mode, ...rest } = args;
    return this.request(rawOperation(method, path, unwrap === undefined ? "result" : unwrap, multipart ?? false, mode ?? "json"), rest, options);
  }

  /** The typed form of `request`: the result is the contract's response type (opt-in validation for strict wire models). */
  call<T>(op: Operation, args: RequestArgs = {}, options?: RequestOptions): Promise<T> {
    return this.request(op, args, options) as Promise<T>;
  }

  paginate<T>(op: Operation, args: RequestArgs = {}, options?: RequestOptions): Pager<T> {
    const spec = op.pagination;
    if (!spec) {
      throw new Error(`${op.id} is not paginated`);
    }
    // The pager owns the page cursor: it is set after `extraQuery`, so a caller's page value cannot pin every fetch to one page.
    const { extraQuery, ...rest } = options ?? {};
    const perCall: RequestOptions | undefined = options ? rest : undefined;
    return new Pager<T>(async (page: number) => {
      const data = await this.request(op, { ...args, query: { ...(extraQuery ?? {}), ...(args.query ?? {}), [spec.page_param]: page } }, perCall);
      if (!Array.isArray(getPath(data, spec.items))) {
        // A page without its items list means the contract's page shape is wrong; never let that look like an empty result.
        throw new APIError(`${op.id}: page has no '${spec.items}' list`, 200, data);
      }
      return data;
    }, spec);
  }
}
