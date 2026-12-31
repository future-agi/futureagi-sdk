// Hand-written additions to `client.experiments`.
//
// Provides typed run sources, the `ExperimentRun` handle (`wait`, `rows`,
// `stats`, `evalStats`, `download`, `stop`/`cancel`, `rerun`, `rerunCells`,
// `compare`, `addEval`, `runEvaluations`), external runs, pairwise judges,
// result reviews, and `client.experiments.run(...)`.

import { v4 as uuidv4 } from "uuid";
import { ExperimentsResource } from "./base";
import { RequestOptions } from "../transport";
import { asList, oneList } from "../../utils/lists";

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

/** Inline messages source for tts, stt, and image experiments; llm uses promptSource. */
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
  readonly headers?: Record<string, string> | ReadonlyArray<Record<string, unknown>>;
  readonly bodyTemplate?: unknown;
  readonly outputPath?: string;
  readonly streaming?: boolean;
  readonly audio?: string | Record<string, unknown>;
  readonly variableMapping?: Record<string, unknown>;
  readonly timeoutSeconds?: number;
  readonly name?: string;
}

export interface A2ASourceInput {
  readonly kind?: "a2a";
  readonly cardUrl?: string;
  readonly card_url?: string;
  readonly card?: Record<string, unknown>;
  readonly skillId?: string;
  readonly skill_id?: string;
  readonly textColumn?: string;
  readonly text_column?: string;
  readonly dataColumns?: ReadonlyArray<string>;
  readonly data_columns?: ReadonlyArray<string>;
  readonly contextColumn?: string;
  readonly context_column?: string;
  readonly auth?: Record<string, unknown>;
  readonly name?: string;
}

export interface McpToolSourceInput {
  readonly kind?: "mcp_tool";
  readonly server: string | Record<string, unknown>;
  readonly tool: string;
  readonly arguments?: Record<string, unknown>;
  readonly sideEffects?: string;
  readonly auth?: Record<string, unknown>;
  readonly headers?: Record<string, string> | ReadonlyArray<Record<string, unknown>>;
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
  readonly pinnedVersionId?: string;
  readonly evalType?: string;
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
  readonly description?: string;
  readonly columnId?: string;
  readonly rowIds?: ReadonlyArray<string>;
  readonly splitIds?: ReadonlyArray<string>;
  readonly sample?: number | Record<string, unknown>;
  readonly trials?: number;
  readonly maxConcurrency?: number;
  readonly limits?: Record<string, unknown>;
  readonly errorPolicy?: string | Record<string, unknown>;
  readonly metadata?: Record<string, unknown>;
  readonly record?: boolean;
  readonly startFromExperimentId?: string;
  readonly carryOverFromExperimentId?: string;
  readonly datasetVersionId?: string;
  readonly preview?: boolean;
  readonly dryRun?: boolean;
  readonly noUpload?: boolean;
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

function rejectInlineScores(items: ReadonlyArray<Record<string, unknown>>): void {
  const scoreKeys = ["score", "scores", "passed"] as const;
  items.forEach((item, index) => {
    if (!isRecord(item)) throw new Error("Each uploaded result item requires example_id (or row_id).");
    const present = scoreKeys.filter((key) => key in item);
    if (present.length > 0) {
      throw new Error(
        `uploadResults does not accept inline ${present.join(", ")} fields (row ${index + 1}). To have scores on ` +
          "the platform, create the run with evaluatorMetricIds and call evaluateExternalRun() with the " +
          "evaluatorVersionId of the run and a mapping such as { output: \"output\" }, or send score_refs for these evaluators.",
      );
    }
  });
}

/** A source, as the server takes it, that names a saved prompt or a copy of one. */
function namesPrompt(source: unknown): source is Record<string, unknown> {
  return isRecord(source) && Boolean(source.prompt_id || source.copy_of);
}

/** A source that has messages and no saved prompt. */
function hasOnlyMessages(source: Record<string, unknown>): boolean {
  const { messages } = source;
  return (Array.isArray(messages) ? messages.length > 0 : Boolean(messages)) && !namesPrompt(source);
}

function validateExternalEvaluationScope(
  evaluatorVersionId: string | undefined,
  itemIds: ReadonlyArray<string> | undefined,
  mapping: Record<string, string> | undefined,
): { versionId: string; itemIds?: string[]; mapping?: Record<string, string> } {
  const versionId = String(evaluatorVersionId ?? "").trim();
  const normalizedItemIds = itemIds === undefined ? undefined : asList(itemIds);
  const normalizedMapping = mapping === undefined ? undefined : { ...mapping };
  if (
    !versionId &&
    (!normalizedItemIds ||
      normalizedItemIds.length === 0 ||
      !normalizedMapping ||
      Object.keys(normalizedMapping).length === 0)
  ) {
    throw new Error(
      "evaluatorVersionId is required unless both non-empty itemIds and mapping are provided.",
    );
  }
  return { versionId, itemIds: normalizedItemIds, mapping: normalizedMapping };
}

export function httpSource(input: HttpSourceInput): HttpSourceInput {
  return { ...input, kind: "http" };
}

export function a2aSource(input: A2ASourceInput): A2ASourceInput {
  const cardUrl = input.cardUrl ?? input.card_url;
  const hasUrl = typeof cardUrl === "string" && cardUrl.trim().length > 0;
  const hasCard = isRecord(input.card) && Object.keys(input.card).length > 0;
  if (!hasUrl && !hasCard) {
    throw new Error("a2aSource requires cardUrl (or card_url) or card.");
  }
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

function randomUuid(): string {
  const webCrypto = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto;
  if (webCrypto?.randomUUID) return webCrypto.randomUUID();
  return uuidv4();
}

function extractResult(payload: unknown): unknown {
  if (isRecord(payload) && "result" in payload) {
    return payload.result;
  }
  return payload;
}

function normalizeHttpHeaders(
  headers?: Record<string, unknown> | ReadonlyArray<Record<string, unknown>>,
): Record<string, unknown>[] {
  if (!headers) return [];
  if (Array.isArray(headers)) {
    return headers.map((item) => ({ ...item }));
  }
  if (isRecord(headers)) {
    return Object.entries(headers).map(([k, v]) => ({
      name: String(k),
      value: v == null ? "" : String(v),
    }));
  }
  return [];
}

function normalizeHttpBodyTemplate(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

function normalizeHttpAudio(value: unknown): string | undefined {
  if (value === undefined || value === null) return undefined;
  if (typeof value === "string") return value;
  return "text";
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
  if ("messages" in source && typeof source.messages === "object" && source.messages !== null) {
    const out: Record<string, unknown> = {
      messages: asList<unknown>(source.messages),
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
  if (
    "cardUrl" in source ||
    "card_url" in source ||
    ("card" in source && isRecord(source.card)) ||
    source.kind === "a2a"
  ) {
    const raw = source as Record<string, unknown>;
    const a2a: Record<string, unknown> = {};
    const cardUrl = raw.cardUrl ?? raw.card_url;
    if (cardUrl !== undefined) a2a.card_url = cardUrl;
    if (raw.card !== undefined) a2a.card = raw.card;
    const skillId = raw.skillId ?? raw.skill_id;
    if (skillId !== undefined) a2a.skill_id = skillId;
    const textColumn = raw.textColumn ?? raw.text_column;
    if (textColumn !== undefined) a2a.text_column = textColumn;
    const dataColumns = oneList<unknown>({ dataColumns: raw.dataColumns, data_columns: raw.data_columns });
    if (dataColumns !== undefined) a2a.data_columns = dataColumns;
    const contextColumn = raw.contextColumn ?? raw.context_column;
    if (contextColumn !== undefined) a2a.context_column = contextColumn;
    if (raw.auth !== undefined) a2a.auth = raw.auth;
    const out: Record<string, unknown> = { target_type: "a2a", a2a };
    if (raw.name) out.name = raw.name;
    return out;
  }
  if ("server" in source && "tool" in source) {
    const rawServer = source.server;
    const serverCfg =
      typeof rawServer === "string"
        ? { transport: "http", url: rawServer }
        : isRecord(rawServer)
          ? { ...rawServer }
          : rawServer;
    const mcpCfg: Record<string, unknown> = {
      server: serverCfg,
      tool: source.tool,
      arguments: source.arguments ?? {},
      side_effects: source.sideEffects ?? "stubs",
    };
    if (source.auth !== undefined && isRecord(source.auth)) mcpCfg.auth = { ...source.auth };
    if (source.headers !== undefined) {
      mcpCfg.headers = normalizeHttpHeaders(
        source.headers as Record<string, unknown> | ReadonlyArray<Record<string, unknown>>,
      );
    }
    const out: Record<string, unknown> = { target_type: "mcp_tool", mcp_tool: mcpCfg };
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
    const raw = source as Record<string, unknown>;
    const bodyTmpl = raw.bodyTemplate ?? raw.body_template;
    const outPath = raw.outputPath ?? raw.output_path;
    const varMap = raw.variableMapping ?? raw.variable_mapping;
    const timeoutSec = raw.timeoutSeconds ?? raw.timeout_seconds;
    const httpCfg: Record<string, unknown> = {
      url: raw.url,
      method: (typeof raw.method === "string" ? raw.method : "POST").toUpperCase(),
      headers: normalizeHttpHeaders(
        raw.headers as Record<string, unknown> | ReadonlyArray<Record<string, unknown>> | undefined,
      ),
      streaming: Boolean(raw.streaming),
    };
    if (bodyTmpl !== undefined) httpCfg.body_template = normalizeHttpBodyTemplate(bodyTmpl);
    if (typeof outPath === "string") httpCfg.output_path = outPath;
    const normalizedAudio = normalizeHttpAudio(raw.audio);
    if (normalizedAudio !== undefined) httpCfg.audio = normalizedAudio;
    if (typeof timeoutSec === "number") httpCfg.timeout_seconds = Math.trunc(timeoutSec);
    const out: Record<string, unknown> = {
      target_type: "http",
      http: httpCfg,
      variable_mapping: isRecord(varMap) ? { ...varMap } : {},
    };
    if (raw.name) out.name = raw.name;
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
    if (metric.pinnedVersionId !== undefined && metric.pinnedVersionId !== null) {
      out.pinned_version_id = metric.pinnedVersionId;
    }
    if (metric.evalType !== undefined && metric.evalType !== null) {
      out.eval_type = metric.evalType;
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


export interface ExperimentTraceUrlOptions {
  readonly traceId?: string;
  readonly projectId?: string;
  readonly baseUrl?: string;
}

export interface ExperimentOpenOptions extends ExperimentTraceUrlOptions {
  readonly opener?: (url: string) => void | Promise<void>;
}

function validateHttpUrl(url: string): string {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    throw new Error(`Refusing to open invalid URL: ${url}`);
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`Refusing to open non-http(s) URL: ${url}`);
  }
  return url;
}

function resolveUiBaseUrl(resource: unknown, baseUrl?: string): string {
  const explicit = (baseUrl ?? "").trim();
  if (explicit) return explicit.replace(/\/+$/, "");
  const envApp = (typeof process !== "undefined" ? process.env?.FI_APP_URL : undefined)?.trim();
  if (envApp) return envApp.replace(/\/+$/, "");
  const transportBase = (
    resource as { _t?: { config?: { baseUrl?: unknown } } } | null | undefined
  )?._t?.config?.baseUrl;
  if (typeof transportBase === "string" && transportBase.trim()) {
    return transportBase.trim().replace(/\/+$/, "");
  }
  const envBase = (typeof process !== "undefined" ? process.env?.FI_BASE_URL : undefined)?.trim();
  if (envBase) return envBase.replace(/\/+$/, "");
  return "https://app.futureagi.com";
}

function buildExperimentTraceUrl(params: {
  readonly experimentId: string;
  readonly runId: string;
  readonly datasetId: string;
  readonly raw: Record<string, unknown>;
  readonly baseUrl: string;
  readonly traceId?: string;
  readonly projectId?: string;
  readonly explicitBaseUrl?: boolean;
}): string | null {
  const origin = params.baseUrl.trim().replace(/\/+$/, "");
  if (params.traceId !== undefined) {
    const tid = params.traceId.trim();
    if (!tid) return null;
    validateHttpUrl(origin);
    const pid = String(params.projectId ?? params.raw.project_id ?? "").trim();
    if (pid) {
      return `${origin}/dashboard/observe/${encodeURIComponent(pid)}/trace/${encodeURIComponent(tid)}`;
    }
    return `${origin}/dashboard/observe/traces/${encodeURIComponent(tid)}`;
  }

  if (!params.explicitBaseUrl) {
    const rawTraceUrl = params.raw.trace_url ?? params.raw.traces_url;
    if (typeof rawTraceUrl === "string" && rawTraceUrl.trim()) {
      return validateHttpUrl(rawTraceUrl.trim());
    }
  }

  validateHttpUrl(origin);
  if (params.experimentId && params.datasetId) {
    const base = `${origin}/dashboard/develop/experiment/${encodeURIComponent(params.experimentId)}/traces?datasetId=${encodeURIComponent(params.datasetId)}`;
    return params.runId ? `${base}&run=${encodeURIComponent(params.runId)}` : base;
  }
  if (params.datasetId && params.runId) {
    return `${origin}/dashboard/develop/${encodeURIComponent(params.datasetId)}?tab=experiments&run=${encodeURIComponent(params.runId)}`;
  }
  if (!params.explicitBaseUrl) {
    const rawAppUrl = params.raw.app_url;
    if (typeof rawAppUrl === "string" && rawAppUrl.trim()) {
      return validateHttpUrl(rawAppUrl.trim());
    }
  }
  if (params.experimentId) {
    return `${origin}/dashboard/develop/experiment/${encodeURIComponent(params.experimentId)}/traces`;
  }
  if (params.runId) {
    return `${origin}/dashboard/develop/experiment/${encodeURIComponent(params.runId)}/traces`;
  }
  return null;
}

async function openExternalUrl(url: string): Promise<void> {
  const safeUrl = validateHttpUrl(url);
  const platform = typeof process !== "undefined" ? process.platform : "linux";
  let cmd: string;
  let args: string[];
  if (platform === "darwin") {
    cmd = "open";
    args = [safeUrl];
  } else if (platform === "win32") {
    cmd = "rundll32";
    args = ["url.dll,FileProtocolHandler", safeUrl];
  } else {
    cmd = "xdg-open";
    args = [safeUrl];
  }
  // Loaded here, not at the top: the client is also bundled for browsers and edge runtimes. The built package maps this
  // name (without "node:", which bundlers do not map) to an empty module for them, see `postbuild` in package.json. A
  // bundler that reads no such map leaves an import with a `catch` unresolved instead of failing.
  const { spawn } = await import("child_process").catch(() => ({ spawn: undefined }));
  if (!spawn) throw new Error("open() cannot start a browser from this runtime. Give it an `opener` function.");
  const child = spawn(cmd, args, {
    detached: true,
    stdio: "ignore",
    shell: false,
  });
  child.unref();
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

function extractLatestDatasetVersionId(payload: unknown): string | null {
  const result = extractResult(payload);
  if (isRecord(result)) {
    const versions = result.versions;
    if (Array.isArray(versions) && versions.length > 0 && isRecord(versions[0]) && versions[0].id) {
      const vid = String(versions[0].id).trim();
      return vid || null;
    }
    if (result.id && result.version_number !== undefined && result.version_number !== null) {
      const vid = String(result.id).trim();
      return vid || null;
    }
  }
  return null;
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function isUuidString(value: string): boolean {
  return UUID_RE.test(value.trim());
}

function errorStatusAndText(err: unknown): { status: number | null; text: string } {
  let status: number | null = null;
  const parts: string[] = [];
  if (err instanceof Error) {
    parts.push(err.message);
  } else if (err !== null && err !== undefined) {
    parts.push(String(err));
  }
  if (isRecord(err) || (typeof err === "object" && err !== null)) {
    const rec = err as Record<string, unknown>;
    const rawStatus =
      rec.status ??
      rec.statusCode ??
      rec.status_code ??
      (isRecord(rec.response) ? rec.response.status : undefined);
    if (typeof rawStatus === "number" && Number.isFinite(rawStatus)) {
      status = rawStatus;
    }
    if (rec.body !== undefined) {
      try {
        parts.push(typeof rec.body === "string" ? rec.body : JSON.stringify(rec.body));
      } catch {
        parts.push(String(rec.body));
      }
    }
    if (rec.detail !== undefined) {
      parts.push(typeof rec.detail === "string" ? rec.detail : String(rec.detail));
    }
  }
  return { status, text: parts.join(" ").toLowerCase() };
}

function shouldRetryWithLiveSnapshot(err: unknown): boolean {
  const { status, text } = errorStatusAndText(err);
  if (status === 400 && (text.includes("dataset_version_id") || text.includes("dataset_id"))) {
    return true;
  }
  if (status === 409 && text.includes("outside the dataset version")) {
    return true;
  }
  return false;
}

function extractCreatedVersionId(payload: unknown): string | null {
  const result = extractResult(payload);
  if (isRecord(result)) {
    for (const key of ["id", "version_id"] as const) {
      const raw = result[key];
      if (raw !== undefined && raw !== null && String(raw).trim()) {
        return String(raw).trim();
      }
    }
    if (isRecord(result.version) && result.version.id !== undefined && result.version.id !== null) {
      const vid = String(result.version.id).trim();
      if (vid) return vid;
    }
  }
  return null;
}

function extractLiveRowsFromTablePage(
  payload: unknown,
  pageIndex: number,
  pageSize: number,
): { rows: Array<{ rowId: string; values: Record<string, unknown> }>; nextPage: number | null } {
  const data = extractResult(payload);
  if (!isRecord(data)) return { rows: [], nextPage: null };
  const rawCols = Array.isArray(data.column_config)
    ? data.column_config
    : Array.isArray(data.columns)
      ? data.columns
      : [];
  const idToName = new Map<string, string>();
  for (const col of rawCols) {
    if (!isRecord(col)) continue;
    const cid = String(col.id ?? "").trim();
    const cname = String(col.name ?? cid).trim();
    if (cid && cname) idToName.set(cid, cname);
  }
  let rawRows: unknown[] = [];
  for (const key of ["table", "rows", "data", "items"] as const) {
    const val = data[key];
    if (Array.isArray(val)) {
      rawRows = val;
      break;
    }
  }
  const rows: Array<{ rowId: string; values: Record<string, unknown> }> = [];
  for (const raw of rawRows) {
    if (!isRecord(raw)) continue;
    const rowId = String(raw.row_id ?? raw.rowId ?? raw.example_id ?? raw.id ?? "").trim();
    if (!rowId) continue;
    const values: Record<string, unknown> = {};
    const cells = raw.cells;
    if (Array.isArray(cells)) {
      for (const cell of cells) {
        if (!isRecord(cell)) continue;
        const cid = String(cell.column_id ?? cell.columnId ?? "").trim();
        const cname = String(cell.column_name ?? cell.columnName ?? idToName.get(cid) ?? cid).trim();
        if (!cname) continue;
        values[cname] = cell.value ?? cell.cell_value ?? cell.cellValue ?? null;
      }
    } else if (isRecord(cells)) {
      for (const [key, cell] of Object.entries(cells)) {
        const cname = idToName.get(key) ?? key;
        if (isRecord(cell)) {
          const empty = ["value", "cell_value", "cellValue"].some((k) => k in cell) ? null : cell;
          values[cname] = cell.value ?? cell.cell_value ?? cell.cellValue ?? empty;
        } else {
          values[cname] = cell;
        }
      }
    } else if (isRecord(raw.values)) {
      for (const [key, value] of Object.entries(raw.values)) {
        values[idToName.get(key) ?? key] = value;
      }
    } else {
      for (const [key, value] of Object.entries(raw)) {
        if (["id", "row_id", "rowId", "order", "dataset_id", "workspace_id", "row_meta", "rowMeta"].includes(key)) {
          continue;
        }
        const cname = idToName.get(key) ?? key;
        if (isRecord(value) && ("value" in value || "cell_value" in value || "cellValue" in value)) {
          values[cname] = value.value ?? value.cell_value ?? value.cellValue ?? null;
        } else {
          values[cname] = value;
        }
      }
    }
    rows.push({ rowId, values });
  }
  if (rawRows.length === 0) return { rows, nextPage: null };
  const meta = isRecord(data.metadata) ? data.metadata : {};
  const hasMore = meta.has_more ?? data.has_more;
  if (typeof hasMore === "boolean") {
    if (!hasMore) return { rows, nextPage: null };
    if (typeof meta.next_page_index === "number" && meta.next_page_index > pageIndex) {
      return { rows, nextPage: meta.next_page_index };
    }
    return { rows, nextPage: pageIndex + 1 };
  }
  const totalPages = meta.total_pages ?? data.total_pages;
  if (typeof totalPages === "number") {
    return { rows, nextPage: pageIndex + 1 < totalPages ? pageIndex + 1 : null };
  }
  return { rows, nextPage: rawRows.length >= pageSize ? pageIndex + 1 : null };
}

function buildLiveSnapshotItems(
  liveRows: ReadonlyArray<{ rowId: string; values: Record<string, unknown> }>,
  expectedItems: ReadonlyArray<Record<string, unknown>>,
): Record<string, unknown>[] {
  const items: Record<string, unknown>[] = [];
  const seen = new Set<string>();
  for (const row of liveRows) {
    const rid = row.rowId.trim();
    if (!rid || seen.has(rid)) continue;
    seen.add(rid);
    const entry: Record<string, unknown> = { input: { values: { ...row.values } } };
    if (isUuidString(rid)) entry.legacy_row_id = rid;
    else entry.external_id = rid;
    items.push(entry);
    if (items.length >= 10_000) break;
  }
  if (items.length === 0) {
    for (const planned of expectedItems) {
      const exId = String(planned.example_id ?? planned.row_id ?? "").trim();
      if (!exId || seen.has(exId)) continue;
      seen.add(exId);
      const entry: Record<string, unknown> = { input: {} };
      if (isUuidString(exId)) entry.legacy_row_id = exId;
      else entry.external_id = exId;
      items.push(entry);
      if (items.length >= 10_000) break;
    }
  }
  return items;
}

function normalizeRerunCellsList(
  cells?: ReadonlyArray<Record<string, unknown>> | Record<string, ReadonlyArray<string>>,
): Record<string, unknown>[] | undefined {
  if (cells === undefined || cells === null) return undefined;
  if (typeof cells !== "object") {
    throw new TypeError("cells must be a list of { column_id, row_id } or an object of row ids by column id.");
  }
  // One cell on its own, not an object of row ids by column id.
  if (Symbol.iterator in cells || "column_id" in cells) {
    return asList(cells as ReadonlyArray<Record<string, unknown>>).map((item) => ({ ...item }));
  }
  return Object.entries(cells as Record<string, ReadonlyArray<string>>).flatMap(([colId, rids]) =>
    asList(rids).map((rid) => ({ column_id: colId, row_id: String(rid) })),
  );
}

/** The one source that a call can use. More are refused, because only the first would be sent. */
function onlySource(
  method: string,
  sources: ReadonlyArray<ExperimentSource> | undefined,
): Record<string, unknown> | undefined {
  const given = asList(sources ?? []);
  if (given.length > 1) throw new Error(`${method}() takes one source, not ${given.length}.`);
  return given.length === 0 ? undefined : serializeSource(given[0]!);
}

function normalizeQuickTestConfig(
  config: Record<string, unknown> | undefined,
  sources: ReadonlyArray<ExperimentSource> | undefined,
): Record<string, unknown> {
  const first = onlySource("quickTest", sources);
  if (config !== undefined) {
    if (first !== undefined) throw new Error("Give quickTest() either config or sources, not both.");
    return { ...config };
  }
  if (first === undefined) {
    throw new Error("Provide config or at least one source for quickTest.");
  }
  if (first.target_type === "http") {
    return {
      kind: "http",
      http: isRecord(first.http) ? { ...first.http } : {},
      variable_mapping: isRecord(first.variable_mapping) ? { ...first.variable_mapping } : {},
    };
  }
  if (first.target_type === "a2a") {
    return {
      kind: "a2a",
      a2a: isRecord(first.a2a) ? { ...first.a2a } : {},
    };
  }
  if (first.agent_id && first.agent_version) {
    return {
      kind: "agent",
      agent_id: first.agent_id,
      agent_version: first.agent_version,
    };
  }
  const promptVersionId = first.prompt_version ?? first.prompt_version_id;
  if (promptVersionId) {
    const rawModel = first.model;
    let modelSpec: Record<string, unknown>;
    if (isRecord(rawModel)) {
      modelSpec = { ...rawModel };
    } else {
      modelSpec = { id: String(rawModel ?? "") };
      if (isRecord(first.model_params) && Object.keys(first.model_params).length > 0) {
        modelSpec.params = { ...first.model_params };
      }
    }
    return {
      kind: "prompt",
      prompt_version_id: promptVersionId,
      model: modelSpec,
    };
  }
  throw new Error("Cannot derive QuickTestConfig from the supplied source; pass config explicitly.");
}

function normalizeExternalRunResultItem(
  runId: string,
  item: Record<string, unknown>,
): Record<string, unknown> {
  const exampleId = String(item.row_id ?? item.example_id ?? "").trim();
  if (!exampleId) {
    throw new Error("Each uploaded result item requires example_id (or row_id).");
  }
  const trialNumber = Number(item.trial_number ?? 1);
  const receiptKey = String(
    item.receipt_key ?? `${runId}:${exampleId}:${Math.trunc(trialNumber)}`,
  ).slice(0, 255);
  const rawError = item.error;
  const status = String(
    item.status ?? (rawError !== undefined && rawError !== null ? "failed" : "completed"),
  );
  const out: Record<string, unknown> = {
    example_id: exampleId,
    trial_number: Math.trunc(trialNumber),
    receipt_key: receiptKey,
    status,
  };
  if ("output" in item) out.output = item.output;
  if (status !== "completed" && rawError !== undefined && rawError !== null) {
    out.error = rawError;
  }
  for (const optionalKey of [
    "trace_id",
    "root_span_id",
    "latency_ms",
    "token_usage",
    "cost",
    "score_refs",
  ] as const) {
    if (item[optionalKey] !== undefined && item[optionalKey] !== null) {
      out[optionalKey] = item[optionalKey];
    }
  }
  return out;
}

function buildExternalExpectedItems(
  rows: ReadonlyArray<Record<string, unknown>>,
  expectedItems?: number | ReadonlyArray<Record<string, unknown>>,
): Record<string, unknown>[] {
  if (typeof expectedItems === "object" && expectedItems !== null) {
    const identities: Record<string, unknown>[] = [];
    const seen = new Set<string>();
    for (const entry of asList(expectedItems)) {
      const exId = String(entry.example_id ?? entry.row_id ?? "").trim();
      const trial = Math.trunc(Number(entry.trial_number ?? 1));
      if (!exId) throw new Error("Each expectedItems entry requires example_id.");
      const key = `${exId}\0${trial}`;
      if (!seen.has(key)) {
        seen.add(key);
        identities.push({ example_id: exId, trial_number: trial });
      }
    }
    if (identities.length > 0) return identities;
  }
  const identities: Record<string, unknown>[] = [];
  const seen = new Set<string>();
  for (const row of rows) {
    const exId = String(row.example_id ?? row.row_id ?? "").trim();
    const trial = Math.trunc(Number(row.trial_number ?? 1));
    if (!exId) throw new Error("Each uploaded result item requires example_id (or row_id).");
    const key = `${exId}\0${trial}`;
    if (!seen.has(key)) {
      seen.add(key);
      identities.push({ example_id: exId, trial_number: trial });
    }
  }
  if (identities.length === 0) {
    throw new Error("At least one item or expectedItems entry is required to create an experiment run.");
  }
  return identities;
}

/** The filters and evaluator ids of a trace run. `evaluations` is another way to give the ids. */
function traceRunLists(params: {
  readonly filters?: ReadonlyArray<Record<string, unknown>>;
  readonly evaluatorMetricIds?: ReadonlyArray<string>;
  readonly evaluations?: ReadonlyArray<ExperimentEvalInput | string>;
}): { filters?: Record<string, unknown>[]; evaluatorMetricIds: string[] } {
  const metricIds = asList(params.evaluatorMetricIds ?? []);
  const evaluations = asList(params.evaluations ?? []);
  if (metricIds.length > 0 && evaluations.length > 0) {
    throw new Error("Give only one of evaluatorMetricIds and evaluations.");
  }
  for (const ev of evaluations) {
    const metric: Record<string, unknown> = typeof ev === "string" ? { id: ev } : serializeEval(ev);
    const id = metric.evaluator_metric_id ?? metric.id ?? metric.template_id;
    if (!id) throw new Error("Each evaluation of a trace run needs the id of a saved evaluator.");
    metricIds.push(String(id));
  }
  return {
    filters: params.filters === undefined ? undefined : asList(params.filters).map((f) => ({ ...f })),
    evaluatorMetricIds: metricIds,
  };
}

function buildIterateBody(params: {
  readonly parentRunId?: string;
  readonly kind?: string;
  readonly scope?: Record<string, unknown>;
  readonly trials?: number;
  readonly carryOver?: boolean;
  readonly changes?: ReadonlyArray<Record<string, unknown>>;
  readonly sources?: ReadonlyArray<ExperimentSource>;
  readonly extra?: Record<string, unknown>;
}): Record<string, unknown> {
  const body: Record<string, unknown> = { ...(params.extra ?? {}) };
  delete body.prompt_config;
  if (params.parentRunId !== undefined) body.parent_run_id = params.parentRunId;
  if (body.kind === undefined) body.kind = params.kind ?? "iteration";
  if (params.scope !== undefined) {
    body.scope = { ...params.scope };
  } else if (body.scope === undefined) {
    body.scope = { type: "all" };
  }
  if (body.trials === undefined) body.trials = Math.trunc(params.trials ?? 1);
  if (body.carry_over === undefined) body.carry_over = Boolean(params.carryOver ?? true);
  const first = onlySource("createRun", params.sources);
  if (first !== undefined && (params.changes !== undefined || body.changes !== undefined)) {
    throw new Error("Give createRun() either changes or sources, not both.");
  }
  if (params.changes !== undefined) {
    body.changes = asList(params.changes).map((c) => ({ ...c }));
  } else if (body.changes === undefined) {
    const derived: Record<string, unknown>[] = [];
    if (first !== undefined) {
      const model = first.model;
      if (typeof model === "string" && model.trim()) {
        derived.push({ axis: "model", field: "id", value: model });
      } else if (isRecord(model) && typeof model.id === "string") {
        derived.push({ axis: "model", field: "id", value: model.id });
      }
      if (Array.isArray(first.messages)) {
        first.messages.forEach((msg, idx) => {
          if (isRecord(msg) && typeof msg.content === "string") {
            derived.push({ axis: "prompt", field: `messages.${idx}`, value: msg.content });
          }
        });
      }
    }
    body.changes = derived;
  }
  return body;
}

function extractReviewsResult(payload: unknown): Record<string, unknown>[] {
  const data = extractResult(payload);
  const items = extractListItems(data);
  if (items.length > 0) return items;
  if (isRecord(data) && Object.keys(data).length > 0) return [{ ...data }];
  return [];
}

function isRequestOptionsLike(value: unknown): value is RequestOptions {
  if (!isRecord(value)) return false;
  return (
    "timeout" in value ||
    "maxRetries" in value ||
    "headers" in value ||
    "idempotencyKey" in value ||
    "strict" in value
  );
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

  /** Fetch traces joined to this experiment run. */
  async traces(
    params: { readonly limit?: number; readonly offset?: number } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const targetId = this.runId || this.experimentId;
    if (!targetId) {
      throw new Error("ExperimentRun has no runId or experimentId.");
    }
    const query: Record<string, unknown> = {};
    if (params.limit !== undefined) query.limit = params.limit;
    if (params.offset !== undefined) query.offset = params.offset;
    const res = await this._resource._raw(
      "GET",
      `/model-hub/experiment-runs/${encodeURIComponent(targetId)}/traces/`,
      { query },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  /** Return the UI traces URL for this experiment run or a specific trace ID. */
  traceUrl(traceIdOrOptions?: string | ExperimentTraceUrlOptions): string | null {
    const opts: ExperimentTraceUrlOptions =
      typeof traceIdOrOptions === "string"
        ? { traceId: traceIdOrOptions }
        : (traceIdOrOptions ?? {});
    const resolvedBase = resolveUiBaseUrl(this._resource, opts.baseUrl);
    return buildExperimentTraceUrl({
      experimentId: this.experimentId,
      runId: this.runId,
      datasetId: this.datasetId,
      raw: this.raw,
      baseUrl: resolvedBase,
      traceId: opts.traceId,
      projectId: opts.projectId,
      explicitBaseUrl: opts.baseUrl !== undefined,
    });
  }

  /** Open this run's traces view (or a specific trace) in the browser and return the URL. */
  async openTrace(traceIdOrOptions?: string | ExperimentOpenOptions): Promise<string> {
    const opts: ExperimentOpenOptions =
      typeof traceIdOrOptions === "string"
        ? { traceId: traceIdOrOptions }
        : (traceIdOrOptions ?? {});
    const url = this.traceUrl(opts);
    if (!url) {
      throw new Error(
        "Cannot build trace URL: ExperimentRun has no experimentId, runId, or traceId.",
      );
    }
    const safeUrl = validateHttpUrl(url);
    if (opts.opener) {
      await opts.opener(safeUrl);
    } else {
      await openExternalUrl(safeUrl);
    }
    return safeUrl;
  }

  /** Open this experiment run's traces view in the browser and return the URL. */
  open(options?: ExperimentOpenOptions): Promise<string> {
    return this.openTrace(options);
  }

  /** Download experiment results (the platform endpoint currently returns CSV only). */
  download(
    paramsOrOptions?: { format?: string; filePath?: string } | RequestOptions,
    options?: RequestOptions,
  ): Promise<Uint8Array> {
    return this._resource.download(this.experimentId, paramsOrOptions, options);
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
      experimentIds?: ReadonlyArray<string>;
      useTemporal?: boolean;
      maxConcurrentRows?: number;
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
    params: {
      sourceIds?: ReadonlyArray<string>;
      cells?: ReadonlyArray<Record<string, unknown>> | Record<string, ReadonlyArray<string>>;
      userEvalMetricIds?: ReadonlyArray<string>;
      evaluatorVersionIds?: Record<string, string>;
      acknowledgeHttpSideEffects?: boolean;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._resource.rerunCells(this.experimentId, params, options);
  }

  compare(
    params: {
      evalTemplateIds?: ReadonlyArray<string>;
      weights?: Record<string, unknown>;
      compareExperimentIds?: ReadonlyArray<string>;
      extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._resource.compare(this.experimentId, params, options);
  }

  addEval(metric: ExperimentEvalInput, options?: RequestOptions): Promise<Record<string, unknown>> {
    return this._resource.addEval(this.experimentId, metric, options);
  }

  runEvaluations(
    evalIdsOrParams?:
      | ReadonlyArray<string>
      | { readonly evalTemplateIds?: ReadonlyArray<string>; readonly evaluationIds?: ReadonlyArray<string> },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._resource.runEvaluations(this.experimentId, evalIdsOrParams, options);
  }

  rescore(
    params: Parameters<ExperimentRun["runEvaluations"]>[0] = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this.runEvaluations(params, options);
  }
}

// Arguments kept for compatibility: the server has no field for them and answers 400.
const RECORD_RUN_REFUSED: Record<string, string> = {
  items: "Send outputs to a run with uploadResults().",
  outputs: "Send outputs to a run with uploadResults().",
  scores: "Score a run with runEvaluations(), or evaluateExternalRun() for uploaded results.",
  judgements: "Save a judgement with pairwisePreference().",
  status: "Only a finished run can be recorded, and it keeps its own status.",
  metadata: "Give metadata to uploadResults() when the run is created.",
};
const TRACE_RUN_REFUSED: Record<string, string> = {
  traceIds:
    "Choose the traces with projectId and, if needed, window and filters. A trace belongs to a row when its root span " +
    "has the row's example id in the attribute named by matchKey.",
};

function refuseArguments(method: string, refused: Record<string, string>, given: Record<string, unknown>): void {
  for (const [name, value] of Object.entries(given)) {
    if (value !== undefined && value !== null) {
      throw new Error(`${method}() cannot send '${name}': the server does not take it. ${refused[name] ?? ""}`.trim());
    }
  }
}

function buildTraceRunPreview(
  datasetId: string,
  params: {
    readonly datasetVersionId?: string;
    readonly projectId?: string;
    readonly matchKey?: string;
    readonly window?: Record<string, unknown>;
    readonly filters?: ReadonlyArray<Record<string, unknown>>;
    readonly evaluatorMetricIds?: ReadonlyArray<string>;
    readonly experimentId?: string;
    readonly runId?: string;
    readonly preview?: boolean;
    readonly dryRun?: boolean;
    readonly noUpload?: boolean;
    readonly name?: string;
    readonly traceIds?: ReadonlyArray<string>;
    readonly extra?: Record<string, unknown>;
  },
): Record<string, unknown> {
  const body: Record<string, unknown> = { ...(params.extra ?? {}) };
  delete body.name;
  delete body.user_eval_metrics;
  if (params.datasetVersionId !== undefined) body.dataset_version_id = params.datasetVersionId;
  if (params.projectId !== undefined) body.project_id = params.projectId;
  body.match_key = params.matchKey ?? "example_id";
  if (params.window !== undefined) body.window = { ...params.window };
  if (params.filters !== undefined) body.filters = params.filters.map((f) => ({ ...f }));
  const metricIds: string[] = [...(params.evaluatorMetricIds ?? [])];
  if (metricIds.length > 0) body.evaluator_metric_ids = metricIds;
  if (params.experimentId !== undefined) body.experiment_id = params.experimentId;
  if (params.runId !== undefined) body.run_id = params.runId;
  body.preview = true;
  return {
    preview: true,
    dry_run: true,
    uploaded: false,
    dataset_id: datasetId,
    endpoint: `/model-hub/datasets/${encodeURIComponent(datasetId)}/trace-runs/`,
    method: "POST",
    payload: body,
  };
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

  private async _resolveLatestDatasetVersionId(
    datasetId: string,
    options?: RequestOptions,
  ): Promise<string> {
    const res = await this._raw(
      "GET",
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/versions/`,
      { query: { limit: 1, offset: 0 } },
      options,
    );
    const verId = extractLatestDatasetVersionId(res);
    if (!verId) {
      throw new Error(
        `No saved dataset version found for dataset ${datasetId}; pass datasetVersionId explicitly.`,
      );
    }
    return verId;
  }

  async run(params: ExperimentRunParams): Promise<ExperimentRun> {
    const sources = asList(params.sources ?? []);
    if (sources.length === 0) {
      throw new Error("At least one experiment source is required.");
    }
    const evaluations = asList(params.evaluations ?? []);
    if (evaluations.length === 0) {
      throw new Error("At least one evaluation metric is required.");
    }
    const experimentType = params.experimentType ?? "llm";
    const isLlm = experimentType === "llm";
    // An llm source that names a saved prompt goes out as given: its messages, if any, are not inline messages.
    const promptConfig = sources.map((source) => (isLlm && namesPrompt(source) ? { ...source } : serializeSource(source)));
    if (isLlm && promptConfig.some(hasOnlyMessages)) {
      throw new Error(
        "inlineMessagesSource is not supported for llm experiments; use promptSource with promptId and promptVersion instead.",
      );
    }
    const body: Record<string, unknown> = {
      name: params.name,
      dataset_id: params.datasetId,
      experiment_type: experimentType,
      prompt_config: promptConfig,
      user_eval_metrics: evaluations.map(serializeEval),
    };
    if (params.description !== undefined) body.description = params.description;
    if (params.columnId !== undefined) body.column_id = params.columnId;
    if (params.rowIds !== undefined) body.row_ids = asList(params.rowIds);
    if (params.splitIds !== undefined) body.split_ids = asList(params.splitIds);
    if (params.sample !== undefined) body.sample = params.sample;
    if (params.trials !== undefined) body.trials = params.trials;
    if (params.maxConcurrency !== undefined) body.max_concurrency = Math.trunc(params.maxConcurrency);
    if (params.limits !== undefined) body.limits = params.limits;
    if (params.errorPolicy !== undefined) body.error_policy = params.errorPolicy;
    if (params.metadata !== undefined) body.metadata = { ...params.metadata };
    if (params.record !== undefined) body.record = Boolean(params.record);
    if (params.startFromExperimentId !== undefined) body.start_from_experiment_id = params.startFromExperimentId;
    if (params.carryOverFromExperimentId !== undefined) {
      body.carry_over_from_experiment_id = params.carryOverFromExperimentId;
    }
    if (params.datasetVersionId !== undefined) body.dataset_version_id = params.datasetVersionId;

    if (params.preview || params.dryRun || params.noUpload) {
      return new ExperimentRun(this, {
        id: "",
        experimentId: "",
        runId: "",
        name: params.name,
        status: "PREVIEW",
        datasetId: params.datasetId,
        snapshotDatasetId: null,
        experimentType,
        workflowId: null,
        message: "Dry-run preview: no experiment was created or uploaded.",
        raw: {
          preview: true,
          dry_run: true,
          uploaded: false,
          endpoint: "/model-hub/experiments/v2/",
          method: "POST",
          payload: body,
        },
      });
    }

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
            runId: item.run_id ? String(item.run_id) : "",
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
      : {
          // Keep the public page option one based for compatibility; the
          // experiment table endpoint expects a zero-based page index.
          current_page_index: Math.max(0, Math.trunc(params.page ?? 1) - 1),
          page_size: params.pageSize ?? 50,
        };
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

  /** Download experiment results (the platform endpoint currently returns CSV only). */
  async download(
    experimentId: string,
    paramsOrOptions?: { format?: string; filePath?: string } | RequestOptions,
    options?: RequestOptions,
  ): Promise<Uint8Array> {
    const isDownloadParams =
      isRecord(paramsOrOptions) && ("format" in paramsOrOptions || "filePath" in paramsOrOptions);
    const format = isDownloadParams ? (paramsOrOptions as { format?: string }).format : undefined;
    const filePath = isDownloadParams ? (paramsOrOptions as { filePath?: string }).filePath : undefined;
    const reqOpts = isDownloadParams ? options : (paramsOrOptions as RequestOptions | undefined);
    const query = format ? { format } : undefined;
    const res = await this._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/download/`,
      { query, decode: "bytes" },
      reqOpts,
    );
    const bytes =
      res instanceof Uint8Array
        ? res
        : typeof res === "string"
          ? new TextEncoder().encode(res)
          : new TextEncoder().encode(JSON.stringify(res));
    if (filePath) {
      const { writeFile } = await import("node:fs/promises");
      await writeFile(filePath, bytes);
    }
    return bytes;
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
      { body: { experiment_ids: asList(experimentIds) } },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async rerun(
    experimentId: string,
    params: {
      name?: string;
      experimentIds?: ReadonlyArray<string>;
      useTemporal?: boolean;
      maxConcurrentRows?: number;
      wait?: boolean;
      timeoutMs?: number;
      pollIntervalMs?: number;
      returnHandle?: boolean;
      sleep?: (ms: number) => Promise<void>;
      extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown> | ExperimentRun> {
    const restExtra: Record<string, unknown> = { ...(params.extra ?? {}) };
    delete restExtra.experiment_id;
    delete restExtra.name;
    const body: Record<string, unknown> = {
      experiment_ids: asList(params.experimentIds ?? experimentId),
      ...restExtra,
    };
    if (params.useTemporal !== undefined) body.use_temporal = Boolean(params.useTemporal);
    if (params.maxConcurrentRows !== undefined) {
      body.max_concurrent_rows = Math.trunc(params.maxConcurrentRows);
    }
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
    params: {
      sourceIds?: ReadonlyArray<string>;
      cells?: ReadonlyArray<Record<string, unknown>> | Record<string, ReadonlyArray<string>>;
      userEvalMetricIds?: ReadonlyArray<string>;
      evaluatorVersionIds?: Record<string, string>;
      acknowledgeHttpSideEffects?: boolean;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = {};
    if (params.sourceIds !== undefined) body.source_ids = asList(params.sourceIds);
    const normalizedCells = normalizeRerunCellsList(params.cells);
    if (normalizedCells !== undefined) body.cells = normalizedCells;
    if (params.userEvalMetricIds !== undefined) body.user_eval_metric_ids = asList(params.userEvalMetricIds);
    if (params.evaluatorVersionIds !== undefined) {
      body.evaluator_version_ids = { ...params.evaluatorVersionIds };
    }
    if (params.acknowledgeHttpSideEffects !== undefined) {
      body.acknowledge_http_side_effects = Boolean(params.acknowledgeHttpSideEffects);
    }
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
    params: {
      evalTemplateIds?: ReadonlyArray<string>;
      weights?: Record<string, unknown>;
      compareExperimentIds?: ReadonlyArray<string>;
      extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    if (params.compareExperimentIds !== undefined && params.compareExperimentIds !== null) {
      throw new Error("compare() cannot send 'compareExperimentIds': the server does not take it.");
    }
    const body: Record<string, unknown> = { ...(params.extra ?? {}) };
    if (params.evalTemplateIds !== undefined) body.eval_template_ids = asList(params.evalTemplateIds);
    if (params.weights !== undefined) body.weights = { ...params.weights };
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
    evalIdsOrParams?:
      | ReadonlyArray<string>
      | { readonly evalTemplateIds?: ReadonlyArray<string>; readonly evaluationIds?: ReadonlyArray<string> },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const named = isRecord(evalIdsOrParams) && !(Symbol.iterator in evalIdsOrParams) ? evalIdsOrParams : undefined;
    const resolvedIds = oneList<unknown>(
      named ? { evalTemplateIds: named.evalTemplateIds, evaluationIds: named.evaluationIds } : { evalIdsOrParams },
    );
    const body: Record<string, unknown> = {};
    if (resolvedIds !== undefined) body.eval_template_ids = resolvedIds;
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/${encodeURIComponent(experimentId)}/run-evaluations/`,
      { body },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  rescore(
    experimentId: string,
    params?: Parameters<Experiments["runEvaluations"]>[1],
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this.runEvaluations(experimentId, params, options);
  }

  runOnTraces(
    datasetId: string,
    params?: Parameters<Experiments["createTraceRun"]>[1],
    options?: RequestOptions,
  ): ReturnType<Experiments["createTraceRun"]> {
    return this.createTraceRun(datasetId, params, options);
  }

  /**
   * Start a dataset trace-run experiment from existing traces: those of `projectId`, limited by `window` and `filters`.
   * A trace belongs to a row when its root span has the row's example id in the attribute named by `matchKey`.
   */
  async createTraceRun(
    datasetId: string,
    params: {
      readonly datasetVersionId?: string;
      readonly projectId?: string;
      readonly matchKey?: string;
      readonly window?: Record<string, unknown>;
      readonly filters?: ReadonlyArray<Record<string, unknown>>;
      readonly evaluatorMetricIds?: ReadonlyArray<string>;
      readonly experimentId?: string;
      readonly runId?: string;
      readonly preview?: boolean;
      readonly dryRun?: boolean;
      readonly noUpload?: boolean;
      readonly evaluations?: ReadonlyArray<ExperimentEvalInput | string>;
      readonly name?: string;
      /** @deprecated The server does not take it, so passing it is an error. Use `projectId`, `window` and `filters`. */
      readonly traceIds?: ReadonlyArray<string>;
      readonly extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    refuseArguments("createTraceRun", TRACE_RUN_REFUSED, { traceIds: params.traceIds });
    if (params.preview || params.dryRun || params.noUpload) {
      return buildTraceRunPreview(datasetId, { ...params, ...traceRunLists(params) });
    }
    const resolvedVerId =
      params.datasetVersionId ?? (await this._resolveLatestDatasetVersionId(datasetId, options));
    const body: Record<string, unknown> = { ...(params.extra ?? {}) };
    delete body.name;
    delete body.user_eval_metrics;
    body.dataset_version_id = resolvedVerId;
    if (params.projectId !== undefined) body.project_id = params.projectId;
    body.match_key = params.matchKey ?? "example_id";
    if (params.window !== undefined) body.window = { ...params.window };
    const { filters, evaluatorMetricIds } = traceRunLists(params);
    if (filters !== undefined) body.filters = filters;
    if (evaluatorMetricIds.length > 0) body.evaluator_metric_ids = evaluatorMetricIds;
    if (params.experimentId !== undefined) body.experiment_id = params.experimentId;
    if (params.runId !== undefined) body.run_id = params.runId;
    if (params.preview !== undefined) body.preview = Boolean(params.preview);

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
      readonly sources?: ReadonlyArray<ExperimentSource>;
      readonly config?: Record<string, unknown>;
      readonly rowId?: string;
      readonly trials?: number;
      readonly evaluations?: ReadonlyArray<ExperimentEvalInput>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<ExperimentRun> {
    if (params.evaluations !== undefined && params.evaluations !== null) {
      throw new Error("quickTest() cannot send 'evaluations': the server does not take it.");
    }
    const extraClean: Record<string, unknown> = { ...(params.extra ?? {}) };
    delete extraClean.prompt_config;
    delete extraClean.user_eval_metrics;
    const body: Record<string, unknown> = {
      trials: Math.trunc(params.trials ?? 1),
      config: normalizeQuickTestConfig(params.config, params.sources),
      ...extraClean,
    };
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
      readonly carryOverFromExperimentId?: string;
      readonly startFromExperimentId?: string;
      readonly datasetId: string;
      readonly sources: ReadonlyArray<ExperimentSource>;
      readonly evaluations?: ReadonlyArray<ExperimentEvalInput>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const resolvedCarryOver = params.carryOverFromExperimentId ?? params.startFromExperimentId;
    if (!resolvedCarryOver) {
      throw new Error("carryOverFromExperimentId is required for carryOverPreview.");
    }
    const res = await this._raw(
      "POST",
      "/model-hub/experiments/v2/carry-over-preview/",
      {
        body: {
          carry_over_from_experiment_id: resolvedCarryOver,
          dataset_id: params.datasetId,
          prompt_config: asList(params.sources).map(serializeSource),
          user_eval_metrics: asList(params.evaluations ?? []).map(serializeEval),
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
      readonly appendOnly?: boolean;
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
      prompt_config: asList(params.sources).map(serializeSource),
      ...(params.extra ?? {}),
    };
    // Append by default; appendOnly: false sends a full update that replaces the experiment's sources.
    const appendOnly: unknown = params.appendOnly ?? true;
    if (typeof appendOnly !== "boolean") {
      // The server reads a text such as "false" as false, and would replace the sources.
      throw new TypeError(`appendOnly must be true or false, not ${JSON.stringify(appendOnly)}. Nothing was sent.`);
    }
    body.append_only = appendOnly;
    if (asList(body.prompt_config).length === 0) {
      throw new Error(
        "sources is empty, so nothing was sent. List the sources to add, or, with appendOnly: false, which replaces " +
          "all sources of the experiment, the sources to keep.",
      );
    }
    const evaluations = asList(params.evaluations ?? []);
    if (evaluations.length > 0) body.user_eval_metrics = evaluations.map(serializeEval);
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
      readonly parentRunId?: string;
      readonly kind?: string;
      readonly scope?: Record<string, unknown>;
      readonly trials?: number;
      readonly carryOver?: boolean;
      readonly changes?: ReadonlyArray<Record<string, unknown>>;
      readonly sources?: ReadonlyArray<ExperimentSource>;
      readonly extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<ExperimentRun> {
    const body = buildIterateBody(params);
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
    const options =
      maybeOptions ??
      waitParams?.options ??
      (hasWaitOpts ? undefined : (paramsOrOptions as RequestOptions | undefined));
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
      readonly weekday?: number;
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
    if (params.weekday !== undefined) body.weekday = Math.trunc(params.weekday);
    if (params.threshold !== undefined) {
      if (
        typeof params.threshold !== "number" ||
        !Number.isInteger(params.threshold) ||
        params.threshold < 0
      ) {
        throw new RangeError("threshold must be a non-negative integer.");
      }
      body.threshold = params.threshold;
    }
    if (params.notificationEmails !== undefined) body.notification_emails = asList(params.notificationEmails);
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

  /**
   * Mark a finished experiment run as recorded and listed. The server takes no `payload` (such as `items`, `scores` or
   * `status`): passing a field is an error that names the call to use instead.
   */
  async recordRun(
    experimentId: string,
    runId: string,
    payload: Record<string, unknown> = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    refuseArguments("recordRun", RECORD_RUN_REFUSED, payload);
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/runs/${encodeURIComponent(runId)}/record/`,
      { body: {} },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async getExternalRun(runId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "GET",
      `/model-hub/experiment-runs/${encodeURIComponent(runId)}/`,
      {},
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  /**
   * Score an uploaded run with an evaluation of the dataset. `evaluatorMetricId` is its ID, as
   * `datasets.evals.list(datasetId, { eval_type: "user" })` gives it.
   *
   * With `evaluatorVersionId` the evaluation must be bound to the run: name it in `evaluatorMetricIds` of
   * `uploadResults`, and read its version from `evaluator_bindings` of `getExternalRun`. `mapping` names what the
   * evaluator reads, for example `{ output: "output" }`. The scores are in a run of their own, which this call returns.
   */
  async evaluateExternalRun(
    runId: string,
    params: {
      readonly evaluatorMetricId: string;
      readonly evalRunId?: string;
      readonly evaluatorVersionId?: string;
      readonly itemIds?: ReadonlyArray<string>;
      readonly mapping?: Record<string, string>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const scope = validateExternalEvaluationScope(
      params.evaluatorVersionId,
      params.itemIds,
      params.mapping,
    );
    const body: Record<string, unknown> = {
      run_id: params.evalRunId ?? randomUuid(),
      evaluator_metric_id: params.evaluatorMetricId,
    };
    if (scope.versionId) body.evaluator_version_id = scope.versionId;
    if (scope.itemIds !== undefined) body.item_ids = scope.itemIds;
    if (scope.mapping !== undefined) body.mapping = scope.mapping;
    const res = await this._raw(
      "POST",
      `/model-hub/experiment-runs/${encodeURIComponent(runId)}/evaluate/`,
      { body },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  private async _createLiveRowSnapshot(
    datasetId: string,
    expectedItems: ReadonlyArray<Record<string, unknown>>,
    options?: RequestOptions,
  ): Promise<string | null> {
    const pageSize = 200;
    let pageIndex: number | null = 0;
    const seenPages = new Set<number>();
    const liveRows: Array<{ rowId: string; values: Record<string, unknown> }> = [];
    for (let i = 0; i < 500; i += 1) {
      if (pageIndex === null || seenPages.has(pageIndex)) break;
      seenPages.add(pageIndex);
      const pageRaw = await this._raw(
        "GET",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/get-dataset-table/`,
        { query: { page_size: pageSize, current_page_index: pageIndex } },
        options,
      );
      const { rows: pageRows, nextPage } = extractLiveRowsFromTablePage(pageRaw, pageIndex, pageSize);
      liveRows.push(...pageRows);
      if (liveRows.length >= 10_000) break;
      pageIndex = nextPage;
    }
    const snapshotItems = buildLiveSnapshotItems(liveRows, expectedItems);
    if (snapshotItems.length === 0) return null;
    const created = await this._raw(
      "POST",
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/versions/`,
      {
        body: {
          items: snapshotItems,
          description: "Auto-captured live rows for experiment run",
          metadata: { capture: "sdk-auto-snapshot-v1" },
        },
      },
      options,
    );
    return extractCreatedVersionId(created);
  }

  /**
   * Upload the results of your own code, one item for each dataset row, in batches of up to 100.
   *
   * A row has no `score`, `scores` or `passed`. `evaluatorMetricIds` binds evaluations of the dataset to the run that
   * this call creates; a run that exists already keeps its own. Only bound evaluations can score the run with
   * `evaluateExternalRun` and a version, and only for these a row can bring its own `score_refs`; see
   * `docs/experiments-reporter.md` in the repository.
   */
  async uploadResults(
    items: ReadonlyArray<Record<string, unknown>>,
    params: {
      readonly datasetId?: string;
      readonly name?: string;
      readonly runId?: string;
      readonly datasetVersionId?: string;
      readonly expectedItems?: number | ReadonlyArray<Record<string, unknown>>;
      readonly evaluatorMetricIds?: ReadonlyArray<string>;
      readonly experimentId?: string;
      readonly modelConfig?: Record<string, unknown>;
      readonly metadata?: Record<string, unknown>;
      readonly create?: boolean;
      readonly batchSize?: number;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly sleep?: (ms: number) => Promise<void>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const batchSize = params.batchSize ?? 100;
    if (!Number.isInteger(batchSize) || batchSize < 1 || batchSize > 100) {
      throw new Error("batchSize must be an integer between 1 and 100");
    }
    const results = asList(items);
    rejectInlineScores(results);
    const explicitRunId = (params.runId ?? "").trim();
    const shouldCreate =
      params.create !== undefined
        ? Boolean(params.create)
        : !explicitRunId || params.datasetVersionId !== undefined || params.datasetId !== undefined;
    let targetRunId = explicitRunId || randomUuid();
    let targetExpId = (params.experimentId ?? "").trim();
    let createdAppUrl: string | undefined;
    let createdTraceUrl: string | undefined;

    if (shouldCreate) {
      if (!params.datasetVersionId && !params.datasetId) {
        throw new Error(
          "datasetVersionId or datasetId is required when creating a new experiment run.",
        );
      }
      const plannedItems = buildExternalExpectedItems(results, params.expectedItems);
      const createBody: Record<string, unknown> = {
        run_id: targetRunId,
        expected_items: plannedItems,
      };
      if (params.datasetVersionId) {
        createBody.dataset_version_id = params.datasetVersionId;
      } else if (params.datasetId) {
        createBody.dataset_id = params.datasetId;
      }
      if (params.evaluatorMetricIds !== undefined) {
        createBody.evaluator_metric_ids = asList(params.evaluatorMetricIds);
      }
      if (params.experimentId !== undefined) createBody.experiment_id = params.experimentId;
      if (params.modelConfig !== undefined) createBody.model_config = { ...params.modelConfig };
      const metaOut: Record<string, unknown> = { ...(params.metadata ?? {}) };
      if (params.name && metaOut.name === undefined) metaOut.name = params.name;
      if (Object.keys(metaOut).length > 0) createBody.metadata = metaOut;

      let createdRes: unknown;
      try {
        createdRes = await this._raw(
          "POST",
          "/model-hub/experiment-runs/",
          { body: createBody },
          options,
        );
      } catch (err) {
        if (params.datasetVersionId || !params.datasetId || !shouldRetryWithLiveSnapshot(err)) {
          throw err;
        }
        const snapshotVerId = await this._createLiveRowSnapshot(params.datasetId, plannedItems, options);
        if (!snapshotVerId) throw err;
        const retryBody: Record<string, unknown> = { ...createBody };
        delete retryBody.dataset_id;
        retryBody.dataset_version_id = snapshotVerId;
        createdRes = await this._raw(
          "POST",
          "/model-hub/experiment-runs/",
          { body: retryBody },
          options,
        );
      }
      const created = extractResult(createdRes);
      if (isRecord(created)) {
        targetRunId = String(created.run_id ?? created.id ?? targetRunId).trim() || targetRunId;
        if (created.experiment_id) targetExpId = String(created.experiment_id).trim();
        if (typeof created.app_url === "string" && created.app_url.trim()) {
          createdAppUrl = created.app_url.trim();
        }
        const rawTurl = created.trace_url ?? created.traces_url;
        if (typeof rawTurl === "string" && rawTurl.trim()) {
          createdTraceUrl = rawTurl.trim();
        }
      }
    }

    const normalizedRows = results.map((row) => normalizeExternalRunResultItem(targetRunId, row));
    let batchCount = 0;
    for (let i = 0; i < normalizedRows.length; i += batchSize) {
      const batch = normalizedRows.slice(i, i + batchSize);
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
      uploaded_count: normalizedRows.length,
      batch_count: batchCount,
    };
    if (targetExpId) out.experiment_id = targetExpId;
    if (createdAppUrl) out.app_url = createdAppUrl;
    if (createdTraceUrl) out.trace_url = createdTraceUrl;
    const uploadedTraceIds = Array.from(
      new Set(
        normalizedRows
          .map((r) => (r.trace_id !== undefined && r.trace_id !== null ? String(r.trace_id).trim() : ""))
          .filter(Boolean),
      ),
    );
    if (uploadedTraceIds.length > 0) out.trace_ids = uploadedTraceIds;
    if (params.wait) {
      const sleep = params.sleep ?? defaultSleep;
      if (targetExpId) {
        const handle = await this.open(targetExpId, options);
        await handle.wait({
          timeoutMs: params.timeoutMs,
          pollIntervalMs: params.pollIntervalMs,
          sleep,
          options,
        });
        out.status = handle.status;
        out.experiment = handle.raw;
      } else {
        const timeoutMs = params.timeoutMs ?? 600_000;
        const pollIntervalMs = params.pollIntervalMs ?? 2_000;
        if (timeoutMs <= 0 || pollIntervalMs <= 0) {
          throw new RangeError("timeoutMs and pollIntervalMs must be positive");
        }
        const deadline = Date.now() + timeoutMs;
        let detail = await this.getExternalRun(targetRunId, options);
        while (!EXPERIMENT_TERMINAL.has(String(detail.status ?? detail.state ?? "").trim().toLowerCase())) {
          const remaining = deadline - Date.now();
          if (remaining <= 0) {
            throw new Error(`Experiment run ${targetRunId} did not finish within ${timeoutMs}ms`);
          }
          await sleep(Math.min(pollIntervalMs, remaining));
          detail = await this.getExternalRun(targetRunId, options);
        }
        out.status = String(detail.status ?? detail.state ?? "");
        out.run = detail;
      }
    }
    return out;
  }

  async pairwiseJudge(
    experimentId: string,
    params: {
      readonly runA?: string;
      readonly runB?: string;
      readonly judgeVersion?: string;
      readonly candidateA?: string;
      readonly candidateB?: string;
      readonly judgeTemplateId?: string;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly sleep?: (ms: number) => Promise<void>;
      readonly [key: string]: unknown;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const {
      runA,
      runB,
      judgeVersion,
      candidateA,
      candidateB,
      judgeTemplateId,
      wait,
      timeoutMs = 600_000,
      pollIntervalMs = 2_000,
      sleep = defaultSleep,
      ...rest
    } = params;
    const body: Record<string, unknown> = {};
    const resolvedA = runA ?? candidateA ?? (typeof rest.run_a === "string" ? rest.run_a : undefined);
    const resolvedB = runB ?? candidateB ?? (typeof rest.run_b === "string" ? rest.run_b : undefined);
    const resolvedJudge =
      judgeVersion ??
      judgeTemplateId ??
      (typeof rest.judge_version === "string" ? rest.judge_version : undefined);
    if (resolvedA !== undefined) body.run_a = resolvedA;
    if (resolvedB !== undefined) body.run_b = resolvedB;
    if (resolvedJudge !== undefined) body.judge_version = resolvedJudge;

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
        while (!EXPERIMENT_TERMINAL.has(String(out.status ?? out.state ?? "").trim().toLowerCase())) {
          const remaining = deadline - Date.now();
          if (remaining <= 0) {
            throw new Error(`Pairwise judge job ${jobId} did not finish within ${timeoutMs}ms`);
          }
          await sleep(Math.min(pollIntervalMs, remaining));
          out = await this.getPairwiseJudge(experimentId, jobId, options);
        }
      }
    }
    return out;
  }

  async listPairwiseJudges(
    experimentId: string,
    params: { readonly runA: string; readonly runB: string; readonly offset?: number; readonly limit?: number },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/pairwise/judges/`,
      {
        query: {
          run_a: params.runA,
          run_b: params.runB,
          offset: params.offset ?? 0,
          limit: params.limit ?? 50,
        },
      },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async pairwisePreference(
    experimentId: string,
    params: {
      readonly runA: string;
      readonly runB: string;
      readonly rowId: string;
      readonly winner: string;
      readonly note?: string;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const res = await this._raw(
      "POST",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/pairwise/`,
      {
        body: {
          run_a: params.runA,
          run_b: params.runB,
          row_id: params.rowId,
          winner: params.winner,
          note: params.note ?? "",
        },
      },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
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
    params?: { readonly runA?: string; readonly runB?: string; readonly judgeJob?: string },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>>;
  async pairwiseSummary(
    experimentId: string,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>>;
  async pairwiseSummary(
    experimentId: string,
    paramsOrOptions?:
      | { readonly runA?: string; readonly runB?: string; readonly judgeJob?: string }
      | RequestOptions,
    maybeOptions?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const hasFilter =
      isRecord(paramsOrOptions) &&
      ("runA" in paramsOrOptions || "runB" in paramsOrOptions || "judgeJob" in paramsOrOptions) &&
      !isRequestOptionsLike(paramsOrOptions);
    const query: Record<string, string> = {};
    if (hasFilter) {
      const f = paramsOrOptions as { runA?: string; runB?: string; judgeJob?: string };
      if (f.runA !== undefined) query.run_a = f.runA;
      if (f.runB !== undefined) query.run_b = f.runB;
      if (f.judgeJob !== undefined) query.judge_job = f.judgeJob;
    }
    const options = hasFilter ? maybeOptions : (paramsOrOptions as RequestOptions | undefined) ?? maybeOptions;
    const res = await this._raw(
      "GET",
      `/model-hub/experiments/v2/${encodeURIComponent(experimentId)}/pairwise/summary/`,
      { query: Object.keys(query).length ? query : undefined },
      options,
    );
    const data = extractResult(res);
    return isRecord(data) ? { ...data } : { result: data };
  }

  async startReview(
    datasetId: string,
    params: {
      readonly name: string;
      readonly mode?: string;
      readonly runId?: string;
      readonly exampleIds?: ReadonlyArray<string>;
      readonly rowIds?: ReadonlyArray<string>;
      readonly labelIds?: ReadonlyArray<string>;
      readonly instructions?: string;
      readonly runBId?: string;
      readonly blind?: boolean;
      readonly queueId?: string;
      readonly [key: string]: unknown;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const {
      name,
      mode = "rubric",
      runId,
      exampleIds,
      rowIds,
      labelIds,
      instructions,
      runBId,
      blind,
      queueId,
      ...rest
    } = params;
    const reviewers = oneList<unknown>({ reviewerIds: rest.reviewerIds, reviewer_ids: rest.reviewer_ids });
    if (reviewers !== undefined) {
      throw new Error("startReview() cannot send reviewer ids: the server does not take them.");
    }
    const body: Record<string, unknown> = { ...rest, name, mode };
    delete body.experiment_id;
    delete body.experimentId;
    delete body.row_ids;
    delete body.reviewer_ids;
    delete body.reviewerIds;
    if (runId !== undefined) body.run_id = runId;
    const resolvedExamples = oneList<unknown>({
      exampleIds,
      rowIds,
      example_ids: rest.example_ids,
      row_ids: rest.row_ids,
    });
    if (resolvedExamples !== undefined) body.example_ids = resolvedExamples;
    const labels = oneList<unknown>({ labelIds, label_ids: rest.label_ids });
    if (labels !== undefined) body.label_ids = labels;
    if (instructions !== undefined) body.instructions = instructions;
    if (runBId !== undefined) body.run_b_id = runBId;
    if (blind !== undefined) body.blind = Boolean(blind);
    if (queueId !== undefined) body.queue_id = queueId;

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
    params?: { readonly experimentId?: string },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>[]>;
  async listReviews(
    datasetId: string,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>[]>;
  async listReviews(
    datasetId: string,
    paramsOrOptions?: { readonly experimentId?: string } | RequestOptions,
    maybeOptions?: RequestOptions,
  ): Promise<Record<string, unknown>[]> {
    const isFilterObj = isRecord(paramsOrOptions) && !isRequestOptionsLike(paramsOrOptions);
    const options = isFilterObj
      ? maybeOptions
      : (paramsOrOptions as RequestOptions | undefined) ?? maybeOptions;
    // ResultReviewView GET accepts zero query params.
    const res = await this._raw(
      "GET",
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/result-reviews/`,
      {},
      options,
    );
    return extractReviewsResult(res);
  }
}
