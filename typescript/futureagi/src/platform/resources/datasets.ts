// Hand-written additions to `client.datasets`.
//
// Exposes typed column-run sources and native methods for every dataset run
// option: experiments, prompt columns, selected-row prompt/eval runs,
// evaluations, API/webhook columns, vector DB retrieval, classification,
// conditional columns, JSON extraction, entity extraction, column reruns,
// optimization, and column status polling.

import { DatasetsResource } from "./base";
import { RequestOptions } from "../transport";
import {
  ExperimentEvalInput,
  ExperimentRun,
  Experiments,
  ExperimentSource,
  ExperimentType,
} from "./experiments";

export const COLUMN_TERMINAL = new Set<string>([
  "completed",
  "complete",
  "success",
  "succeeded",
  "failed",
  "error",
  "stopped",
  "cancelled",
  "canceled",
  "partial",
]);

export interface ApiSource {
  readonly columnName: string;
  readonly url: string;
  readonly method?: string;
  readonly headers?: Record<string, string>;
  readonly body?: Record<string, unknown>;
  readonly outputPath?: string;
  readonly timeoutSeconds?: number;
}

export interface VectorDBSource {
  readonly columnName: string;
  readonly vectorDbId: string;
  readonly queryColumn: string;
  readonly topK?: number;
  readonly filters?: Record<string, unknown>;
}

export interface ClassifySource {
  readonly columnName: string;
  readonly inputColumn: string;
  readonly labels: ReadonlyArray<string>;
  readonly model: string;
  readonly instructions?: string;
}

export interface ConditionalSource {
  readonly columnName: string;
  readonly conditions: ReadonlyArray<Record<string, unknown>>;
  readonly defaultValue?: unknown;
}

export interface ExtractJsonSource {
  readonly columnName: string;
  readonly inputColumn: string;
  readonly jsonPath?: string;
  readonly schema?: Record<string, unknown>;
}

export interface ExtractEntitiesSource {
  readonly columnName: string;
  readonly inputColumn: string;
  readonly entities: ReadonlyArray<string>;
  readonly model?: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function unwrapResult(res: unknown): Record<string, unknown> {
  if (isRecord(res) && "result" in res) {
    const inner = res.result;
    return isRecord(inner) ? { ...inner } : { result: inner };
  }
  return isRecord(res) ? { ...res } : { result: res };
}

function findColumn(tablePayload: unknown, columnNameOrId: string): Record<string, unknown> | null {
  const data = unwrapResult(tablePayload);
  const cols = (data.column_config ?? data.columns ?? []) as unknown[];
  if (!Array.isArray(cols)) return null;
  for (const col of cols) {
    if (isRecord(col)) {
      if (String(col.id ?? "") === columnNameOrId || String(col.name ?? "") === columnNameOrId) {
        return { ...col };
      }
    }
  }
  return null;
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function extractTableRows(data: Record<string, unknown>): unknown[] {
  for (const key of ["table", "rows", "data", "items"] as const) {
    const val = data[key];
    if (Array.isArray(val)) return val;
  }
  return [];
}

function tableNextPageIndex(
  data: Record<string, unknown>,
  currentPage: number,
  pageRowCount: number,
): number | null {
  if (pageRowCount <= 0) return null;
  const meta = isRecord(data.metadata) ? data.metadata : {};
  if (typeof meta.has_more === "boolean") {
    if (!meta.has_more) return null;
    if (typeof meta.next_page_index === "number" && meta.next_page_index > currentPage) {
      return meta.next_page_index;
    }
    return currentPage + 1;
  }
  const totalPages = typeof meta.total_pages === "number" ? meta.total_pages : data.total_pages;
  if (typeof totalPages === "number" && currentPage + 1 < totalPages) {
    return currentPage + 1;
  }
  return null;
}

function extractColumnRows(
  tablePayload: unknown,
  col: Record<string, unknown> | null,
  fallbackRef: string,
): Record<string, unknown>[] {
  const data = unwrapResult(tablePayload);
  const rawRows = extractTableRows(data);
  if (!Array.isArray(rawRows)) return [];
  const colId = String(col?.id ?? "");
  const colName = String(col?.name ?? fallbackRef ?? "");
  const extracted: Record<string, unknown>[] = [];
  for (const row of rawRows) {
    if (!isRecord(row)) continue;
    const rowId = String(row.id ?? row.row_id ?? "");
    let output: unknown = null;
    let score: unknown = null;
    let cellDetail: Record<string, unknown> | undefined;
    const cells = row.cells;
    if (Array.isArray(cells)) {
      for (const cell of cells) {
        if (!isRecord(cell)) continue;
        const cid = String(cell.column_id ?? cell.id ?? "");
        const cname = String(cell.column_name ?? cell.name ?? "");
        if ((colId && cid === colId) || (colName && cname === colName)) {
          cellDetail = { ...cell };
          output = cell.value ?? cell.output ?? cell.response ?? null;
          score = cell.score ?? cell.eval_score ?? null;
          break;
        }
      }
    } else if (isRecord(cells)) {
      const match = colId && colId in cells ? cells[colId] : cells[colName];
      if (isRecord(match)) {
        cellDetail = { ...match };
        output = match.value ?? match.output ?? match.response ?? null;
        score = match.score ?? match.eval_score ?? null;
      } else if (match !== undefined) {
        output = match;
      }
    } else if (colName && colName in row) {
      output = row[colName];
    } else if (colId && colId in row) {
      output = row[colId];
    }
    const entry: Record<string, unknown> = { row_id: rowId, output, score, row: { ...row } };
    if (cellDetail !== undefined) entry.cell = cellDetail;
    extracted.push(entry);
  }
  return extracted;
}

function columnRefFromResult(result: Record<string, unknown>, fallbackName?: string): string {
  for (const key of ["column_id", "eval_id", "id", "name", "column_name"]) {
    const val = result[key];
    if (val !== undefined && val !== null && val !== "") return String(val);
  }
  return fallbackName ?? "";
}

export interface ColumnWaitOptions {
  readonly wait?: boolean;
  readonly timeoutMs?: number;
  readonly pollIntervalMs?: number;
  readonly sleep?: (ms: number) => Promise<void>;
}

/** `client.datasets`: generated `datasets.*` methods plus native dataset-run options. */
export class Datasets extends DatasetsResource {
  private async _maybeWaitColumn(
    datasetId: string,
    started: Record<string, unknown>,
    fallbackName: string | undefined,
    waitOpts: ColumnWaitOptions | undefined,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    if (!waitOpts?.wait) return started;
    const colRef = columnRefFromResult(started, fallbackName);
    const col = await this.waitForColumn(
      datasetId,
      colRef,
      {
        timeoutMs: waitOpts.timeoutMs,
        pollIntervalMs: waitOpts.pollIntervalMs,
        sleep: waitOpts.sleep,
      },
      options,
    );
    const rows: Record<string, unknown>[] = [];
    let pageIndex = 0;
    for (let i = 0; i < 10_000; i += 1) {
      const table = await this._t.raw(
        "GET",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/get-dataset-table/`,
        { query: { current_page_index: pageIndex, page_size: 100 }, unwrap: null },
        options,
      );
      const pageData = unwrapResult(table);
      rows.push(...extractColumnRows(pageData, col, colRef));
      const nextIdx = tableNextPageIndex(pageData, pageIndex, extractTableRows(pageData).length);
      if (nextIdx === null) break;
      pageIndex = nextIdx;
    }
    return { ...started, column: col, status: col.status, rows };
  }
  runExperiment(
    datasetId: string,
    params: {
      readonly name: string;
      readonly sources: ReadonlyArray<ExperimentSource>;
      readonly evaluations: ReadonlyArray<ExperimentEvalInput>;
      readonly experimentType?: ExperimentType;
      readonly columnId?: string;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly onPoll?: (run: ExperimentRun) => void;
    },
    options?: RequestOptions,
  ): Promise<ExperimentRun> {
    return new Experiments(this._t).run({
      ...params,
      datasetId,
      options,
    });
  }

  async runPrompt(
    datasetId: string,
    params: {
      readonly name: string;
      readonly model: string;
      readonly messages: ReadonlyArray<Record<string, unknown>>;
      readonly outputFormat?: string;
      readonly modelParams?: Record<string, unknown>;
      readonly configuration?: Record<string, unknown>;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly sleep?: (ms: number) => Promise<void>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const promptConfig: Record<string, unknown> = {
      model: params.model,
      messages: params.messages,
      output_format: params.outputFormat ?? "string",
    };
    const rpc: Record<string, unknown> = {
      ...(params.modelParams ?? {}),
      ...(params.configuration ?? {}),
    };
    if (Object.keys(rpc).length > 0) {
      promptConfig.run_prompt_config = rpc;
    }
    const extraCopy: Record<string, unknown> = { ...(params.extra ?? {}) };
    if (isRecord(extraCopy.config)) {
      Object.assign(promptConfig, extraCopy.config);
      delete extraCopy.config;
    }
    Object.assign(promptConfig, extraCopy);
    const body: Record<string, unknown> = {
      dataset_id: datasetId,
      name: params.name,
      config: promptConfig,
    };
    const started = unwrapResult(
      await this._t.raw("POST", "/model-hub/develops/add_run_prompt_column/", { body, unwrap: null }, options),
    );
    return this._maybeWaitColumn(datasetId, started, params.name, params, options);
  }

  async runPromptForRows(
    _datasetId: string,
    params: {
      readonly runPromptIds?: ReadonlyArray<string>;
      readonly columnId?: string;
      readonly rowIds: ReadonlyArray<string>;
      readonly selectedAllRows?: boolean;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const ids = params.runPromptIds ? [...params.runPromptIds] : params.columnId ? [params.columnId] : [];
    if (ids.length === 0) {
      throw new Error("runPromptIds (or columnId) is required");
    }
    const body: Record<string, unknown> = {
      run_prompt_ids: ids,
      row_ids: [...params.rowIds],
      selected_all_rows: Boolean(params.selectedAllRows),
      ...(params.extra ?? {}),
    };
    return unwrapResult(
      await this._t.raw("POST", "/model-hub/run-prompt-for-rows/", { body, unwrap: null }, options),
    );
  }

  async runEvaluation(
    datasetId: string,
    params: {
      readonly name: string;
      readonly templateId?: string;
      readonly evalTemplateId?: string;
      readonly evalTemplate?: string;
      readonly config?: Record<string, unknown>;
      readonly model?: string;
      readonly errorLocalizer?: boolean;
      readonly run?: boolean;
      readonly kbId?: string;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly sleep?: (ms: number) => Promise<void>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const resolvedTemplateId = params.templateId ?? params.evalTemplateId ?? params.evalTemplate;
    const body: Record<string, unknown> = {
      name: params.name,
      config: params.config ?? {},
      model: params.model ?? "",
      error_localizer: Boolean(params.errorLocalizer),
      run: params.run ?? true,
      ...(params.extra ?? {}),
    };
    if (resolvedTemplateId !== undefined) body.template_id = resolvedTemplateId;
    if (params.kbId !== undefined) body.kb_id = params.kbId;
    const started = unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/add_user_eval/`,
        { body, unwrap: null },
        options,
      ),
    );
    return this._maybeWaitColumn(datasetId, started, params.name, params, options);
  }

  async evaluateRows(
    datasetId: string,
    params: {
      readonly evalId: string;
      readonly rowIds: ReadonlyArray<string>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = {
      dataset_id: datasetId,
      eval_id: params.evalId,
      row_ids: [...params.rowIds],
      ...(params.extra ?? {}),
    };
    return unwrapResult(
      await this._t.raw("POST", "/model-hub/evaluate-rows/", { body, unwrap: null }, options),
    );
  }

  async startEvals(
    datasetId: string,
    params: {
      readonly userEvalIds?: ReadonlyArray<string>;
      readonly evalIds?: ReadonlyArray<string>;
      readonly extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { ...(params.extra ?? {}) };
    const resolvedIds = params.userEvalIds ?? params.evalIds;
    if (resolvedIds !== undefined) body.user_eval_ids = [...resolvedIds];
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/start_evals_process/`,
        { body, unwrap: null },
        options,
      ),
    );
  }

  async stopEval(datasetId: string, evalId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/stop_user_eval/${encodeURIComponent(evalId)}/`,
        { body: {}, unwrap: null },
        options,
      ),
    );
  }

  async evalStats(datasetId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "GET",
        `/model-hub/dataset/${encodeURIComponent(datasetId)}/eval-stats/`,
        { unwrap: null },
        options,
      ),
    );
  }

  async runApiColumn(
    datasetId: string,
    source: (ApiSource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body = "columnName" in source
      ? (() => {
          const typed = source as ApiSource;
          return {
            name: typed.columnName,
            url: typed.url,
            method: (typed.method ?? "POST").toUpperCase(),
            headers: typed.headers ?? {},
            ...(typed.body !== undefined ? { body: typed.body } : {}),
            ...(typed.outputPath !== undefined ? { output_path: typed.outputPath } : {}),
            ...(typed.timeoutSeconds !== undefined ? { timeout_seconds: typed.timeoutSeconds } : {}),
          };
        })()
      : { ...source };
    const started = unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/datasets/${encodeURIComponent(datasetId)}/add-api-column/`,
        { body, unwrap: null },
        options,
      ),
    );
    return this._maybeWaitColumn(datasetId, started, String(body.name ?? ""), source, options);
  }

  async runVectorDbColumn(
    datasetId: string,
    source: (VectorDBSource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body = "columnName" in source
      ? {
          name: source.columnName,
          vector_db_id: source.vectorDbId,
          query_column: source.queryColumn,
          top_k: source.topK ?? 5,
          ...(source.filters !== undefined ? { filters: source.filters } : {}),
        }
      : { ...source };
    const started = unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/datasets/${encodeURIComponent(datasetId)}/add_vector_db_column/`,
        { body, unwrap: null },
        options,
      ),
    );
    return this._maybeWaitColumn(datasetId, started, String(body.name ?? ""), source, options);
  }

  async runClassifyColumn(
    datasetId: string,
    source: (ClassifySource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body = "columnName" in source
      ? (() => {
          const typed = source as ClassifySource;
          return {
            name: typed.columnName,
            input_column: typed.inputColumn,
            labels: [...typed.labels],
            model: typed.model,
            ...(typed.instructions !== undefined ? { instructions: typed.instructions } : {}),
          };
        })()
      : { ...source };
    const started = unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/datasets/${encodeURIComponent(datasetId)}/classify-column/`,
        { body, unwrap: null },
        options,
      ),
    );
    return this._maybeWaitColumn(datasetId, started, String(body.name ?? ""), source, options);
  }

  async runConditionalColumn(
    datasetId: string,
    source: (ConditionalSource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body = "columnName" in source
      ? {
          name: source.columnName,
          conditions: source.conditions,
          ...(source.defaultValue !== undefined ? { default_value: source.defaultValue } : {}),
        }
      : { ...source };
    const started = unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/datasets/${encodeURIComponent(datasetId)}/conditional-column/`,
        { body, unwrap: null },
        options,
      ),
    );
    return this._maybeWaitColumn(datasetId, started, String(body.name ?? ""), source, options);
  }

  async runExtractJsonColumn(
    datasetId: string,
    source: (ExtractJsonSource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body = "columnName" in source
      ? {
          name: source.columnName,
          input_column: source.inputColumn,
          ...(source.jsonPath !== undefined ? { json_path: source.jsonPath } : {}),
          ...(source.schema !== undefined ? { schema: source.schema } : {}),
        }
      : { ...source };
    const started = unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/extract-json-column/`,
        { body, unwrap: null },
        options,
      ),
    );
    return this._maybeWaitColumn(datasetId, started, String(body.name ?? ""), source, options);
  }

  async runExtractEntities(
    datasetId: string,
    source: (ExtractEntitiesSource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body = "columnName" in source
      ? (() => {
          const typed = source as ExtractEntitiesSource;
          return {
            name: typed.columnName,
            input_column: typed.inputColumn,
            entities: [...typed.entities],
            ...(typed.model !== undefined ? { model: typed.model } : {}),
          };
        })()
      : { ...source };
    const started = unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/datasets/${encodeURIComponent(datasetId)}/extract-entities/`,
        { body, unwrap: null },
        options,
      ),
    );
    return this._maybeWaitColumn(datasetId, started, String(body.name ?? ""), source, options);
  }

  async rerunColumn(
    columnId: string,
    params: {
      readonly datasetId?: string;
      readonly rowIds?: ReadonlyArray<string>;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly sleep?: (ms: number) => Promise<void>;
      readonly extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { ...(params.extra ?? {}) };
    if (params.rowIds !== undefined) body.row_ids = [...params.rowIds];
    const started = unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/columns/${encodeURIComponent(columnId)}/rerun-operation/`,
        { body, unwrap: null },
        options,
      ),
    );
    const targetDataset = params.datasetId ?? String(started.dataset_id ?? "");
    if (params.wait && targetDataset) {
      return this._maybeWaitColumn(targetDataset, started, columnId, params, options);
    }
    return started;
  }

  async runOptimization(
    datasetId: string,
    params: {
      readonly promptTemplateId?: string;
      readonly evalIds?: ReadonlyArray<string>;
      readonly config?: Record<string, unknown>;
      readonly extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { dataset_id: datasetId, ...(params.extra ?? {}) };
    if (params.promptTemplateId !== undefined) body.prompt_template_id = params.promptTemplateId;
    if (params.evalIds !== undefined) body.eval_ids = [...params.evalIds];
    if (params.config !== undefined) body.config = params.config;
    return unwrapResult(
      await this._t.raw("POST", "/model-hub/optimisation/create/", { body, unwrap: null }, options),
    );
  }

  async waitForColumn(
    datasetId: string,
    columnNameOrId: string,
    params: {
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly sleep?: (ms: number) => Promise<void>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const timeoutMs = params.timeoutMs ?? 600_000;
    const pollIntervalMs = params.pollIntervalMs ?? 2_000;
    const sleep = params.sleep ?? defaultSleep;
    if (timeoutMs <= 0 || pollIntervalMs <= 0) {
      throw new RangeError("timeoutMs and pollIntervalMs must be positive");
    }
    const deadline = Date.now() + timeoutMs;
    while (true) {
      const table = await this._t.raw(
        "GET",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/get-dataset-table/`,
        { query: { column_config_only: "true" }, unwrap: null },
        options,
      );
      const col = findColumn(table, columnNameOrId);
      if (col) {
        const status = String(col.status ?? "").trim().toLowerCase();
        if (COLUMN_TERMINAL.has(status)) {
          return col;
        }
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        throw new Error(
          `column '${columnNameOrId}' on dataset ${datasetId} did not finish within ${timeoutMs}ms`,
        );
      }
      await sleep(Math.min(pollIntervalMs, remaining));
    }
  }

  async runExpressionColumn(
    datasetId: string,
    params: {
      readonly name: string;
      readonly expression: string;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly sleep?: (ms: number) => Promise<void>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const started = unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/add_expression_column/`,
        { body: { name: params.name, expression: params.expression, ...(params.extra ?? {}) }, unwrap: null },
        options,
      ),
    );
    return this._maybeWaitColumn(datasetId, started, params.name, params, options);
  }

  async compare(
    datasetId: string,
    params: { readonly compareDatasetIds: ReadonlyArray<string>; readonly extra?: Record<string, unknown> },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/datasets/${encodeURIComponent(datasetId)}/compare-datasets/`,
        { body: { compare_dataset_ids: [...params.compareDatasetIds], ...(params.extra ?? {}) }, unwrap: null },
        options,
      ),
    );
  }

  async compareAddEval(
    datasetId: string,
    payload: Record<string, unknown>,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/datasets/${encodeURIComponent(datasetId)}/compare-datasets/add-eval/`,
        { body: payload, unwrap: null },
        options,
      ),
    );
  }

  async compareStartEval(
    datasetId: string,
    payload: Record<string, unknown>,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/datasets/${encodeURIComponent(datasetId)}/compare-datasets/start-eval/`,
        { body: payload, unwrap: null },
        options,
      ),
    );
  }

  async stopOptimization(optimizationId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/dataset-optimization/${encodeURIComponent(optimizationId)}/stop/`,
        { body: {}, unwrap: null },
        options,
      ),
    );
  }

  async waitForOptimization(
    optimizationId: string,
    params: { readonly timeoutMs?: number; readonly pollIntervalMs?: number; readonly sleep?: (ms: number) => Promise<void> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const timeoutMs = params.timeoutMs ?? 600_000;
    const pollIntervalMs = params.pollIntervalMs ?? 2_000;
    const sleep = params.sleep ?? defaultSleep;
    if (timeoutMs <= 0 || pollIntervalMs <= 0) throw new RangeError("timeoutMs and pollIntervalMs must be positive");
    const deadline = Date.now() + timeoutMs;
    while (true) {
      const detail = unwrapResult(
        await this._t.raw(
          "GET",
          `/model-hub/dataset-optimization/${encodeURIComponent(optimizationId)}/`,
          { unwrap: null },
          options,
        ),
      );
      const status = String(detail.status ?? detail.state ?? "").trim().toLowerCase();
      if (COLUMN_TERMINAL.has(status)) return detail;
      const remaining = deadline - Date.now();
      if (remaining <= 0) throw new Error(`optimization ${optimizationId} did not finish within ${timeoutMs}ms`);
      await sleep(Math.min(pollIntervalMs, remaining));
    }
  }

  async runAgentGraph(
    graphId: string,
    params: { readonly rowIds?: ReadonlyArray<string>; readonly extra?: Record<string, unknown> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { ...(params.extra ?? {}) };
    if (params.rowIds) body.row_ids = [...params.rowIds];
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/agent-playground/graphs/${encodeURIComponent(graphId)}/dataset/execute/`,
        { body, unwrap: null },
        options,
      ),
    );
  }

  async runEvalDag(
    templateId: string,
    params: { readonly datasetId: string; readonly mapping?: Record<string, unknown>; readonly extra?: Record<string, unknown> },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { dataset_id: params.datasetId, ...(params.extra ?? {}) };
    if (params.mapping) body.mapping = params.mapping;
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/eval-templates/${encodeURIComponent(templateId)}/dag/runs/`,
        { body, unwrap: null },
        options,
      ),
    );
  }

  async scoreRunRemote(
    templateId: string,
    params: { readonly runId: string; readonly extra?: Record<string, unknown> },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/eval-templates/${encodeURIComponent(templateId)}/remote/score-run/`,
        { body: { run_id: params.runId, ...(params.extra ?? {}) }, unwrap: null },
        options,
      ),
    );
  }

  async getRemoteScoreJob(
    templateId: string,
    jobId: string,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "GET",
        `/model-hub/eval-templates/${encodeURIComponent(templateId)}/remote/jobs/${encodeURIComponent(jobId)}/`,
        { unwrap: null },
        options,
      ),
    );
  }

  async waitForRemoteScoreJob(
    templateId: string,
    jobId: string,
    params: { readonly timeoutMs?: number; readonly pollIntervalMs?: number; readonly sleep?: (ms: number) => Promise<void> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const timeoutMs = params.timeoutMs ?? 600_000;
    const pollIntervalMs = params.pollIntervalMs ?? 2_000;
    const sleep = params.sleep ?? defaultSleep;
    if (timeoutMs <= 0 || pollIntervalMs <= 0) throw new RangeError("timeoutMs and pollIntervalMs must be positive");
    const deadline = Date.now() + timeoutMs;
    while (true) {
      const job = await this.getRemoteScoreJob(templateId, jobId, options);
      const status = String(job.status ?? job.state ?? "").trim().toLowerCase();
      if (COLUMN_TERMINAL.has(status)) return job;
      const remaining = deadline - Date.now();
      if (remaining <= 0) throw new Error(`remote score job ${jobId} did not finish within ${timeoutMs}ms`);
      await sleep(Math.min(pollIntervalMs, remaining));
    }
  }

  async waitForSimulationExecution(
    executionId: string,
    params: { readonly timeoutMs?: number; readonly pollIntervalMs?: number; readonly sleep?: (ms: number) => Promise<void> } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const timeoutMs = params.timeoutMs ?? 600_000;
    const pollIntervalMs = params.pollIntervalMs ?? 2_000;
    const sleep = params.sleep ?? defaultSleep;
    if (timeoutMs <= 0 || pollIntervalMs <= 0) throw new RangeError("timeoutMs and pollIntervalMs must be positive");
    const deadline = Date.now() + timeoutMs;
    while (true) {
      const detail = unwrapResult(
        await this._t.raw(
          "GET",
          `/simulate/executions/${encodeURIComponent(executionId)}/`,
          { unwrap: null },
          options,
        ),
      );
      const status = String(detail.status ?? detail.state ?? "").trim().toLowerCase();
      if (COLUMN_TERMINAL.has(status)) return detail;
      const remaining = deadline - Date.now();
      if (remaining <= 0) throw new Error(`simulation execution ${executionId} did not finish within ${timeoutMs}ms`);
      await sleep(Math.min(pollIntervalMs, remaining));
    }
  }

  async createVersionEvaluation(
    payload: Record<string, unknown>,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw("POST", "/model-hub/version-evaluations/", { body: payload, unwrap: null }, options),
    );
  }

  async getVersionEvaluation(evalId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "GET",
        `/model-hub/version-evaluations/${encodeURIComponent(evalId)}/`,
        { unwrap: null },
        options,
      ),
    );
  }

  async versionEvaluationVerdicts(evalId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "GET",
        `/model-hub/version-evaluations/${encodeURIComponent(evalId)}/verdicts/`,
        { unwrap: null },
        options,
      ),
    );
  }

  async cancelVersionEvaluation(evalId: string, options?: RequestOptions): Promise<Record<string, unknown>> {
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/version-evaluations/${encodeURIComponent(evalId)}/cancel/`,
        { body: {}, unwrap: null },
        options,
      ),
    );
  }
}
