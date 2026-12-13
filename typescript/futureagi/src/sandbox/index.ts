// TypeScript Sandbox client built on the shared `@future-agi/sdk` platform transport.

import { APIError, Client, NotFoundError, RequestOptions } from "../platform";

export class SandboxError extends Error {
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

export interface ExecResult {
  readonly stdout: string;
  readonly stderr: string;
  readonly exitCode: number;
  readonly raw: Record<string, unknown>;
}

export interface SandboxCreateOptions {
  readonly template?: string;
  readonly image?: string;
  readonly size?: string;
  readonly cpu?: number;
  readonly memoryMb?: number;
  readonly memoryGb?: number;
  readonly name?: string;
  readonly env?: Record<string, string>;
  readonly metadata?: Record<string, unknown>;
  readonly client?: Client;
  readonly options?: RequestOptions;
}

export interface SandboxExecOptions {
  readonly cwd?: string;
  readonly env?: Record<string, string>;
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

function parseExecResult(payload: unknown): ExecResult {
  if (!isRecord(payload)) {
    return { stdout: payload == null ? "" : String(payload), stderr: "", exitCode: 0, raw: {} };
  }
  const rawExit = payload.exit_code ?? payload.exitCode ?? payload.code ?? 0;
  const parsedExit = Number(rawExit);
  return {
    stdout: String(payload.stdout ?? ""),
    stderr: String(payload.stderr ?? ""),
    exitCode: Number.isFinite(parsedExit) ? parsedExit : 0,
    raw: { ...payload },
  };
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

function mapApiError(err: unknown, target: string): SandboxError {
  if (err instanceof SandboxError) return err;
  if (err instanceof NotFoundError || (err instanceof APIError && err.status === 404)) {
    return new SandboxNotFoundError(`${target}: ${err.message}`);
  }
  if (err instanceof APIError && err.status === 409 && err.message.toLowerCase().includes("hibernat")) {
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

export class Sandboxes {
  private readonly _client: Client;

  constructor(client?: Client) {
    this._client = client ?? new Client();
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
    const body: Record<string, unknown> = {};
    body.template = params.template ?? "python";
    if (params.image !== undefined) body.image = params.image;
    if (params.size !== undefined) body.size = params.size;
    if (params.name !== undefined) body.name = params.name;
    if (params.env !== undefined) body.env = { ...params.env };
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
    const res = await this._raw(
      "POST",
      `/workspace/sandboxes/${encodeURIComponent(sandboxId)}/exec`,
      { body },
      params.options,
    );
    return parseExecResult(res);
  }

  async delete(sandboxId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw("DELETE", `/workspace/sandboxes/${encodeURIComponent(sandboxId)}`, {}, options);
    return isRecord(res) ? { ...res } : { id: sandboxId, deleted: true };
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
    return normalizeActivityPage(res);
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
    return isRecord(res) ? { ...res } : { id: sandboxId, status: "hibernated" };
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
    return isRecord(res) ? { ...res } : { id: sandboxId, status: "running" };
  }

  async settings(options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw("GET", "/workspace/sandboxes/settings", {}, options);
    return isRecord(res) ? { ...res } : {};
  }

  async templates(options?: RequestOptions): Promise<SandboxTemplatesCatalog> {
    const payload = await this.settings(options);
    const source = isRecord(payload.capabilities) ? payload.capabilities : payload;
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

  static templates(params: { client?: Client; options?: RequestOptions } = {}): Promise<SandboxTemplatesCatalog> {
    return new Sandboxes(params.client).templates(params.options);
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
        copies.push(new Sandbox(newId, this._sandboxes, restored));
      }
      return copies;
    } catch (err) {
      throw mapApiError(err, `sandbox ${this.id}, snapshot ${snapId}`);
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

  terminate(options?: RequestOptions): Promise<Record<string, unknown>> {
    return this.delete(options);
  }
}
