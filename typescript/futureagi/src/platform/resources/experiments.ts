// Hand-written additions to `client.experiments`.
//
// Provides typed run sources, the `ExperimentRun` handle (`wait`, `rows`,
// `stats`, `evalStats`, `download`, `stop`/`cancel`, `rerun`, `rerunCells`,
// `compare`, `addEval`, `runEvaluations`), and `client.experiments.run(...)`.

import { ExperimentsResource } from "./base";
import { RequestOptions } from "../transport";

export type ExperimentType = "llm" | "tts" | "stt" | "image";

export const EXPERIMENT_TERMINAL = new Set<string>([
  "completed",
  "complete",
  "failed",
  "error",
  "stopped",
  "cancelled",
  "canceled",
  "partial",
]);

export interface PromptSourceInput {
  readonly kind?: "prompt";
  readonly promptId: string;
  readonly promptVersion: string;
  readonly model: string | Record<string, unknown>;
  readonly name?: string;
  readonly modelParams?: Record<string, unknown>;
  readonly configuration?: Record<string, unknown>;
  readonly outputFormat?: string;
}

export interface AgentSourceInput {
  readonly kind?: "agent";
  readonly agentId: string;
  readonly agentVersion: string;
  readonly name?: string;
}

export interface InlineMessagesSourceInput {
  readonly kind?: "messages";
  readonly messages: ReadonlyArray<Record<string, unknown>>;
  readonly model: string | Record<string, unknown>;
  readonly name?: string;
  readonly modelParams?: Record<string, unknown>;
  readonly configuration?: Record<string, unknown>;
  readonly outputFormat?: string;
  readonly voiceInputColumnId?: string;
}

export interface HttpSourceInput {
  readonly kind?: "http";
  readonly url: string;
  readonly method?: string;
  readonly headers?: Record<string, string>;
  readonly bodyTemplate?: unknown;
  readonly outputPath?: string;
  readonly streaming?: boolean;
  readonly audio?: Record<string, unknown>;
  readonly variableMapping?: Record<string, unknown>;
  readonly name?: string;
}

export interface A2ASourceInput {
  readonly kind?: "a2a";
  readonly cardUrl: string;
  readonly card?: Record<string, unknown>;
  readonly skillId?: string;
  readonly textColumn?: string;
  readonly dataColumns?: ReadonlyArray<string>;
  readonly contextColumn?: string;
  readonly auth?: Record<string, unknown>;
  readonly name?: string;
}

export interface McpToolSourceInput {
  readonly kind?: "mcp_tool";
  readonly server: string;
  readonly tool: string;
  readonly arguments?: Record<string, unknown>;
  readonly sideEffects?: string;
  readonly name?: string;
}

export interface VoiceSourceInput {
  readonly kind?: "voice";
  readonly agentDefinitionId: string;
  readonly scenarioId?: string;
  readonly variableMapping?: Record<string, unknown>;
  readonly name?: string;
}

export interface HarnessSourceInput {
  readonly kind?: "harness";
  readonly harnessConfig?: Record<string, unknown>;
  readonly name?: string;
}

export type ExperimentSource =
  | PromptSourceInput
  | AgentSourceInput
  | InlineMessagesSourceInput
  | HttpSourceInput
  | A2ASourceInput
  | McpToolSourceInput
  | VoiceSourceInput
  | HarnessSourceInput
  | Record<string, unknown>;

export interface EvalMetricInput {
  readonly templateId: string;
  readonly name: string;
  readonly config?: Record<string, unknown>;
  readonly model?: string;
  readonly errorLocalizer?: boolean;
  readonly kbId?: string | null;
  readonly compositeWeightOverrides?: Record<string, unknown> | null;
}

export type ExperimentEvalInput = EvalMetricInput | Record<string, unknown>;

export interface ExperimentWaitOptions {
  readonly timeoutMs?: number;
  readonly pollIntervalMs?: number;
  readonly onPoll?: (run: ExperimentRun) => void;
  readonly options?: RequestOptions;
  readonly sleep?: (ms: number) => Promise<void>;
}

export interface ExperimentRunParams {
  readonly name: string;
  readonly datasetId: string;
  readonly sources: ReadonlyArray<ExperimentSource>;
  readonly evaluations: ReadonlyArray<ExperimentEvalInput>;
  readonly experimentType?: ExperimentType;
  readonly columnId?: string;
  readonly rowIds?: ReadonlyArray<string>;
  readonly splitIds?: ReadonlyArray<string>;
  readonly sample?: number | Record<string, unknown>;
  readonly trials?: number;
  readonly limits?: Record<string, unknown>;
  readonly errorPolicy?: string | Record<string, unknown>;
  readonly startFromExperimentId?: string;
  readonly datasetVersionId?: string;
  readonly wait?: boolean;
  readonly timeoutMs?: number;
  readonly pollIntervalMs?: number;
  readonly onPoll?: (run: ExperimentRun) => void;
  readonly options?: RequestOptions;
}

export interface ExperimentRunFields {
  readonly id: string;
  readonly experimentId: string;
  readonly runId: string;
  readonly name: string;
  readonly status: string;
  readonly datasetId: string;
  readonly snapshotDatasetId: string | null;
  readonly experimentType: string;
  readonly workflowId: string | null;
  readonly message: string;
  readonly raw: Record<string, unknown>;
}

export function promptSource(input: PromptSourceInput): PromptSourceInput {
  return { ...input, kind: "prompt" };
}

export function agentSource(input: AgentSourceInput): AgentSourceInput {
  return { ...input, kind: "agent" };
}

export function inlineMessagesSource(input: InlineMessagesSourceInput): InlineMessagesSourceInput {
  return { ...input, kind: "messages" };
}

export function httpSource(input: HttpSourceInput): HttpSourceInput {
  return { ...input, kind: "http" };
}

export function a2aSource(input: A2ASourceInput): A2ASourceInput {
  return { ...input, kind: "a2a" };
}

export function mcpToolSource(input: McpToolSourceInput): McpToolSourceInput {
  return { ...input, kind: "mcp_tool" };
}

export function voiceSource(input: VoiceSourceInput): VoiceSourceInput {
  return { ...input, kind: "voice" };
}

export function harnessSource(input: HarnessSourceInput): HarnessSourceInput {
  return { ...input, kind: "harness" };
}

export function evalMetric(input: EvalMetricInput): EvalMetricInput {
  return { ...input };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function extractResult(payload: unknown): unknown {
  if (isRecord(payload) && "result" in payload) {
    return payload.result;
  }
  return payload;
}

function serializeSource(source: ExperimentSource): Record<string, unknown> {
  if (!isRecord(source)) {
    throw new TypeError("Experiment source must be an object");
  }
  if ("agentId" in source && "agentVersion" in source) {
    const out: Record<string, unknown> = {
      agent_id: source.agentId,
      agent_version: source.agentVersion,
    };
    if (source.name) out.name = source.name;
    return out;
  }
  if ("promptId" in source && "promptVersion" in source) {
    const out: Record<string, unknown> = {
      prompt_id: source.promptId,
      prompt_version: source.promptVersion,
      model: source.model,
      model_params: source.modelParams ?? {},
      configuration: source.configuration ?? {},
      output_format: source.outputFormat ?? "string",
    };
    if (source.name) out.name = source.name;
    return out;
  }
  if ("messages" in source && Array.isArray(source.messages)) {
    const out: Record<string, unknown> = {
      messages: source.messages,
      model: source.model,
      model_params: source.modelParams ?? source.model_params ?? {},
      configuration: source.configuration ?? {},
      output_format: source.outputFormat ?? source.output_format ?? "string",
    };
    if (source.name) out.name = source.name;
    const voiceCol = source.voiceInputColumnId ?? source.voice_input_column_id;
    if (voiceCol) out.voice_input_column_id = voiceCol;
    return out;
  }
  if ("cardUrl" in source) {
    const a2a: Record<string, unknown> = { card_url: source.cardUrl };
    if (source.card !== undefined) a2a.card = source.card;
    if (source.skillId !== undefined) a2a.skill_id = source.skillId;
    if (source.textColumn !== undefined) a2a.text_column = source.textColumn;
    if (Array.isArray(source.dataColumns)) a2a.data_columns = [...source.dataColumns];
    if (source.contextColumn !== undefined) a2a.context_column = source.contextColumn;
    if (source.auth !== undefined) a2a.auth = source.auth;
    const out: Record<string, unknown> = { target_type: "a2a", a2a };
    if (source.name) out.name = source.name;
    return out;
  }
  if ("server" in source && "tool" in source) {
    const out: Record<string, unknown> = {
      target_type: "mcp_tool",
      mcp_tool: {
        server: source.server,
        tool: source.tool,
        arguments: source.arguments ?? {},
        side_effects: source.sideEffects ?? "stubs",
      },
    };
    if (source.name) out.name = source.name;
    return out;
  }
  if ("agentDefinitionId" in source) {
    const httpCfg: Record<string, unknown> = {
      protocol: "voice",
      agent_definition_id: source.agentDefinitionId,
    };
    if (source.scenarioId !== undefined) httpCfg.scenario_id = source.scenarioId;
    const out: Record<string, unknown> = {
      target_type: "http",
      http: httpCfg,
      variable_mapping: source.variableMapping ?? {},
    };
    if (source.name) out.name = source.name;
    return out;
  }
  if ("harnessConfig" in source || source.kind === "harness") {
    const out: Record<string, unknown> = {
      target_type: "harness",
      harness_config: (source as HarnessSourceInput).harnessConfig ?? {},
    };
    if (source.name) out.name = source.name;
    return out;
  }
  if ("url" in source && typeof source.url === "string") {
    const httpSrc = source as unknown as HttpSourceInput;
    const httpCfg: Record<string, unknown> = {
      url: httpSrc.url,
      method: (typeof httpSrc.method === "string" ? httpSrc.method : "POST").toUpperCase(),
      headers: httpSrc.headers ?? {},
      streaming: Boolean(httpSrc.streaming),
    };
    if (httpSrc.bodyTemplate !== undefined) httpCfg.body_template = httpSrc.bodyTemplate;
    if (httpSrc.outputPath !== undefined) httpCfg.output_path = httpSrc.outputPath;
    if (httpSrc.audio !== undefined) httpCfg.audio = httpSrc.audio;
    const out: Record<string, unknown> = {
      target_type: "http",
      http: httpCfg,
      variable_mapping: httpSrc.variableMapping ?? {},
    };
    if (httpSrc.name) out.name = httpSrc.name;
    return out;
  }
  return { ...source };
}

function serializeEval(metric: ExperimentEvalInput): Record<string, unknown> {
  if (!isRecord(metric)) {
    throw new TypeError("Evaluation metric must be an object");
  }
  if ("templateId" in metric) {
    const out: Record<string, unknown> = {
      template_id: metric.templateId,
      name: metric.name,
      config: metric.config ?? {},
      model: metric.model ?? "",
      error_localizer: Boolean(metric.errorLocalizer),
    };
    if (metric.kbId !== undefined && metric.kbId !== null) out.kb_id = metric.kbId;
    if (metric.compositeWeightOverrides !== undefined && metric.compositeWeightOverrides !== null) {
      out.composite_weight_overrides = metric.compositeWeightOverrides;
    }
    return out;
  }
  return { ...metric };
}

function parseExperimentFields(
  payload: unknown,
  fallbackName = "",
  fallbackDatasetId = "",
): ExperimentRunFields {
  const data = extractResult(payload);
  if (isRecord(data)) {
    const expId = String(data.experiment_id ?? data.id ?? "");
    // Keep runId empty when omitted so refresh()/wait() never overwrites a real runId with experimentId.
    const runId = data.run_id ? String(data.run_id) : "";
    return {
      id: expId,
      experimentId: expId,
      runId,
      name: String(data.name ?? fallbackName),
      status: String(data.status ?? ""),
      datasetId: String(data.dataset_id ?? fallbackDatasetId),
      snapshotDatasetId: data.snapshot_dataset_id ? String(data.snapshot_dataset_id) : null,
      experimentType: String(data.experiment_type ?? "llm"),
      workflowId: data.workflow_id ? String(data.workflow_id) : null,
      message: String(data.message ?? ""),
      raw: { ...data },
    };
  }
  const plainId =
    typeof data === "string" && data.trim() && !data.includes(" ") && !data.includes("/")
      ? data.trim()
      : "";
  return {
    id: plainId,
    experimentId: plainId,
    runId: "",
    name: fallbackName,
    status: "started",
    datasetId: fallbackDatasetId,
    snapshotDatasetId: null,
    experimentType: "llm",
    workflowId: null,
    message: data == null ? "" : String(data),
    raw: { result: data },
  };
}

function extractListItems(payload: unknown): Record<string, unknown>[] {
  const data = extractResult(payload);
  if (Array.isArray(data)) {
    return data.filter(isRecord);
  }
  if (isRecord(data)) {
    for (const key of ["results", "experiments", "items", "data"]) {
      const val = data[key];
      if (Array.isArray(val)) return val.filter(isRecord);
    }
  }
  return [];
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export class ExperimentRun {
  public id!: string;
  public experimentId!: string;
  public runId!: string;
  public name!: string;
  public status!: string;
  public datasetId!: string;
  public snapshotDatasetId!: string | null;
  public experimentType!: string;
  public workflowId!: string | null;
  public message!: string;
  public raw!: Record<string, unknown>;

  private readonly _resource: Experiments;

  constructor(resource: Experiments, fields: ExperimentRunFields) {
    this._resource = resource;
    this._apply(fields);
  }

  private _apply(fields: ExperimentRunFields): void {
    const prevRunId = this.runId || "";
    this.id = fields.id || fields.experimentId;
    this.experimentId = this.id;
    this.runId = fields.runId || prevRunId || "";
    this.name = fields.name;
    this.status = fields.status;
    this.datasetId = fields.datasetId;
    this.snapshotDatasetId = fields.snapshotDatasetId;
    this.experimentType = fields.experimentType;
    this.workflowId = fields.workflowId;
    this.message = fields.message;
    this.raw = { ...fields.raw };
  }

  get isTerminal(): boolean {
    return Boolean(this.status) && EXPERIMENT_TERMINAL.has(this.status.trim().toLowerCase());
  }

  async refresh(options?: RequestOptions): Promise<this> {
    const detail = await this._resource._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(this.experimentId)}/`,
      {},
      options,
    );
    const parsed = parseExperimentFields(detail, this.name, this.datasetId);
    this._apply({
      ...parsed,
      id: parsed.id || this.id,
      experimentId: parsed.experimentId || this.experimentId,
      runId: parsed.runId || this.runId,
    });
    return this;
  }

  async wait(params: ExperimentWaitOptions = {}): Promise<this> {
    const timeoutMs = params.timeoutMs ?? 600_000;
    const pollIntervalMs = params.pollIntervalMs ?? 2_000;
    const sleep = params.sleep ?? defaultSleep;
    if (timeoutMs <= 0 || pollIntervalMs <= 0) {
      throw new RangeError("timeoutMs and pollIntervalMs must be positive");
    }
    const deadline = Date.now() + timeoutMs;
    while (true) {
      await this.refresh(params.options);
      params.onPoll?.(this);
      if (this.isTerminal) {
        return this;
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        throw new Error(
          `experiment ${this.experimentId} did not finish within ${timeoutMs}ms (last status: ${this.status || "unknown"})`,
        );
      }
      await sleep(Math.min(pollIntervalMs, remaining));
    }
  }

  rows(params: { page?: number; pageSize?: number; rowId?: string } = {}, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._resource.rows(this.experimentId, params, options);
  }

  stats(options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._resource.stats(this.experimentId, options);
  }

  evalStats(evaluationId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._resource.evalStats(this.experimentId, evaluationId, options);
  }

  download(options?: RequestOptions): Promise<Uint8Array> {
    return this._resource.download(this.experimentId, options);
  }

  async stop(options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._resource.stop(this.experimentId, options);
    this.status = "stopped";
    return res;
  }

  cancel(options?: RequestOptions): Promise<Record<string, unknown>> {
    return this.stop(options);
  }

  rerun(
    params: {
      name?: string;
      wait?: boolean;
      timeoutMs?: number;
      pollIntervalMs?: number;
      returnHandle?: boolean;
      sleep?: (ms: number) => Promise<void>;
      extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown> | ExperimentRun> {
    return this._resource.rerun(this.experimentId, params, options);
  }

  rerunCells(
    params: { sourceIds?: ReadonlyArray<string>; cells?: Record<string, ReadonlyArray<string>> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._resource.rerunCells(this.experimentId, params, options);
  }

  compare(
    params: { compareExperimentIds?: ReadonlyArray<string>; extra?: Record<string, unknown> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._resource.compare(this.experimentId, params, options);
  }

  addEval(metric: ExperimentEvalInput, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._resource.addEval(this.experimentId, metric, options);
  }

  runEvaluations(evaluationIds?: ReadonlyArray<string>, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._resource.runEvaluations(this.experimentId, evaluationIds, options);
  }

}

/** `client.experiments`: generated `experiments.*` methods plus `ExperimentRun` workflows. */
export class Experiments extends ExperimentsResource {
  /** @internal */
  _raw(
    method: string,
    path: string,
    args: { query?: Record<string, unknown>; body?: unknown; decode?: "json" | "text" | "auto" | "bytes" } = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    return this._t.raw(method, path, { ...args, unwrap: null }, options);
  }

  async run(params: ExperimentRunParams): Promise<ExperimentRun> {
    if (!params.sources || params.sources.length === 0) {
      throw new Error("At least one experiment source is required.");
    }
    if (!params.evaluations || params.evaluations.length === 0) {
      throw new Error("At least one evaluation metric is required.");
    }
    const body: Record<string, unknown> = {
      name: params.name,
      dataset_id: params.datasetId,
      experiment_type: params.experimentType ?? "llm",
      prompt_config: params.sources.map(serializeSource),
      user_eval_metrics: params.evaluations.map(serializeEval),
    };
    if (params.columnId !== undefined) {
      body.column_id = params.columnId;
    }
    if (params.rowIds !== undefined) body.row_ids = [...params.rowIds];
    if (params.splitIds !== undefined) body.split_ids = [...params.splitIds];
    if (params.sample !== undefined) body.sample = params.sample;
    if (params.trials !== undefined) body.trials = params.trials;
    if (params.limits !== undefined) body.limits = params.limits;
    if (params.errorPolicy !== undefined) body.error_policy = params.errorPolicy;
    if (params.startFromExperimentId !== undefined) body.start_from_experiment_id = params.startFromExperimentId;
    if (params.datasetVersionId !== undefined) body.dataset_version_id = params.datasetVersionId;

    const raw = await this._raw("POST", "/model-hub/experiments/v2/", { body }, params.options);
    let fields = parseExperimentFields(raw, params.name, params.datasetId);

    if (!fields.id) {
      const listing = await this._raw(
        "GET",
        "/model-hub/experiments/v2/list/",
        { query: { dataset_id: params.datasetId, search: params.name } },
        params.options,
      );
      for (const item of extractListItems(listing)) {
        if (item.name === params.name && (item.id || item.experiment_id)) {
          const expId = String(item.id ?? item.experiment_id);
          fields = {
            ...fields,
            id: expId,
            experimentId: expId,
            runId: String(item.run_id ?? expId),
            status: item.status ? String(item.status) : fields.status,
          };
          break;
        }
      }
    }

    const handle = new ExperimentRun(this, fields);
    if (params.wait) {
      if (!handle.experimentId) {
        throw new Error(`Experiment '${params.name}' started without an experiment_id; cannot wait.`);
      }
      await handle.wait({
        timeoutMs: params.timeoutMs,
        pollIntervalMs: params.pollIntervalMs,
        onPoll: params.onPoll,
        options: params.options,
      });
    }
    return handle;
  }

  async open(experimentId: string, options?: RequestOptions): Promise<ExperimentRun> {
    const handle = new ExperimentRun(this, {
      id: experimentId,
      experimentId,
      runId: "",
      name: "",
      status: "",
      datasetId: "",
      snapshotDatasetId: null,
      experimentType: "llm",
      workflowId: null,
      message: "",
      raw: {},
    });
    return handle.refresh(options);
  }

  async rows(
    experimentId: string,
    params: { page?: number; pageSize?: number; rowId?: string } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const path = params.rowId
      ? `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/rows/${encodeURIComponent(params.rowId)}/`
      : `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/rows/`;
    const query = params.rowId
      ? undefined
      : { page: params.page ?? 1, page_size: params.pageSize ?? 50 };
    const res = await this._raw("GET", path, { query }, options);
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async stats(experimentId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/stats/`,
      {},
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async evalStats(
    experimentId: string,
    evaluationId: string,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/evaluations/${encodeURIComponent(evaluationId)}/stats/`,
      {},
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async download(experimentId: string, options?: RequestOptions): Promise<Uint8Array> {
    const res = await this._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/download/`,
      { decode: "bytes" },
      options,
    );
    if (res instanceof Uint8Array) return res;
    if (typeof res === "string") return new TextEncoder().encode(res);
    return new TextEncoder().encode(JSON.stringify(res));
  }

  async stop(experimentId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/stop/`,
      { body: {} },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  cancel(experimentId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this.stop(experimentId, options);
  }

  async delete(experimentIds: ReadonlyArray<string>, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "DELETE",
      "/model-hub/experiments/v2/delete/",
      { body: { experiment_ids: [...experimentIds] } },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async rerun(
    experimentId: string,
    params: {
      name?: string;
      wait?: boolean;
      timeoutMs?: number;
      pollIntervalMs?: number;
      returnHandle?: boolean;
      sleep?: (ms: number) => Promise<void>;
      extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown> | ExperimentRun> {
    const body: Record<string, unknown> = { experiment_id: experimentId, ...(params.extra ?? {}) };
    if (params.name !== undefined) body.name = params.name;
    const res = await this._raw("POST", "/model-hub/experiments/v2/re-run/", { body }, options);
    if (params.wait || params.returnHandle) {
      const parsed = parseExperimentFields(res, params.name ?? "");
      const handle = new ExperimentRun(this, {
        ...parsed,
        id: parsed.id || experimentId,
        experimentId: parsed.experimentId || experimentId,
      });
      if (params.wait) {
        await handle.wait({
          timeoutMs: params.timeoutMs,
          pollIntervalMs: params.pollIntervalMs,
          sleep: params.sleep,
          options,
        });
      }
      return handle;
    }
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async rerunCells(
    experimentId: string,
    params: { sourceIds?: ReadonlyArray<string>; cells?: Record<string, ReadonlyArray<string>> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = {};
    if (params.sourceIds !== undefined) body.source_ids = [...params.sourceIds];
    if (params.cells !== undefined) body.cells = params.cells;
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/rerun-cells/`,
      { body },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async compare(
    experimentId: string,
    params: { compareExperimentIds?: ReadonlyArray<string>; extra?: Record<string, unknown> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { ...(params.extra ?? {}) };
    if (params.compareExperimentIds !== undefined) {
      body.experiment_ids = [...params.compareExperimentIds];
    }
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/compare-experiments/`,
      { body },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async addEval(
    experimentId: string,
    metric: ExperimentEvalInput,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/${encodeURIComponent(experimentId)}/add-eval/`,
      { body: serializeEval(metric) },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async runEvaluations(
    experimentId: string,
    evaluationIds?: ReadonlyArray<string>,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = {};
    if (evaluationIds !== undefined) body.evaluation_ids = [...evaluationIds];
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/${encodeURIComponent(experimentId)}/run-evaluations/`,
      { body },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async createTraceRun(
    datasetId: string,
    params: {
      readonly name?: string;
      readonly traceIds?: ReadonlyArray<string>;
      readonly evaluations?: ReadonlyArray<ExperimentEvalInput>;
      readonly extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { ...(params.extra ?? {}) };
    if (params.name !== undefined) body.name = params.name;
    if (params.traceIds !== undefined) body.trace_ids = [...params.traceIds];
    if (params.evaluations?.length) body.user_eval_metrics = params.evaluations.map(serializeEval);
    const res = await this._raw(
      "POST",
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/trace-runs/`,
      { body },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async quickTest(
    datasetId: string,
    params: {
      readonly sources: ReadonlyArray<ExperimentSource>;
      readonly evaluations?: ReadonlyArray<ExperimentEvalInput>;
      readonly rowId?: string;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<ExperimentRun> {
    const body: Record<string, unknown> = {
      prompt_config: params.sources.map(serializeSource),
      ...(params.extra ?? {}),
    };
    if (params.evaluations?.length) body.user_eval_metrics = params.evaluations.map(serializeEval);
    if (params.rowId !== undefined) body.row_id = params.rowId;
    const res = await this._raw(
      "POST",
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/quick-tests/`,
      { body },
      options,
    );
    return new ExperimentRun(this, parseExperimentFields(res, "", datasetId));
  }

  async carryOverPreview(
    params: {
      readonly startFromExperimentId: string;
      readonly datasetId: string;
      readonly sources: ReadonlyArray<ExperimentSource>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "POST",
      "/model-hub/experiments/v2/carry-over-preview/",
      {
        body: {
          start_from_experiment_id: params.startFromExperimentId,
          dataset_id: params.datasetId,
          prompt_config: params.sources.map(serializeSource),
          ...(params.extra ?? {}),
        },
      },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async addVariant(
    experimentId: string,
    params: {
      readonly sources: ReadonlyArray<ExperimentSource>;
      readonly evaluations?: ReadonlyArray<ExperimentEvalInput>;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly returnHandle?: boolean;
      readonly sleep?: (ms: number) => Promise<void>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown> | ExperimentRun> {
    const body: Record<string, unknown> = {
      append_only: true,
      prompt_config: params.sources.map(serializeSource),
      ...(params.extra ?? {}),
    };
    if (params.evaluations?.length) body.user_eval_metrics = params.evaluations.map(serializeEval);
    const res = await this._raw(
      "PUT",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/`,
      { body },
      options,
    );
    if (params.wait || params.returnHandle) {
      const parsed = parseExperimentFields(res);
      const handle = new ExperimentRun(this, {
        ...parsed,
        id: parsed.id || experimentId,
        experimentId: parsed.experimentId || experimentId,
      });
      if (params.wait) {
        await handle.wait({
          timeoutMs: params.timeoutMs,
          pollIntervalMs: params.pollIntervalMs,
          sleep: params.sleep,
          options,
        });
      }
      return handle;
    }
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async createRun(
    experimentId: string,
    params: {
      readonly sources?: ReadonlyArray<ExperimentSource>;
      readonly extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<ExperimentRun> {
    const body: Record<string, unknown> = { ...(params.extra ?? {}) };
    if (params.sources) body.prompt_config = params.sources.map(serializeSource);
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/runs/`,
      { body },
      options,
    );
    const parsed = parseExperimentFields(res);
    return new ExperimentRun(this, {
      ...parsed,
      id: parsed.id || experimentId,
      experimentId: parsed.experimentId || experimentId,
    });
  }

  async resume(
    experimentId: string,
    paramsOrOptions?:
      | RequestOptions
      | {
          readonly wait?: boolean;
          readonly timeoutMs?: number;
          readonly pollIntervalMs?: number;
          readonly returnHandle?: boolean;
          readonly sleep?: (ms: number) => Promise<void>;
          readonly options?: RequestOptions;
        },
    maybeOptions?: RequestOptions,
  ): Promise<Record<string, unknown> | ExperimentRun> {
    const hasWaitOpts =
      paramsOrOptions !== undefined &&
      ("wait" in paramsOrOptions || "returnHandle" in paramsOrOptions || "timeoutMs" in paramsOrOptions);
    const waitParams = hasWaitOpts
      ? (paramsOrOptions as {
          readonly wait?: boolean;
          readonly timeoutMs?: number;
          readonly pollIntervalMs?: number;
          readonly returnHandle?: boolean;
          readonly sleep?: (ms: number) => Promise<void>;
          readonly options?: RequestOptions;
        })
      : undefined;
    const options = maybeOptions ?? waitParams?.options ?? (hasWaitOpts ? undefined : (paramsOrOptions as RequestOptions | undefined));
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/resume/`,
      { body: {} },
      options,
    );
    if (waitParams?.wait || waitParams?.returnHandle) {
      const parsed = parseExperimentFields(res);
      const handle = new ExperimentRun(this, {
        ...parsed,
        id: parsed.id || experimentId,
        experimentId: parsed.experimentId || experimentId,
      });
      if (waitParams.wait) {
        await handle.wait({
          timeoutMs: waitParams.timeoutMs,
          pollIntervalMs: waitParams.pollIntervalMs,
          sleep: waitParams.sleep,
          options,
        });
      }
      return handle;
    }
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async runControl(experimentId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/run-control/`,
      {},
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async controlRun(
    runId: string,
    action: string,
    extra: Record<string, unknown> = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "POST",
      `/model-hub/r4/runs/${encodeURIComponent(runId)}/control/`,
      { body: { action, ...extra } },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async getSchedule(experimentId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/schedule/`,
      {},
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async setSchedule(
    experimentId: string,
    params: {
      readonly frequency: string;
      readonly time?: string;
      readonly weekday?: number | string;
      readonly timezone?: string;
      readonly threshold?: number;
      readonly notificationEmails?: ReadonlyArray<string>;
      readonly webhookUrl?: string;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = {
      frequency: params.frequency,
      timezone: params.timezone ?? "UTC",
      ...(params.extra ?? {}),
    };
    if (params.time !== undefined) body.time = params.time;
    if (params.weekday !== undefined) body.weekday = params.weekday;
    if (params.threshold !== undefined) body.threshold = params.threshold;
    if (params.notificationEmails !== undefined) body.notification_emails = [...params.notificationEmails];
    if (params.webhookUrl !== undefined) body.webhook_url = params.webhookUrl;
    const res = await this._raw(
      "PUT",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/schedule/`,
      { body },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async recordRun(
    experimentId: string,
    runId: string,
    payload: {
      readonly items?: ReadonlyArray<Record<string, unknown>>;
      readonly outputs?: ReadonlyArray<Record<string, unknown>>;
      readonly scores?: ReadonlyArray<Record<string, unknown>>;
      readonly judgements?: ReadonlyArray<Record<string, unknown>>;
      readonly status?: string;
      readonly metadata?: Record<string, unknown>;
      readonly [key: string]: unknown;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { ...payload };
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/runs/${encodeURIComponent(runId)}/record/`,
      { body },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async uploadResults(
    items: ReadonlyArray<Record<string, unknown>>,
    params: {
      readonly datasetId?: string;
      readonly name?: string;
      readonly runId?: string;
      readonly datasetVersionId?: string;
      readonly expectedItems?: number;
      readonly batchSize?: number;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const batchSize = params.batchSize ?? 100;
    if (!Number.isInteger(batchSize) || batchSize < 1 || batchSize > 100) {
      throw new Error("batchSize must be an integer between 1 and 100");
    }
    let targetRunId = (params.runId ?? "").trim();
    let targetExpId = "";
    if (!targetRunId) {
      if (!params.datasetId || !params.name) {
        throw new Error("datasetId and name are required when runId is not provided");
      }
      const createBody: Record<string, unknown> = {
        dataset_id: params.datasetId,
        name: params.name,
        expected_items: params.expectedItems ?? items.length,
      };
      if (params.datasetVersionId) {
        createBody.dataset_version_id = params.datasetVersionId;
      }
      const createdRes = await this._raw(
        "POST",
        "/model-hub/experiment-runs/",
        { body: createBody },
        options,
      );
      const created = extractResult(createdRes);
      if (isRecord(created)) {
        targetRunId = String(created.run_id ?? created.id ?? "").trim();
        targetExpId = String(created.experiment_id ?? created.id ?? "").trim();
      }
      if (!targetRunId) {
        throw new Error("Server created experiment run without returning run_id");
      }
    }
    let batchCount = 0;
    for (let i = 0; i < items.length; i += batchSize) {
      const batch = items.slice(i, i + batchSize);
      await this._raw(
        "POST",
        `/model-hub/experiment-runs/${encodeURIComponent(targetRunId)}/results/`,
        { body: { items: batch } },
        options,
      );
      batchCount += 1;
    }
    const out: Record<string, unknown> = {
      run_id: targetRunId,
      uploaded_count: items.length,
      batch_count: batchCount,
    };
    if (targetExpId) {
      out.experiment_id = targetExpId;
    }
    if (params.wait) {
      const handle = await this.open(targetExpId || targetRunId, options);
      await handle.wait({
        timeoutMs: params.timeoutMs,
        pollIntervalMs: params.pollIntervalMs,
        options,
      });
      out.status = handle.status;
      out.experiment = handle.raw;
    }
    return out;
  }

  async pairwiseJudge(
    experimentId: string,
    params: {
      readonly candidateA?: string;
      readonly candidateB?: string;
      readonly judgeTemplateId?: string;
      readonly model?: string;
      readonly criteria?: string;
      readonly rowIds?: ReadonlyArray<string>;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly [key: string]: unknown;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const {
      candidateA,
      candidateB,
      judgeTemplateId,
      model,
      criteria,
      rowIds,
      wait,
      timeoutMs = 600_000,
      pollIntervalMs = 2_000,
      ...rest
    } = params;
    const body: Record<string, unknown> = { ...rest };
    if (candidateA !== undefined) body.candidate_a = candidateA;
    if (candidateB !== undefined) body.candidate_b = candidateB;
    if (judgeTemplateId !== undefined) body.judge_template_id = judgeTemplateId;
    if (model !== undefined) body.model = model;
    if (criteria !== undefined) body.criteria = criteria;
    if (rowIds !== undefined) body.row_ids = [...rowIds];
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/pairwise/judges/`,
      { body },
      options,
    );
    const data = extractResult(res);
    let out: Record<string, unknown> = isRecord(data) ? { ...data } : { result: data };
    if (wait) {
      const jobId = String(out.job_id ?? out.id ?? "").trim();
      if (jobId) {
        const deadline = Date.now() + timeoutMs;
        const terminalStates = new Set(["completed", "complete", "succeeded", "success", "failed", "error", "canceled", "cancelled", "stopped"]);
        while (!terminalStates.has(String(out.status ?? out.state ?? "").trim().toLowerCase())) {
          if (Date.now() >= deadline) {
            throw new Error(`Pairwise judge job ${jobId} did not finish within ${timeoutMs}ms`);
          }
          await new Promise((resolve) => setTimeout(resolve, Math.min(pollIntervalMs, Math.max(0, deadline - Date.now()))));
          out = await this.getPairwiseJudge(experimentId, jobId, options);
        }
      }
    }
    return out;
  }

  async getPairwiseJudge(
    experimentId: string,
    jobId: string,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/pairwise/judges/${encodeURIComponent(jobId)}/`,
      {},
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async cancelPairwiseJudge(
    experimentId: string,
    jobId: string,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/pairwise/judges/${encodeURIComponent(jobId)}/cancel/`,
      { body: {} },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async pairwiseSummary(
    experimentId: string,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/pairwise/summary/`,
      {},
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async startReview(
    datasetId: string,
    params: {
      readonly name: string;
      readonly experimentId?: string;
      readonly rowIds?: ReadonlyArray<string>;
      readonly reviewerIds?: ReadonlyArray<string>;
      readonly instructions?: string;
      readonly [key: string]: unknown;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const { name, experimentId, rowIds, reviewerIds, instructions, ...rest } = params;
    const body: Record<string, unknown> = { name, ...rest };
    if (experimentId !== undefined) body.experiment_id = experimentId;
    if (rowIds !== undefined) body.row_ids = [...rowIds];
    if (reviewerIds !== undefined) body.reviewer_ids = [...reviewerIds];
    if (instructions !== undefined) body.instructions = instructions;
    const res = await this._raw(
      "POST",
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/result-reviews/`,
      { body },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async listReviews(
    datasetId: string,
    params: { readonly experimentId?: string } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>[]> {
    const query: Record<string, string> = {};
    if (params.experimentId) query.experiment_id = params.experimentId;
    const res = await this._raw(
      "GET",
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/result-reviews/`,
      { query: Object.keys(query).length ? query : undefined },
      options,
    );
    return extractListItems(extractResult(res));
  }

}
