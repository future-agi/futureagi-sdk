// TypeScript Sandbox client built on the shared `@future-agi/sdk` platform transport.

import { APIConnectionError, APIError, Auth, Client, ClientConfig, NotFoundError, RequestOptions } from "../platform";
import { FetchLike, retryDelay, sleep } from "../platform/transport";
import { insecureHttpCause, plainHttpRoute } from "../utils/plain-http";
import { ExecResult, execOptions, readExecAnswer } from "./exec";

export class SandboxError extends Error {
  /** When `fork` fails after it made some copies: those copies. They keep running. */
  copies: readonly Sandbox[] = [];

  constructor(message: string) {
    super(message);
    this.name = "SandboxError";
  }
}

export class SandboxNotFoundError extends SandboxError {
  constructor(message: string) {
    super(message);
    this.name = "SandboxNotFoundError";
  }
}

export class SandboxHibernatedError extends SandboxError {
  constructor(message: string) {
    super(message);
    this.name = "SandboxHibernatedError";
  }
}

export class SandboxConnectionError extends SandboxError {
  constructor(message: string) {
    super(message);
    this.name = "SandboxConnectionError";
  }
}

/** A command whose end is not known. It holds what arrived before. */
class CommandError extends SandboxError {
  readonly execId?: string;
  readonly stdout: string;
  readonly stderr: string;

  constructor(message: string, result?: ExecResult) {
    super(message);
    this.execId = result?.execId;
    this.stdout = result?.stdout ?? "";
    this.stderr = result?.stderr ?? "";
  }
}

/** The answer ended without the command's exit status: it may or may not have run to its end. */
export class CommandIncompleteError extends CommandError {
  constructor(message: string, result?: ExecResult) {
    super(message, result);
    this.name = "CommandIncompleteError";
  }
}

/** The service failed after the command started. A command that ends with a non-zero exit code does not throw. */
export class CommandFailedError extends CommandError {
  constructor(message: string, result?: ExecResult) {
    super(message, result);
    this.name = "CommandFailedError";
  }
}

export type { ExecResult };
export type CommandResult = ExecResult;
export type SandboxInfo = Record<string, unknown>;
export type SandboxList = Record<string, unknown>;
export type CommandOptions = SandboxExecOptions;
export type RunOptions = SandboxExecOptions;

export interface SandboxCreateOptions {
  /** Fields of the request as the API names them. The options below go before them. */
  readonly body?: Record<string, unknown>;
  /** One of `Sandbox.templates()`. Without a template or an image, the server's default template. */
  readonly template?: string;
  readonly image?: string;
  readonly size?: string;
  /** With `memoryMb` or `memoryGb`, an alternative to `size`. */
  readonly cpu?: number;
  readonly memoryMb?: number;
  readonly memoryGb?: number;
  readonly name?: string;
  /** Variables that every command in the sandbox gets. */
  readonly env?: Record<string, string>;
  readonly metadata?: Record<string, unknown>;
  readonly client?: Client;
  readonly options?: RequestOptions;
}

export type CreateSandboxOptions = SandboxCreateOptions;

export interface SandboxExecOptions {
  readonly cwd?: string;
  readonly env?: Record<string, string>;
  /** Whole seconds after which the service stops the command (its default is 60). The request waits at least that
   * long, unless `options` has a `timeout`. */
  readonly timeoutSeconds?: number;
  readonly options?: RequestOptions;
}

export interface SandboxActivityPage {
  readonly activity: Record<string, unknown>[];
  readonly cursor: string | null;
}

export interface SandboxTemplatesCatalog {
  readonly templates: unknown[];
  readonly sizes: unknown[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function unwrapSandboxRecord(payload: unknown, fallbackId = ""): Record<string, unknown> {
  if (isRecord(payload) && isRecord(payload.sandbox)) {
    return { ...payload.sandbox };
  }
  if (isRecord(payload)) {
    return { ...payload };
  }
  return fallbackId ? { id: fallbackId } : {};
}

function commandResult(payload: unknown, sandboxId: string): ExecResult {
  const answer = readExecAnswer(payload);
  if (answer.ended) return answer.result;
  const target = `sandbox ${sandboxId}`;
  if (answer.failure !== undefined) {
    throw new CommandFailedError(`${target}: the service failed while the command ran: ${answer.failure}`, answer.result);
  }
  if (!answer.started) {
    throw new SandboxError(`${target}: the server did not answer with the output of a command. Check the base URL.`);
  }
  throw new CommandIncompleteError(
    `${target}: the answer ended before the exit status, so the command may not have run to its end`,
    answer.result,
  );
}

function normalizeActivityPage(payload: unknown): SandboxActivityPage {
  if (!isRecord(payload)) {
    return { activity: [], cursor: null };
  }
  const rawEntries = payload.activity ?? payload.items ?? payload.entries ?? [];
  const entries: Record<string, unknown>[] = Array.isArray(rawEntries)
    ? rawEntries.map((e) => (isRecord(e) ? { ...e } : { message: String(e) }))
    : [];
  const cursorRaw = payload.cursor ?? payload.next_cursor ?? null;
  return {
    activity: entries,
    cursor: cursorRaw == null ? null : String(cursorRaw),
  };
}

/** Whether a refusal is about a hibernated sandbox. The text of others, such as a full workspace, can name hibernation
 * too, so the state in the answer decides when there is one. */
function isHibernated(status: number, body: unknown, message: string): boolean {
  if (status !== 409) return false;
  const refusal = isRecord(body) && isRecord(body.error) ? body.error : body;
  const detail = isRecord(refusal) ? refusal.detail : undefined;
  if (isRecord(detail) && detail.state) return detail.state === "hibernated";
  return message.toLowerCase().includes("is hibernated");
}

function mapApiError(err: unknown, target: string): Error {
  const refusal = insecureHttpCause(err);
  if (refusal) return refusal; // keeps its code
  if (err instanceof SandboxError) return err;
  if (err instanceof APIConnectionError) return new SandboxConnectionError(`${target}: ${err.message}`);
  if (err instanceof NotFoundError || (err instanceof APIError && err.status === 404)) {
    return new SandboxNotFoundError(`${target}: ${err.message}`);
  }
  if (err instanceof APIError && isHibernated(err.status, err.body, err.message)) {
    return new SandboxHibernatedError(`${target}: ${err.message}`);
  }
  const msg = err instanceof Error ? err.message : String(err);
  return new SandboxError(`${target}: ${msg}`);
}

function validateCount(count: number): number {
  if (!Number.isInteger(count) || count < 1 || count > 10) {
    throw new RangeError("count must be an integer between 1 and 10");
  }
  return count;
}

export interface SandboxTransportLike {
  request(
    method: string,
    path: string,
    args?: { query?: Record<string, unknown>; body?: unknown; unwrap?: string | null; decode?: "auto" },
    options?: RequestOptions,
  ): Promise<unknown>;
}

function timeoutOf(client: SandboxTransportLike): number | undefined {
  if (client instanceof BearerSandboxTransport) return client.timeout;
  return client instanceof Client ? client.transport.config.timeout : undefined;
}

export class Sandboxes {
  private readonly _client: SandboxTransportLike;

  /** Without `client`, the address and the credentials are those of `new FutureAGIClient()`. */
  constructor(client?: SandboxTransportLike) {
    this._client = client ?? new FutureAGIClient().sandboxes["_api"]._client;
  }

  private _raw(
    method: string,
    path: string,
    args: { query?: Record<string, unknown>; body?: unknown } = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    return this._client.request(method, path, { ...args, unwrap: null }, options);
  }

  async list(params: { limit?: number; cursor?: string } = {}, options?: RequestOptions): Promise<Record<string, unknown>> {
    const query: Record<string, unknown> = {};
    if (params.limit !== undefined) query.limit = params.limit;
    if (params.cursor !== undefined) query.cursor = params.cursor;
    const res = await this._raw("GET", "/workspace/sandboxes", { query }, options);
    return isRecord(res) ? { ...res } : { sandboxes: [] };
  }

  async get(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw("GET", `/workspace/sandboxes/${encodeURIComponent(sandboxId)}`, {}, options);
    return unwrapSandboxRecord(res, sandboxId);
  }

  async create(params: Omit<SandboxCreateOptions, "client" | "options"> = {}, options?: RequestOptions): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = params.body ? { ...params.body } : {};
    if (params.template !== undefined) body.template = params.template;
    if (params.image !== undefined) body.image = params.image;
    if (params.size !== undefined) body.size = params.size;
    if (params.name !== undefined) body.name = params.name;
    if (params.env !== undefined) body.envs = { ...params.env };
    if (params.metadata !== undefined) body.metadata = { ...params.metadata };
    const limits: Record<string, unknown> = {};
    if (params.cpu !== undefined) limits.cpus = params.cpu;
    if (params.memoryMb !== undefined) limits.memoryMb = Math.trunc(params.memoryMb);
    else if (params.memoryGb !== undefined) limits.memoryMb = Math.round(params.memoryGb * 1024);
    if (Object.keys(limits).length > 0) body.limits = limits;
    const res = await this._raw("POST", "/workspace/sandboxes", { body }, options);
    return unwrapSandboxRecord(res);
  }

  async exec(sandboxId: string, command: string, params: SandboxExecOptions = {}): Promise<ExecResult> {
    const body: Record<string, unknown> = { command };
    if (params.cwd !== undefined) body.cwd = params.cwd;
    if (params.env !== undefined) body.env = { ...params.env };
    if (params.timeoutSeconds !== undefined) body.timeoutSeconds = params.timeoutSeconds;
    const res = await this._client.request(
      "POST",
      `/workspace/sandboxes/${encodeURIComponent(sandboxId)}/exec`,
      { body, unwrap: null, decode: "auto" },
      execOptions(timeoutOf(this._client), params.options, params.timeoutSeconds),
    );
    return commandResult(res, sandboxId);
  }

  async delete(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw("DELETE", `/workspace/sandboxes/${encodeURIComponent(sandboxId)}`, {}, options);
    return isRecord(res) ? unwrapSandboxRecord(res) : { id: sandboxId, deleted: true };
  }

  async activity(
    sandboxId: string,
    params: { cursor?: string; limit?: number } = {},
    options?: RequestOptions,
  ): Promise<SandboxActivityPage> {
    const query: Record<string, unknown> = {};
    if (params.cursor !== undefined) query.cursor = params.cursor;
    if (params.limit !== undefined) query.limit = params.limit;
    const res = await this._raw(
      "GET",
      `/workspace/sandboxes/${encodeURIComponent(sandboxId)}/activity`,
      { query },
      options,
    );
    const page = normalizeActivityPage(res);
    // Newest first, and a server may send more than it was asked for.
    return params.limit ? { ...page, activity: page.activity.slice(0, params.limit) } : page;
  }

  async snapshotsCreate(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "POST",
      `/workspace/sandboxes/${encodeURIComponent(sandboxId)}/snapshots`,
      { body: {} },
      options,
    );
    if (isRecord(res) && isRecord(res.snapshot)) return { ...res.snapshot };
    return isRecord(res) ? { ...res } : {};
  }

  async snapshotsList(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>[]> {
    const res = await this._raw(
      "GET",
      `/workspace/sandboxes/${encodeURIComponent(sandboxId)}/snapshots`,
      {},
      options,
    );
    if (isRecord(res) && Array.isArray(res.snapshots)) {
      return res.snapshots.filter(isRecord).map((s) => ({ ...s }));
    }
    return [];
  }

  async snapshotsRestore(
    sandboxId: string,
    snapshotId: string,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "POST",
      `/workspace/sandboxes/${encodeURIComponent(sandboxId)}/snapshots/${encodeURIComponent(snapshotId)}/restore`,
      { body: {} },
      options,
    );
    return unwrapSandboxRecord(res);
  }

  async hibernate(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "POST",
      `/workspace/sandboxes/${encodeURIComponent(sandboxId)}/hibernate`,
      { body: {} },
      options,
    );
    return isRecord(res) ? unwrapSandboxRecord(res) : { id: sandboxId, state: "hibernated" };
  }

  pause(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this.hibernate(sandboxId, options);
  }

  async resume(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "POST",
      `/workspace/sandboxes/${encodeURIComponent(sandboxId)}/resume`,
      { body: {} },
      options,
    );
    return isRecord(res) ? unwrapSandboxRecord(res) : { id: sandboxId, state: "active" };
  }

  async settings(options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw("GET", "/workspace/sandboxes/settings", {}, options);
    return isRecord(res) ? { ...res } : {};
  }

  async templates(options?: RequestOptions): Promise<SandboxTemplatesCatalog> {
    const payload = await this.settings(options);
    const source = isRecord(payload.caps) ? payload.caps : payload;
    return {
      templates: Array.isArray(source.templates) ? [...source.templates] : [],
      sizes: Array.isArray(source.sizes) ? [...source.sizes] : [],
    };
  }
}

export class Sandbox {
  public readonly id: string;
  public readonly info: Record<string, unknown>;
  private readonly _sandboxes: Sandboxes;

  constructor(sandboxId: string, sandboxes: Sandboxes, info?: Record<string, unknown>) {
    this.id = sandboxId;
    this._sandboxes = sandboxes;
    this.info = info ? { ...info } : { id: sandboxId };
  }

  static async create(params: SandboxCreateOptions = {}): Promise<Sandbox> {
    const api = new Sandboxes(params.client);
    try {
      const record = await api.create(params, params.options);
      const id = String(record.id ?? record.sandbox_id ?? "");
      if (!id) throw new SandboxError("sandbox create returned no id");
      return new Sandbox(id, api, record);
    } catch (err) {
      throw mapApiError(err, "sandbox create");
    }
  }

  static async connect(
    sandboxId: string,
    params: { client?: Client; options?: RequestOptions } = {},
  ): Promise<Sandbox> {
    const api = new Sandboxes(params.client);
    try {
      const record = await api.get(sandboxId, params.options);
      return new Sandbox(sandboxId, api, record);
    } catch (err) {
      throw mapApiError(err, `sandbox ${sandboxId}`);
    }
  }

  static async templates(params: { client?: Client; options?: RequestOptions } = {}): Promise<SandboxTemplatesCatalog> {
    const api = new Sandboxes(params.client);
    try {
      return await api.templates(params.options);
    } catch (err) {
      throw mapApiError(err, "sandbox templates");
    }
  }

  async exec(command: string, params: SandboxExecOptions = {}): Promise<ExecResult> {
    try {
      return await this._sandboxes.exec(this.id, command, params);
    } catch (err) {
      throw mapApiError(err, `sandbox ${this.id}`);
    }
  }

  async logs(params: { cursor?: string; limit?: number } = {}, options?: RequestOptions): Promise<SandboxActivityPage> {
    try {
      return await this._sandboxes.activity(this.id, params, options);
    } catch (err) {
      throw mapApiError(err, `sandbox ${this.id}`);
    }
  }

  /** Create `count` (1 to 10) new sandboxes from `snapshotId`, or take a fresh snapshot first. When one of them fails,
   * the error's `copies` holds those that were made: use or delete them. */
  async fork(
    snapshotId?: string,
    params: { count?: number; options?: RequestOptions } = {},
  ): Promise<Sandbox[]> {
    const n = validateCount(params.count ?? 1);
    let snapId = snapshotId;
    if (!snapId) {
      try {
        const snap = await this._sandboxes.snapshotsCreate(this.id, params.options);
        snapId = String(snap.id ?? snap.snapshot_id ?? "");
        if (!snapId) throw new SandboxError(`sandbox ${this.id}: snapshot creation returned no id`);
      } catch (err) {
        throw mapApiError(err, `sandbox ${this.id}`);
      }
    }
    const copies: Sandbox[] = [];
    try {
      for (let i = 0; i < n; i++) {
        const restored = await this._sandboxes.snapshotsRestore(this.id, snapId, params.options);
        const newId = String(restored.id ?? restored.sandbox_id ?? "");
        if (!newId) throw new SandboxError(`sandbox ${this.id}, snapshot ${snapId}: the restore returned no id`);
        copies.push(new Sandbox(newId, this._sandboxes, restored));
      }
      return copies;
    } catch (err) {
      const failure = mapApiError(err, `sandbox ${this.id}, snapshot ${snapId}`);
      if (failure instanceof SandboxError && copies.length > 0) {
        const ids = copies.map((copy) => copy.id).join(", ");
        failure.message += ` (made before: ${copies.length} of ${n} copies, still running: ${ids})`;
        failure.copies = copies;
      }
      throw failure;
    }
  }

  async hibernate(options?: RequestOptions): Promise<Record<string, unknown>> {
    try {
      return await this._sandboxes.hibernate(this.id, options);
    } catch (err) {
      throw mapApiError(err, `sandbox ${this.id}`);
    }
  }

  pause(options?: RequestOptions): Promise<Record<string, unknown>> {
    return this.hibernate(options);
  }

  async resume(options?: RequestOptions): Promise<Record<string, unknown>> {
    try {
      return await this._sandboxes.resume(this.id, options);
    } catch (err) {
      throw mapApiError(err, `sandbox ${this.id}`);
    }
  }

  async delete(options?: RequestOptions): Promise<Record<string, unknown>> {
    try {
      return await this._sandboxes.delete(this.id, options);
    } catch (err) {
      throw mapApiError(err, `sandbox ${this.id}`);
    }
  }

  get commands(): { run: (command: string, params?: SandboxExecOptions) => Promise<ExecResult> } {
    return {
      run: (command: string, params: SandboxExecOptions = {}) => this.exec(command, params),
    };
  }

  terminate(options?: RequestOptions): Promise<Record<string, unknown>> {
    return this.delete(options);
  }

  async close(): Promise<void> {
    await this.delete();
  }
}

const _asyncDisposeSymbol = (Symbol as { readonly asyncDispose?: symbol }).asyncDispose;
if (typeof _asyncDisposeSymbol === "symbol") {
  Object.defineProperty(Sandbox.prototype, _asyncDisposeSymbol, {
    value: async function (this: Sandbox): Promise<void> {
      await this.delete();
    },
    configurable: true,
  });
}

export interface FutureAGIClientConfig {
  readonly apiKey?: string;
  readonly secretKey?: string;
  readonly auth?: Auth;
  readonly baseUrl?: string;
  readonly platformBaseUrl?: string;
  readonly platformToken?: string;
  readonly workspaceId?: string;
  readonly organizationId?: string;
  readonly allowCustomBaseUrl?: boolean;
  readonly allowInsecureHttp?: boolean;
  readonly extraHeaders?: Record<string, string>;
  readonly defaultHeaders?: Record<string, string>;
  readonly timeout?: number;
  readonly maxRetries?: number;
  readonly fetch?: FetchLike;
}

function isLoopbackOrigin(url: string): boolean {
  try {
    const host = new URL(url).hostname.toLowerCase();
    return host === "localhost" || host === "127.0.0.1" || host === "::1" || host === "[::1]";
  } catch {
    return false;
  }
}

/** The address of the sandbox API: what the caller passed, else what the environment names. A platform (`baseUrl`,
 * `FI_BASE_URL`) serves it under `/omega/api`. */
function resolveSandboxBaseUrl(config: FutureAGIClientConfig): string | undefined {
  const env = typeof process !== "undefined" ? process.env : {};
  const sources = [
    [config.platformBaseUrl, config.baseUrl],
    [env.FI_PLATFORM_BASE_URL, undefined],
    [env.OMEGA_BASE_URL, env.FI_BASE_URL],
  ];
  for (const [sandboxUrl, platformUrl] of sources) {
    if (sandboxUrl?.trim()) return sandboxUrl.trim().replace(/\/+$/, "");
    if (platformUrl?.trim()) {
      const cleaned = platformUrl.trim().replace(/\/+$/, "");
      return cleaned.endsWith("/omega/api") ? cleaned : `${cleaned}/omega/api`;
    }
  }
  return undefined;
}

const MAX_REDIRECTS = 5;
const MAX_TIMER = 2 ** 31 - 1;

/** The target of a redirect from `from`, when it is on the same origin. */
function withinOrigin(from: URL, location: string | null): URL | undefined {
  if (!location) return undefined;
  try {
    const target = new URL(location, from);
    return target.origin === from.origin ? target : undefined;
  } catch {
    return undefined;
  }
}

class BearerSandboxTransport implements SandboxTransportLike {
  private readonly _baseUrl: string;
  private readonly _token: string;
  private readonly _workspaceId?: string;
  private readonly _organizationId?: string;
  private readonly _extraHeaders: Record<string, string>;
  private readonly _allowInsecureHttp?: boolean;
  readonly timeout?: number;
  private readonly _maxRetries: number;
  private readonly _fetch: FetchLike;

  constructor(opts: {
    baseUrl: string;
    token: string;
    workspaceId?: string;
    organizationId?: string;
    extraHeaders?: Record<string, string>;
    allowInsecureHttp?: boolean;
    timeout?: number;
    maxRetries?: number;
    fetch?: FetchLike;
  }) {
    this._allowInsecureHttp = opts.allowInsecureHttp;
    this.timeout = opts.timeout;
    this._maxRetries = opts.maxRetries ?? 2;
    this._baseUrl = opts.baseUrl.replace(/\/+$/, "");
    this._token = opts.token;
    this._workspaceId = opts.workspaceId;
    this._organizationId = opts.organizationId;
    this._extraHeaders = { ...(opts.extraHeaders ?? {}) };
    const fetchImpl = opts.fetch ?? (typeof fetch === "function" ? fetch : undefined);
    if (!fetchImpl) {
      throw new Error("no global fetch: pass `fetch` in FutureAGIClientConfig");
    }
    this._fetch = fetchImpl;
    // A printed client shows no credentials.
    for (const name of ["_token", "_extraHeaders"]) {
      Object.defineProperty(this, name, { enumerable: false });
    }
  }

  async request(
    method: string,
    path: string,
    args: { query?: Record<string, unknown>; body?: unknown; unwrap?: string | null; decode?: "auto" } = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    const url = new URL(`${this._baseUrl}/${path.replace(/^\/+/, "")}`);
    if (args.query) {
      for (const [key, value] of Object.entries(args.query)) {
        if (value !== undefined && value !== null) {
          url.searchParams.set(key, String(value));
        }
      }
    }
    const headers: Record<string, string> = {
      ...this._extraHeaders,
      Authorization: `Bearer ${this._token}`,
      ...(options?.idempotencyKey === undefined ? {} : { "Idempotency-Key": options.idempotencyKey }),
      ...(options?.headers ?? {}),
    };
    if (this._workspaceId) headers["x-omega-workspace"] = this._workspaceId;
    if (this._organizationId) headers["x-omega-org"] = this._organizationId;

    let body: string | undefined;
    if (args.body !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(args.body);
    }

    for (const [name, value] of Object.entries(headers)) {
      if (/[\0\r\n]|[^\0-\xff]/.test(String(value).trim())) {
        throw new SandboxError(`The value of the header '${name}' holds a character that a header cannot carry, such as a line break`);
      }
    }

    // The token goes to this origin only: over plain http by opt-in, as for every keyed request, and not to the target
    // of a redirect that leaves it.
    plainHttpRoute(url.toString(), true, this._allowInsecureHttp);
    const timeout = Math.ceil(options?.timeout ?? this.timeout ?? 0);
    const maxRetries = options?.maxRetries ?? this._maxRetries;
    let target = url;
    let res: Response;
    let text: string;
    let redirects = 0;
    let attempt = 0;
    for (;;) {
      // Timers take 31 bits: a longer limit, like Infinity, is none.
      const signal = timeout > 0 && timeout <= MAX_TIMER ? AbortSignal.timeout(timeout) : undefined;
      try {
        res = await this._fetch(target.toString(), {
          method,
          headers,
          body,
          redirect: "manual",
          ...(signal ? { signal } : {}),
        });
        text = await res.text();
      } catch (err) {
        const wait = retryDelay(method, null, null, attempt, maxRetries);
        if (wait !== null) {
          await sleep(wait);
          attempt += 1;
          continue;
        }
        let reason = err instanceof Error ? (err.cause instanceof Error ? err.cause.message : err.message) : String(err);
        // The runtime repeats a header value that it refuses.
        for (const value of Object.values(headers)) {
          if (value) reason = reason.split(value).join("[REDACTED]");
        }
        throw new SandboxConnectionError(`${method} ${url.origin}: ${reason}`);
      }
      if (res.type !== "opaqueredirect" && (res.status < 300 || res.status >= 400)) {
        const wait = retryDelay(method, res.status, res.headers.get("retry-after"), attempt, maxRetries);
        if (wait === null) break;
        await sleep(wait);
        attempt += 1;
        continue;
      }
      const next = withinOrigin(target, res.headers.get("location"));
      if (method !== "GET" || !next || redirects >= MAX_REDIRECTS) {
        throw new SandboxError(`${url.origin} answered with a redirect, which is not followed; check platformBaseUrl`);
      }
      target = next;
      redirects += 1;
    }
    if (res.ok && args.decode === "auto" && !(res.headers.get("content-type") ?? "").includes("json")) return text;
    let parsed: unknown = {};
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        parsed = { detail: text };
      }
    }
    if (!res.ok) {
      const msg = isRecord(parsed) && typeof parsed.detail === "string"
        ? parsed.detail
        : isRecord(parsed) && typeof parsed.message === "string"
          ? parsed.message
          : text || `HTTP ${res.status}`;
      if (res.status === 404) {
        throw new SandboxNotFoundError(msg);
      }
      if (isHibernated(res.status, parsed, msg)) {
        throw new SandboxHibernatedError(msg);
      }
      throw new SandboxError(msg);
    }
    return parsed;
  }
}

export class FutureAGISandboxes {
  private readonly _api: Sandboxes;

  constructor(api: Sandboxes) {
    this._api = api;
  }

  async create(params: Omit<SandboxCreateOptions, "client"> = {}): Promise<Sandbox> {
    try {
      const record = await this._api.create(params, params.options);
      const id = String(record.id ?? record.sandbox_id ?? "");
      if (!id) throw new SandboxError("sandbox create returned no id");
      return new Sandbox(id, this._api, record);
    } catch (err) {
      throw mapApiError(err, "sandbox create");
    }
  }

  async connect(sandboxId: string, options?: RequestOptions): Promise<Sandbox> {
    try {
      const record = await this._api.get(sandboxId, options);
      return new Sandbox(sandboxId, this._api, record);
    } catch (err) {
      throw mapApiError(err, `sandbox ${sandboxId}`);
    }
  }

  list(params: { limit?: number; cursor?: string } = {}, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._api.list(params, options);
  }

  get(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._api.get(sandboxId, options);
  }

  exec(sandboxId: string, command: string, params: SandboxExecOptions = {}): Promise<ExecResult> {
    return this._api.exec(sandboxId, command, params);
  }

  delete(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._api.delete(sandboxId, options);
  }

  activity(
    sandboxId: string,
    params: { cursor?: string; limit?: number } = {},
    options?: RequestOptions,
  ): Promise<SandboxActivityPage> {
    return this._api.activity(sandboxId, params, options);
  }

  snapshotsCreate(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._api.snapshotsCreate(sandboxId, options);
  }

  snapshotsList(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>[]> {
    return this._api.snapshotsList(sandboxId, options);
  }

  snapshotsRestore(sandboxId: string, snapshotId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._api.snapshotsRestore(sandboxId, snapshotId, options);
  }

  hibernate(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._api.hibernate(sandboxId, options);
  }

  pause(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._api.pause(sandboxId, options);
  }

  resume(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._api.resume(sandboxId, options);
  }

  settings(options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._api.settings(options);
  }

  templates(options?: RequestOptions): Promise<SandboxTemplatesCatalog> {
    return this._api.templates(options);
  }
}

export class FutureAGIClient {
  public readonly sandboxes: FutureAGISandboxes;
  public readonly platform?: Client;

  constructor(config: FutureAGIClientConfig = {}) {
    const env = typeof process !== "undefined" ? process.env : {};
    const hasExplicitKeys = Boolean(config.apiKey || config.secretKey || config.auth);
    const hasEnvKeys = Boolean(env.FI_API_KEY && env.FI_SECRET_KEY);
    const resolvedToken =
      config.platformToken?.trim() ?? (!hasExplicitKeys && !hasEnvKeys ? (env.FUTUREAGI_OMEGA_API_KEY ?? "").trim() || undefined : undefined);

    const workspaceId = config.workspaceId ?? ((env.FI_WORKSPACE_ID ?? "").trim() || undefined);
    const organizationId = config.organizationId ?? ((env.FI_ORGANIZATION_ID ?? "").trim() || undefined);
    const sandboxBaseUrl = resolveSandboxBaseUrl(config);

    if (resolvedToken) {
      if (!sandboxBaseUrl) {
        throw new SandboxError(
          "missing_base_url: set platformBaseUrl or OMEGA_BASE_URL / FI_PLATFORM_BASE_URL",
        );
      }
      if (!config.allowCustomBaseUrl && !isLoopbackOrigin(sandboxBaseUrl)) {
        throw new SandboxError(
          "allowCustomBaseUrl: true is required to send platformToken to a non-loopback origin",
        );
      }
      const transport = new BearerSandboxTransport({
        baseUrl: sandboxBaseUrl,
        token: resolvedToken,
        workspaceId,
        organizationId,
        extraHeaders: { ...(config.defaultHeaders ?? {}), ...(config.extraHeaders ?? {}) },
        allowInsecureHttp: config.allowInsecureHttp,
        timeout: config.timeout,
        maxRetries: config.maxRetries,
        fetch: config.fetch,
      });
      this.sandboxes = new FutureAGISandboxes(new Sandboxes(transport));
      return;
    }

    const defaultHeaders: Record<string, string> = {
      ...(config.defaultHeaders ?? {}),
      ...(config.extraHeaders ?? {}),
    };
    if (organizationId && !defaultHeaders["X-Organization-Id"]) {
      defaultHeaders["X-Organization-Id"] = organizationId;
    }

    const sharedOpts = {
      workspaceId,
      timeout: config.timeout,
      maxRetries: config.maxRetries,
      allowInsecureHttp: config.allowInsecureHttp,
      fetch: config.fetch,
      defaultHeaders: Object.keys(defaultHeaders).length > 0 ? defaultHeaders : undefined,
    };

    const clientConfig: ClientConfig = config.auth
      ? { auth: config.auth, baseUrl: config.baseUrl, ...sharedOpts }
      : { apiKey: config.apiKey, secretKey: config.secretKey, baseUrl: config.baseUrl, ...sharedOpts };

    this.platform = new Client(clientConfig);

    const platformUrl = this.platform.transport.config.baseUrl;
    const baseUrl = sandboxBaseUrl ?? `${platformUrl}/omega/api`;
    const sandboxTransport =
      baseUrl !== platformUrl
        ? new Client(
            config.auth
              ? { auth: config.auth, baseUrl, ...sharedOpts }
              : { apiKey: config.apiKey, secretKey: config.secretKey, baseUrl, ...sharedOpts },
          )
        : this.platform;

    this.sandboxes = new FutureAGISandboxes(new Sandboxes(sandboxTransport));
  }
}
