// The one HTTP layer every resource uses: auth, retries, envelope unwrap, errors.
// Mirrors the Python `fi/platform/_transport.py`; the same catalog drives both.

import { APIConnectionError, APIError, RedirectNotFollowedError, connectionError, errorFromResponse, isRecord } from "./errors";
import { getPath, Pager, Pagination } from "./pagination";
import { SDK_VERSION } from "../telemetry/version";
import { refuseBlankBaseUrl } from "../utils/blank-base-url";
import { INSECURE_HTTP_CODE, ProxyEndpoint, carriesKey, flattenHeaders, insecureHttpError, isLoopbackUrl, markRuntimeFetch, plainHttpRoute, proxyFor, sendDirect, usesRuntimeFetch } from "../utils/plain-http";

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

/** A file parameter: a path (Node only), raw bytes, a Blob, or an explicit name + content. In `data`, each item of a
 * list of numbers is one byte. */
export type FileInput =
  | string
  | ArrayBufferView
  | ArrayBufferLike
  | Blob
  | { name: string; data: Uint8Array | DataView | ArrayBufferLike | Blob | string | readonly number[] };

/** Any JSON value, for the request fields the backend accepts as such (`x-json-value` in the contract):
 * a string or number is as valid there as an object. */
export type JsonValue = string | number | boolean | null | JsonValue[] | { [key: string]: JsonValue };

/** Explicit credentials never fall back to environment keys. Purpose/grants are server-enforced. */
export type Auth =
  | { type: "api_key"; apiKey: string; secretKey: string; credential?: never }
  | { type: "context"; credential: string; apiKey?: never; secretKey?: never };

const AUTH_HEADERS = new Set(["authorization", "x-api-key", "x-secret-key", "proxy-authorization", "cookie"]);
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
  /** false: a 3xx answer is not followed, even within the client's own origin, and throws as an APIError with
   * its status. Default true: a redirect within the client's origin is followed. Either way, a redirect the runtime
   * hides (a browser's "opaqueredirect" response) throws RedirectNotFollowedError. */
  followRedirects?: boolean;
}

// The Idempotency-Key that generated code put on an options object for an operation the server dedupes; only then may
// a POST/PATCH answered 429 be sent again. Held in a module-private WeakMap keyed by the very object the helper
// returns: nothing on the object itself, so no caller can set it, a Proxy cannot fake it, and a spread or copy of the
// object does not carry it (options rebuilt by anyone else lose it, and with it the 429 retry). Generated code hands
// the helper's object straight to the transport.
const replayKeys = new WeakMap<object, string>();

function markReplaySafe(options: RequestOptions, key: string): RequestOptions {
  replayKeys.set(options, key);
  return options;
}

function replayKey(options: RequestOptions | undefined): string | undefined {
  return options !== null && typeof options === "object" ? replayKeys.get(options) : undefined;
}

/** The time after which a call is not tried again. `reached` tells that it kept a failed call from another try. */
export interface RetryLimit {
  readonly until: number;
  reached: boolean;
}

// Known by the options object, as a replay key is, so that no caller can set it.
const retryLimits = new WeakMap<object, RetryLimit>();

/** Options for one call whose retries end with `limit`. A request under way then is not cut off. */
export function withRetryLimit(limit: RetryLimit): RequestOptions {
  const options: RequestOptions = {};
  retryLimits.set(options, limit);
  return options;
}

/**
 * The call's options with an `Idempotency-Key` header: the key given, else one already in the headers, else a new
 * one. Set once per call, so every retry of it sends the same key. Generated code calls this only for operations the
 * server dedupes by that key, so a 429 on the call may be retried with it.
 */
export function withIdempotencyKey(options: RequestOptions | undefined, key: string | undefined): RequestOptions {
  const headers: Record<string, string> = {};
  let given: string | undefined;
  for (const [name, value] of Object.entries(flattenHeaders([options?.headers]))) {
    if (name.toLowerCase() === "idempotency-key") given = value;
    else headers[name] = value;
  }
  headers["Idempotency-Key"] = key || given || options?.idempotencyKey || newKey();
  return markReplaySafe({ ...options, headers }, headers["Idempotency-Key"]);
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
  defaultHeaders?: Record<string, string>;
  strictResponses?: boolean;
  /** Send keyed requests over plain http to hosts that are not loopback (also FI_ALLOW_INSECURE_HTTP=1). */
  allowInsecureHttp?: boolean;
  fetch: FetchLike;
}

// A timeout, a 5xx or a dropped connection may have happened after a write was applied,
// so those are retried only for methods that are safe to repeat. A 429 is no proof that
// nothing happened either: the server may answer it after work (and billing) started, and
// most endpoints ignore Idempotency-Key. So a 429 is retried for the same methods, plus a
// POST or PATCH whose Idempotency-Key the generated code set for an operation the server
// dedupes (see markReplaySafe); a caller's own key does not count.
const RETRY_RATE_LIMITED = new Set([429]);
const RETRY_IDEMPOTENT = new Set([408, 500, 502, 503, 504]);
const IDEMPOTENT_METHODS = new Set(["GET", "HEAD", "OPTIONS", "PUT", "DELETE"]);
const BODY_METHODS = new Set(["POST", "PATCH"]);
const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308]);
const MAX_REDIRECTS = 5;
const REDIRECT_NOT_FOLLOWED = "A redirect answer was not followed.";

/** Later layers replace earlier ones whatever the letter case: `x-workspace-id` set per call replaces the
 * client's `X-Workspace-Id` instead of being sent next to it (header names are case-insensitive, and a
 * server given both may combine or reject them). */
function mergeHeaders(...layers: Array<Record<string, string> | undefined>): Record<string, string> {
  return flattenHeaders(layers); // a layer given as `Headers`, a `Map` or [name, value] pairs is read as headers too
}

/** Merge generated allowlisted headers without replacing a caller's operation/lease identity. Generated code passes
 * `headers` only for catalog operations that declare them; an Idempotency-Key given here (not one already in `options`)
 * makes a 429 on the call safe to retry with that key. */
export function operationOptions(options: RequestOptions | undefined, headers: Record<string, unknown>, required: string[] = []): RequestOptions {
  const { headers: perCall, resolutionId, idempotencyKey, ...rest } = options ?? {};
  let merged: Record<string, string> = flattenHeaders([perCall]);
  let generatedKey: string | undefined;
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
    if (name.toLowerCase() === "idempotency-key") generatedKey = value;
  }
  const result: RequestOptions = { ...rest, resolutionId, idempotencyKey, headers: merged };
  return generatedKey === undefined ? result : markReplaySafe(result, generatedKey);
}

const originOf = (url: string) => new URL(url).origin.toLowerCase();

/** Where to follow a redirect, when its target is on the client's own origin. The credentials travel in
 * custom headers (`X-Api-Key`, `X-Secret-Key`) that fetch does not strip on a cross-origin redirect the way
 * it strips `Authorization`, so a redirect that leaves the origin is refused instead of followed. */
function followRedirect(baseUrl: string, from: string, status: number, location: string, method: string): { url: string; method: string } {
  const target = new URL(location, from).toString();
  if (originOf(target) !== originOf(baseUrl)) {
    throw new APIConnectionError(`${status} redirect to ${target} was not followed: it leaves ${baseUrl} and the API keys would go with it`);
  }
  const asGet = status === 303 || ((status === 301 || status === 302) && method === "POST"); // the way browsers re-issue these
  return { url: target, method: asGet ? "GET" : method };
}

/** Release a response we will not read, so its connection is free for the next attempt. Not awaited:
 * cancelling one branch of a cloned body settles only when the other is done too, which would hang. */
function discard(response: Response): void {
  response.body?.cancel().catch(() => undefined);
}

/**
 * The body of a 429 that says part of a batch already ran (`completed_results` is a non-empty array), else
 * undefined. Resending the request would run those items again, so the caller gets the error with its body.
 * `failed_index` is optional; when it is an integer the caller resumes from it, and it is in the body.
 */
async function completedBatchBody(response: Response): Promise<string | undefined> {
  let text: string;
  try {
    text = await response.text();
    const body: unknown = JSON.parse(text);
    if (isRecord(body) && Array.isArray(body.completed_results) && body.completed_results.length > 0) {
      return text;
    }
  } catch {
    // unreadable or not JSON: an ordinary 429
  }
  return undefined;
}

/** `replaySafe` (a generated, server-deduped Idempotency-Key is on the request, or the request is now a GET after a
 * redirect) widens the 429 case only. */
function canRetry(op: Operation, status: number | null, replaySafe = false): boolean {
  if (status === null) {
    return IDEMPOTENT_METHODS.has(op.method); // transport error: the request may have reached the server
  }
  if (RETRY_RATE_LIMITED.has(status)) {
    return IDEMPOTENT_METHODS.has(op.method) || replaySafe;
  }
  return RETRY_IDEMPOTENT.has(status) && IDEMPOTENT_METHODS.has(op.method);
}

const MAX_RETRY_AFTER_SECONDS = 30;

function parseRetryAfterSeconds(retryAfter: string | null): number | null {
  if (!retryAfter) {
    return null;
  }
  const seconds = Number(retryAfter);
  if (Number.isFinite(seconds) && seconds >= 0) {
    return seconds;
  }
  return null;
}

function retryAfterExceedsBudget(retryAfter: string | null): boolean {
  const seconds = parseRetryAfterSeconds(retryAfter);
  return seconds !== null && seconds > MAX_RETRY_AFTER_SECONDS;
}

function backoffMs(attempt: number, retryAfter: string | null): number {
  const seconds = parseRetryAfterSeconds(retryAfter);
  if (seconds !== null) {
    return Math.min(seconds, MAX_RETRY_AFTER_SECONDS) * 1000;
  }
  return Math.min(500 * 2 ** attempt, 8000) * (0.75 + Math.random() / 2);
}

/** Milliseconds until the next try of a call that may be tried again, or undefined when there is none. */
function limitedRetryDelay(attempt: number, maxRetries: number, retryAfter: string | null, limit: RetryLimit | undefined): number | undefined {
  if (retryAfterExceedsBudget(retryAfter)) {
    return undefined;
  }
  const left = limit ? limit.until - Date.now() : Infinity;
  if (left <= 0) {
    limit!.reached = true;
    return undefined;
  }
  // A timer can end a moment early.
  return attempt < maxRetries ? Math.min(backoffMs(attempt, retryAfter), left + 1) : undefined;
}

export const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/** Milliseconds to wait before a request is sent again, or null when it is not. `status` is null without an answer. */
export function retryDelay(method: string, status: number | null, retryAfter: string | null, attempt: number, maxRetries: number): number | null {
  const repeat = attempt < maxRetries && canRetry(rawOperation(method, "/"), status) && !retryAfterExceedsBudget(retryAfter);
  return repeat ? backoffMs(attempt, retryAfter) : null;
}

/** An ad-hoc operation for an endpoint the catalog does not describe (`client.request`). */
export function rawOperation(method: string, path: string, unwrap: string | null = "result", multipart = false, decode: Operation["decode"] = "json"): Operation {
  if (!path.startsWith("/")) {
    throw new Error(`path must start with '/', got ${JSON.stringify(path)}`);
  }
  // unwrap: null is an explicit "give me the whole body"
  return { id: `raw:${method.toUpperCase()} ${path}`, method: method.toUpperCase(), path, unwrap, pagination: null, multipart, decode, autoUnwrap: unwrap !== null };
}

/**
 * One path parameter as it goes into the URL: encoded, and refused when it would not stay a segment of its own.
 * `where` names the call in the error (an operation id).
 */
export function pathSegment(where: string, name: string, value: unknown): string {
  // An empty value drops a path segment, which reaches another route (often a list) instead of failing.
  if (!String(value ?? "").trim()) throw new TypeError(`${where}: ${name} is empty`);
  const segment = encodeURIComponent(String(value));
  // encodeURIComponent leaves "." as it is, and URL parsing removes a "." segment and resolves a ".." segment
  // (also when written %2E) against the one before it, so the request would reach the parent route instead
  // (a child's DELETE would go to its parent's DELETE).
  if (/^(?:\.|%2e){1,2}$/i.test(segment)) throw new TypeError(`${where}: ${name} must not be "." or ".."`);
  return segment;
}

function buildUrl(config: ResolvedConfig, op: Operation, args: RequestArgs, options?: RequestOptions): string {
  let path = op.path;
  for (const [name, value] of Object.entries(args.path ?? {})) {
    path = path.replace(`{${name}}`, pathSegment(op.id, name, value));
  }
  refuseBlankBaseUrl(config.baseUrl);
  const url = new URL(config.baseUrl + path);
  for (const [key, value] of Object.entries({ ...(args.query ?? {}), ...(options?.extraQuery ?? {}) })) {
    for (const item of Array.isArray(value) ? value : [value]) {
      if (item !== undefined && item !== null) {
        url.searchParams.append(key, formValue(item));
      }
    }
  }
  return url.toString();
}

const LONGEST_TIMER_MS = 2 ** 31 - 1; // a longer delay makes a timer fire at once

/** `ms` as `AbortSignal.timeout` takes it: whole milliseconds, with Infinity as the longest timer there is. */
function timerDelay(ms: number): number {
  return Math.min(Math.ceil(ms), LONGEST_TIMER_MS);
}

function formValue(value: unknown): string {
  if (typeof value === "boolean") {
    return value ? "true" : "false"; // the way DRF parses them
  }
  if (value instanceof Date) {
    return value.toISOString(); // JSON.stringify would put it in quotes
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
  if (file instanceof Blob) {
    return { name: (file as File).name || "upload", blob: file };
  }
  const bytes = toBytes(file);
  if (bytes !== undefined) {
    return { name: "upload", blob: new Blob([bytes]) };
  }
  const { name, data } = (file ?? {}) as { name?: unknown; data?: unknown };
  if (data instanceof Blob) {
    return { name: String(name || (data as File).name || "upload"), blob: data };
  }
  const content = typeof data === "string" ? data : itemsToBytes(data) ?? toBytes(data);
  if (content === undefined) {
    throw new TypeError("a file must be a path, bytes, a Blob, or { name, data } with text, bytes or a Blob as data");
  }
  return { name: String(name || "upload"), blob: new Blob([content]) };
}

/** A buffer is told by its tag: one from another realm (a vm context, a jest test) is not an `instanceof` the class here. */
function toBytes(value: unknown): Uint8Array | undefined {
  const tag = (buffer: unknown) => Object.prototype.toString.call(buffer);
  let bytes: Uint8Array;
  if (ArrayBuffer.isView(value)) {
    bytes = new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
  } else if (/^\[object (Shared)?ArrayBuffer\]$/.test(tag(value))) {
    bytes = new Uint8Array(value as ArrayBuffer);
  } else {
    return undefined;
  }
  // `Blob` does not take shared or resizable memory everywhere, and Node 18 ends the process on it: hand over a copy.
  const { buffer } = bytes;
  return tag(buffer) === "[object SharedArrayBuffer]" || (buffer as { resizable?: boolean }).resizable ? new Uint8Array(bytes) : bytes;
}

/** The content when each item stands for one byte: a typed array of any width, a list of numbers, or an iterator or
 * array-like object of them. */
function itemsToBytes(value: unknown): Uint8Array | undefined {
  if (typeof value !== "object" || value === null || !(Symbol.iterator in value || "length" in value)) {
    return undefined;
  }
  if (ArrayBuffer.isView(value)) {
    return new Uint8Array(value as Uint8Array);
  }
  const items: unknown[] = Array.isArray(value) ? value : Array.from(value as Iterable<unknown> | ArrayLike<unknown>);
  return items.every((item) => !Number.isNaN(Number(item))) ? new Uint8Array(items as number[]) : undefined;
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

function decode(op: Operation, status: number, headers: Headers, text: string): unknown {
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
    throw new APIError(`${status} non-JSON response (${contentType || "unknown"})`, status, text, headers.get("x-request-id"));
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

type Route = { kind: "fetch" } | { kind: "direct" } | { kind: "tunnel"; proxy: ProxyEndpoint };

/** How a request to `url` is sent: `fetch` (the configured fetch, as given), `direct` (straight to its host, with the
 * SDK's own Node agent: a keyed plain-http request of a client that uses the runtime's fetch) or `tunnel` (a keyed
 * https request of a client that uses the runtime's fetch, when the environment names a proxy for `url`: sent by the
 * SDK inside a CONNECT tunnel through that proxy, with TLS to its host inside the tunnel). Throws the
 * refusal for a keyed plain-http request that cannot be sent directly (a fetch supplied by the caller, to a host that
 * is not loopback) and for a keyed request whose proxy cannot carry a tunnel. */
function routing(config: ResolvedConfig, url: string, headers: Record<string, string>): Route {
  const keyed = carriesKey(headers);
  const plain = plainHttpRoute(url, keyed, config.allowInsecureHttp);
  if (usesRuntimeFetch(config) && keyed && plain === "unchanged" && /^https:/i.test(url)) {
    const proxy = proxyFor(url);
    if (proxy !== null) {
      return { kind: "tunnel", proxy };
    }
  }
  if (plain === "unchanged") {
    return { kind: "fetch" };
  }
  if (usesRuntimeFetch(config)) {
    return { kind: "direct" };
  }
  if (isLoopbackUrl(url)) {
    return { kind: "fetch" }; // the caller's fetch decides how to reach this machine
  }
  throw cannotSendDirectly(url);
}

function cannotSendDirectly(url: string): Error {
  return insecureHttpError(
    `The request to ${new URL(url).host} cannot be sent directly over plain http: the transport in use may route it through a proxy. ` +
      "Use an https:// base URL.",
  );
}

/** Send `init` to `url` by the route `routing` chose. */
async function send(config: ResolvedConfig, url: string, init: RequestInit & { method: string; headers: Record<string, string> }, route: Route): Promise<Response> {
  if (route.kind !== "fetch") {
    let proxy = route.kind === "tunnel" ? route.proxy : undefined;
    let headers = init.headers;
    // A Proxy-Authorization the caller set is for the proxy: it goes on the CONNECT (when the proxy has no user name and
    // password of its own), and not inside the tunnel to the host. On the direct route there is no proxy, and it is not sent.
    for (const proxyAuthName of Object.keys(headers).filter((name) => name.trim().toLowerCase() === "proxy-authorization")) {
      const { [proxyAuthName]: callerProxyAuth, ...rest } = headers;
      headers = rest;
      if (proxy !== undefined && proxy.auth === undefined && proxy.authorization === undefined && String(callerProxyAuth).trim() !== "") {
        proxy = { ...proxy, authorization: String(callerProxyAuth) };
      }
    }
    const response = await sendDirect(url, { method: init.method, headers, body: init.body, signal: init.signal ?? undefined, timeout: timerDelay(config.timeout) }, proxy);
    if (response !== null) {
      return response;
    }
    if (proxy !== undefined) {
      throw insecureHttpError(`The request to ${new URL(url).host} cannot be sent through the proxy: this runtime has no Node http, https, net and tls modules.`);
    }
    if (!isLoopbackUrl(url)) {
      throw cannotSendDirectly(url); // a runtime without node:http
    }
    return config.fetch(url, { ...init, headers });
  }
  return config.fetch(url, init);
}

/** The settings without the credentials, for printing and serializing. Any default header can hold a credential. */
function printable(config: ResolvedConfig): Record<string, unknown> {
  const hide = (names: string[]) => Object.fromEntries(names.map((name) => [name, "[REDACTED]"]));
  const { auth, baseUrl, workspaceId, timeout, maxRetries, defaultHeaders, strictResponses, allowInsecureHttp } = config;
  return {
    ...(auth === undefined ? hide(["apiKey", "secretKey"]) : { auth: { ...hide(Object.keys(auth)), type: auth.type } }),
    baseUrl: baseUrl.replace(/\/\/[^/]*@/, "//[REDACTED]@"),
    workspaceId,
    timeout,
    maxRetries,
    // The values are not read: a getter may fetch a token, or throw.
    defaultHeaders: defaultHeaders && hide(Object.keys(Symbol.iterator in defaultHeaders ? flattenHeaders([defaultHeaders]) : defaultHeaders)),
    strictResponses,
    allowInsecureHttp,
  };
}

/** Holds the config for a transport. The property is enumerable, so that a deep copy of a client takes it along, and a
 * getter, which `inspect` does not read. */
class ConfigHolder {
  declare readonly value: ResolvedConfig;

  constructor(config: ResolvedConfig) {
    Object.defineProperty(this, "value", { enumerable: true, get: () => config });
  }

  toJSON(): Record<string, unknown> {
    return printable(this.value);
  }

  [Symbol.for("nodejs.util.inspect.custom")](): Record<string, unknown> {
    return this.toJSON();
  }
}

export class Transport {
  declare readonly config: ResolvedConfig;
  private _held!: ConfigHolder;

  constructor(config: ResolvedConfig) {
    this._held = new ConfigHolder(config);
    if (config.auth !== undefined) {
      validateAuth(config.auth);
      if (config.apiKey !== undefined || config.secretKey !== undefined) throw new Error("auth cannot be combined with apiKey or secretKey");
      refuseBlankBaseUrl(config.baseUrl);
      const url = new URL(config.baseUrl);
      if (url.username || url.password) throw new Error("explicit auth does not allow URL credentials");
      const copy = { ...config, auth: Object.freeze({ ...config.auth }), defaultHeaders: { ...config.defaultHeaders } };
      // The copy keeps the "caller gave no fetch" mark, so a keyed plain-http request takes the direct route.
      this._held = new ConfigHolder(usesRuntimeFetch(config) ? markRuntimeFetch(copy) : copy);
    } else if (!config.apiKey || !config.secretKey) {
      throw new Error("apiKey and secretKey are required without auth");
    }
    this.headers();
  }

  toJSON(): Record<string, unknown> {
    return { config: printable(this.config) };
  }

  [Symbol.for("nodejs.util.inspect.custom")](): Record<string, unknown> {
    return this.toJSON();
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
    // A layer may be given as `Headers`, a `Map` or [name, value] pairs at runtime; read each as headers.
    const snapshot = (layer: unknown = {}) => {
      const flat = flattenHeaders([layer]);
      return Object.fromEntries(Object.keys(flat)
        .filter(name => !pinnedIdentity || !OPERATION_HEADERS.has(name.toLowerCase()))
        .map(name => [name, flat[name]]));
    };
    const defaults = snapshot(this.config.defaultHeaders);
    const perCall = snapshot(options?.headers);
    this.validateHeaders(defaults);
    this.validateHeaders(perCall);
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
    // fetch rejects such a value with an error that repeats it; name only the header. fetch itself removes line ends and
    // blanks around a value.
    const unsendable = Object.keys(merged).find((name) => /[^\t\x20-\x7e\x80-\xff]/.test(merged[name].replace(/^[\t\r\n ]+|[\t\r\n ]+$/g, "")));
    if (unsendable !== undefined) throw new APIConnectionError(`${unsendable} holds a character that an HTTP header cannot carry`);
    if (pinnedIdentity) return mergeHeaders(merged, pinnedIdentity);
    for (const [name, value] of Object.entries({ "X-Context-Resolution": options?.resolutionId, "Idempotency-Key": options?.idempotencyKey })) {
      if (value === undefined) continue;
      headerToken(value, name);
      for (const layer of [defaults, perCall]) {
        if (Object.entries(layer).some(([k, v]) => k.toLowerCase() === name.toLowerCase() && v !== value)) throw new Error(`conflicting ${name} values`);
      }
      merged = mergeHeaders(merged, { [name]: value });
    }
    return merged;
  }

  private loggedRedirectedWrite = false;

  /** One line for each client: its writes work, but each of them takes a second request. */
  private logRedirectedWrite(status: number, method: string, target: string): void {
    if (!BODY_METHODS.has(method) || this.loggedRedirectedWrite) return;
    this.loggedRedirectedWrite = true;
    const { origin, pathname } = new URL(target);
    console.warn(`[futureagi] ${status} redirect: ${method} was sent again to ${origin}${pathname}. Check that FI_BASE_URL is the final address of your server.`);
  }

  /** One HTTP call for `op`: auth, retries, envelope unwrap, typed errors. Resolves to decoded JSON. */
  async request(op: Operation, args: RequestArgs = {}, options?: RequestOptions): Promise<unknown> {
    // A typed strict read must not change mode while its HTTP request is pending.
    const strictResponse = this.config.strictResponses || options?.strictResponse === true;
    let url = buildUrl(this.config, op, args, options);
    let method = op.method;
    const timeout = timerDelay(options?.timeout ?? this.config.timeout);
    const maxRetries = options?.maxRetries ?? this.config.maxRetries;
    const limit = options ? retryLimits.get(options) : undefined;
    const generatedKey = replayKey(options);
    let pinnedIdentity: Record<string, string> | undefined;
    let replaySafe = false;
    let attempt = 0;
    let redirects = 0;
    for (;;) {
      // A caller option error must not be wrapped or retried as a network failure.
      const requestHeaders = this.attemptHeaders(options, pinnedIdentity);
      if (pinnedIdentity === undefined) {
        pinnedIdentity = Object.fromEntries(Object.entries(requestHeaders).filter(([name]) => OPERATION_HEADERS.has(name.toLowerCase())));
        // Judged on the pinned identity, which every attempt of this call sends.
        replaySafe = generatedKey !== undefined && Object.entries(pinnedIdentity).some(([name, value]) => name.toLowerCase() === "idempotency-key" && value === generatedKey);
      }
      // Rebuilt per attempt (a FormData stream is single-use); a request re-issued as a GET after a redirect has no body.
      const { body, headers } = method === op.method ? await buildBody(op, args, options) : { body: undefined, headers: {} };
      let response: Response;
      let text: string;
      try {
        // Judge exactly what is sent: this attempt's headers (identity, lease, idempotency key) plus the body's.
        const sent = mergeHeaders(requestHeaders, headers);
        const route = routing(this.config, url, sent);
        response = await send(this.config, url, {
          method,
          headers: sent,
          ...(this.config.auth ? { credentials: "omit" as const } : {}),
          body,
          signal: AbortSignal.timeout(timeout),
          redirect: "manual", // followed below, and only within the client's own origin
        }, route);
        // A browser fetch with redirect "manual" hides the redirect's status (0), Location and body: it can be neither
        // followed nor decoded. Thrown as a decision before any decoding, never as an empty success.
        if (response.type === "opaqueredirect") {
          discard(response);
          throw new RedirectNotFollowedError(REDIRECT_NOT_FOLLOWED);
        }
        const location = response.headers.get("location");
        // followRedirects: false leaves the 3xx to the status check below, which throws it as an APIError.
        if (REDIRECT_STATUSES.has(response.status) && location && options?.followRedirects !== false) {
          discard(response);
          if (this.config.auth?.type === "context" || Object.keys(requestHeaders).some(k => k.toLowerCase() === "x-context-resolution")) {
            throw new APIConnectionError("Context credentials and resolution leases cannot follow redirects");
          }
          if (++redirects > MAX_REDIRECTS) {
            throw new APIConnectionError(`${op.id}: more than ${MAX_REDIRECTS} redirects`);
          }
          ({ url, method } = followRedirect(this.config.baseUrl, url, response.status, location, method));
          this.logRedirectedWrite(response.status, method, url);
          continue;
        }
        // A 429 that reports finished batch items is returned to the caller, not resent.
        let batchText: string | undefined;
        // A write re-issued as a GET after a redirect (the only method change followRedirect makes) repeats only that GET.
        const delay = canRetry(op, response.status, replaySafe || IDEMPOTENT_METHODS.has(method))
          ? limitedRetryDelay(attempt, maxRetries, response.headers.get("retry-after"), limit)
          : undefined;
        if (delay !== undefined) {
          if (response.status === 429) {
            batchText = await completedBatchBody(response);
          }
          if (batchText === undefined) {
            discard(response); // release the connection before waiting, not after
            await sleep(delay);
            attempt++;
            continue;
          }
        }
        if (batchText !== undefined) {
          text = batchText;
        } else {
          if (op.decode === "bytes" && response.status < 300 && response.status !== 204) {
            return new Uint8Array(await response.arrayBuffer());
          }
          text = await response.text(); // the connection can still drop or time out mid-body: a transport error like any other
        }
      } catch (error) {
        if (error instanceof APIConnectionError || (error as { code?: unknown } | null)?.code === INSECURE_HTTP_CODE) {
          throw error; // a refused redirect or address: a decision, not a transport failure
        }
        const delay = canRetry(op, null) ? limitedRetryDelay(attempt, maxRetries, null, limit) : undefined;
        if (delay !== undefined) {
          await sleep(delay);
          attempt++;
          continue;
        }
        throw connectionError(error);
      }
      if (response.status >= 300) {
        // a redirect without a target is not a result
        throw errorFromResponse(response.status, text, response.headers.get("x-request-id"));
      }
      const result = decode(op, response.status, response.headers, text);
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

// Not an accessor in the class itself: a subclass that declares `config` as a property would no longer compile.
Object.defineProperty(Transport.prototype, "config", {
  configurable: true,
  get(this: { _held: ConfigHolder }) {
    return this._held.value;
  },
  set(this: { _held: ConfigHolder }, config: ResolvedConfig) {
    this._held = new ConfigHolder(config);
  },
});
