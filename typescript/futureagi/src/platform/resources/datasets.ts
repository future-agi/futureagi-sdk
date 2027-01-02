// Hand-written additions to `client.datasets`.
//
// Exposes typed column-run sources and native methods for every dataset run
// option: experiments, prompt columns, selected-row prompt/eval runs,
// evaluations, API/webhook columns, vector DB retrieval, classification,
// conditional columns, JSON extraction, entity extraction, custom Python code,
// expression columns, column reruns, optimization, and column/execution polling.

import { DatasetsResource } from "./base";
import { RequestOptions } from "../transport";
import { isResultColumn, storedValue } from "../../datasets/types";
import { asList, oneList } from "../../utils/lists";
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

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const VALID_RERUN_OPERATIONS = new Set<string>([
  "classify",
  "extract_entities",
  "extract_json",
  "execute_code",
  "conditional",
  "vector_db",
  "api_call",
]);

const VALID_RERUN_SCOPES = new Set<string>(["all", "changed", "failed"]);

const SOURCE_TO_RERUN_OP: Record<string, string> = {
  classify: "classify",
  classification: "classify",
  extract_entities: "extract_entities",
  extracted_entities: "extract_entities",
  entity_extraction: "extract_entities",
  extract_json: "extract_json",
  extracted_json: "extract_json",
  json_extraction: "extract_json",
  execute_code: "execute_code",
  python_code: "execute_code",
  code: "execute_code",
  conditional: "conditional",
  vector_db: "vector_db",
  vectordb: "vector_db",
  retrieval: "vector_db",
  api_call: "api_call",
  api: "api_call",
};

export interface ApiSource {
  readonly columnName: string;
  readonly url: string;
  readonly method?: string;
  readonly headers?: Record<string, unknown>;
  readonly body?: Record<string, unknown> | string;
  readonly outputPath?: string;
  readonly timeoutSeconds?: number;
  readonly outputType?: string;
  readonly params?: Record<string, unknown>;
  readonly concurrency?: number;
  readonly secretId?: string;
}

export interface VectorDBSource {
  readonly columnName?: string;
  readonly vectorDbId?: string;
  readonly queryColumn?: string;
  readonly topK?: number;
  readonly filters?: Record<string, unknown>;
  readonly columnId?: string;
  readonly subType?: string;
  readonly apiKey?: string;
  readonly newColumnName?: string;
  readonly collectionName?: string;
  readonly url?: string;
  readonly searchType?: string;
  readonly key?: string;
  readonly limit?: number;
  readonly indexName?: string;
  readonly namespace?: string;
  readonly embeddingConfig?: Record<string, unknown>;
  readonly concurrency?: number;
  readonly queryKey?: string;
  readonly vectorLength?: number;
}

export interface ClassifySource {
  readonly columnName?: string;
  readonly inputColumn?: string;
  readonly labels: ReadonlyArray<string>;
  readonly model?: string;
  readonly instructions?: string;
  readonly columnId?: string;
  readonly newColumnName?: string;
  readonly languageModelId?: string;
  readonly concurrency?: number;
}

export interface ConditionalSource {
  readonly columnName?: string;
  readonly conditions?: ReadonlyArray<Record<string, unknown>>;
  readonly defaultValue?: unknown;
  readonly newColumnName?: string;
  readonly config?: ReadonlyArray<Record<string, unknown>>;
  readonly concurrency?: number;
}

export interface ExtractJsonSource {
  readonly columnName?: string;
  readonly inputColumn?: string;
  readonly jsonPath?: string;
  readonly schema?: Record<string, unknown>;
  readonly columnId?: string;
  readonly jsonKey?: string;
  readonly newColumnName?: string;
  readonly concurrency?: number;
}

export interface ExtractEntitiesSource {
  readonly columnName?: string;
  readonly inputColumn?: string;
  readonly entities?: ReadonlyArray<string>;
  readonly model?: string;
  readonly columnId?: string;
  readonly instruction?: string;
  readonly languageModelId?: string;
  readonly newColumnName?: string;
  readonly concurrency?: number;
}

export interface CodeSource {
  readonly code: string;
  readonly newColumnName?: string;
  readonly columnName?: string;
  readonly concurrency?: number;
  readonly timeoutS?: number;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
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

function unwrapResult(res: unknown): Record<string, unknown> {
  if (isRecord(res) && "result" in res) {
    const inner = res.result;
    return isRecord(inner) ? { ...inner } : { result: inner };
  }
  return isRecord(res) ? { ...res } : { result: res };
}

function coerceOptionalStr(primary: unknown, fallback?: unknown): string | undefined {
  for (const cand of [primary, fallback]) {
    if (cand !== undefined && cand !== null && String(cand) !== "") {
      return String(cand);
    }
  }
  return undefined;
}

function normalizeApiKv(raw: unknown): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  if (!isRecord(raw)) return out;
  for (const [key, val] of Object.entries(raw)) {
    if (isRecord(val) && "type" in val && "value" in val) {
      out[String(key)] = { ...val };
    } else {
      out[String(key)] = {
        type: "PlainText",
        value: typeof val === "string" ? val : val == null ? "" : String(val),
      };
    }
  }
  return out;
}

function normalizeDynamicPayload(source: unknown, kind: string): Record<string, unknown> {
  if (!isRecord(source)) {
    throw new TypeError(`Unsupported dataset column source: ${typeof source}`);
  }
  const raw = { ...source };
  if (kind === "api") {
    if ("column_name" in raw && isRecord(raw.config)) {
      const cfg = { ...raw.config };
      if ("headers" in cfg) cfg.headers = normalizeApiKv(cfg.headers);
      if ("params" in cfg) cfg.params = normalizeApiKv(cfg.params);
      const out: Record<string, unknown> = { column_name: raw.column_name, config: cfg };
      if (raw.concurrency !== undefined) out.concurrency = Math.trunc(Number(raw.concurrency));
      return out;
    }
    const columnName = String(raw.columnName ?? raw.column_name ?? raw.name ?? "");
    const url = String(raw.url ?? "");
    const method = String(raw.method ?? "POST").toUpperCase();
    const outputType = String(raw.outputType ?? raw.output_type ?? "string");
    const cfg: Record<string, unknown> = {
      url,
      method,
      output_type: outputType,
      params: normalizeApiKv(raw.params),
      headers: normalizeApiKv(raw.headers),
      body: isRecord(raw.body) ? { ...raw.body } : raw.body !== undefined ? raw.body : {},
    };
    const outputPath = coerceOptionalStr(raw.outputPath, raw.output_path);
    if (outputPath !== undefined) cfg.output_path = outputPath;
    const timeoutSeconds = raw.timeoutSeconds ?? raw.timeout_seconds;
    if (timeoutSeconds !== undefined) cfg.timeout_seconds = timeoutSeconds;
    const secretId = coerceOptionalStr(raw.secretId, raw.secret_id);
    if (secretId !== undefined) cfg.secret_id = secretId;
    return {
      column_name: columnName,
      config: cfg,
      concurrency: Math.trunc(Number(raw.concurrency ?? 5)),
    };
  }
  if (kind === "vector_db") {
    const resolvedCol = coerceOptionalStr(raw.columnId ?? raw.column_id, raw.queryColumn ?? raw.query_column);
    const resolvedSubType = coerceOptionalStr(raw.subType ?? raw.sub_type, raw.vectorDbId ?? raw.vector_db_id);
    if (!resolvedCol) throw new Error("VectorDBSource requires columnId (or queryColumn)");
    if (!resolvedSubType) throw new Error("VectorDBSource requires subType (or vectorDbId)");
    const payload: Record<string, unknown> = {
      column_id: resolvedCol,
      sub_type: resolvedSubType,
      api_key: String(raw.apiKey ?? raw.api_key ?? ""),
      concurrency: Math.trunc(Number(raw.concurrency ?? 5)),
    };
    const resolvedName = coerceOptionalStr(
      raw.newColumnName ?? raw.new_column_name,
      raw.columnName ?? raw.column_name ?? raw.name,
    );
    if (resolvedName !== undefined) payload.new_column_name = resolvedName;
    const topK = raw.topK ?? raw.top_k;
    if (topK !== undefined && topK !== null) payload.top_k = Math.trunc(Number(topK));
    const optionalFieldMap = [
      ["collectionName", "collection_name"],
      ["url", "url"],
      ["searchType", "search_type"],
      ["key", "key"],
      ["limit", "limit"],
      ["indexName", "index_name"],
      ["namespace", "namespace"],
      ["queryKey", "query_key"],
      ["vectorLength", "vector_length"],
    ] as const;
    for (const [camel, snake] of optionalFieldMap) {
      const val = raw[camel] ?? raw[snake];
      if (val !== undefined && val !== null) payload[snake] = val;
    }
    const embeddingCfg = raw.embeddingConfig ?? raw.embedding_config;
    if (isRecord(embeddingCfg)) payload.embedding_config = { ...embeddingCfg };
    return payload;
  }
  if (kind === "classify") {
    const resolvedCol = coerceOptionalStr(raw.columnId ?? raw.column_id, raw.inputColumn ?? raw.input_column);
    if (!resolvedCol) throw new Error("ClassifySource requires columnId (or inputColumn)");
    const labels = asList<unknown>(raw.labels ?? []);
    const payload: Record<string, unknown> = {
      column_id: resolvedCol,
      labels,
      language_model_id: coerceOptionalStr(raw.languageModelId ?? raw.language_model_id, raw.model) ?? "gpt-4o",
      concurrency: Math.trunc(Number(raw.concurrency ?? 5)),
    };
    const resolvedName = coerceOptionalStr(
      raw.newColumnName ?? raw.new_column_name,
      raw.columnName ?? raw.column_name ?? raw.name,
    );
    if (resolvedName !== undefined) payload.new_column_name = resolvedName;
    return payload;
  }
  if (kind === "conditional") {
    const resolvedName = coerceOptionalStr(
      raw.newColumnName ?? raw.new_column_name,
      raw.columnName ?? raw.column_name ?? raw.name,
    );
    if (!resolvedName) throw new Error("ConditionalSource requires newColumnName (or columnName)");
    const rawCfg = oneList<unknown>({ config: raw.config, conditions: raw.conditions }) ?? [];
    return {
      new_column_name: resolvedName,
      config: rawCfg.map((c) => (isRecord(c) ? { ...c } : c)),
      concurrency: Math.trunc(Number(raw.concurrency ?? 5)),
    };
  }
  if (kind === "extract_json") {
    const resolvedCol = coerceOptionalStr(raw.columnId ?? raw.column_id, raw.inputColumn ?? raw.input_column);
    const resolvedKey = coerceOptionalStr(raw.jsonKey ?? raw.json_key, raw.jsonPath ?? raw.json_path);
    if (!resolvedCol) throw new Error("ExtractJsonSource requires columnId (or inputColumn)");
    if (!resolvedKey) throw new Error("ExtractJsonSource requires jsonKey (or jsonPath)");
    const payload: Record<string, unknown> = {
      column_id: resolvedCol,
      json_key: resolvedKey,
      concurrency: Math.trunc(Number(raw.concurrency ?? 5)),
    };
    const resolvedName = coerceOptionalStr(
      raw.newColumnName ?? raw.new_column_name,
      raw.columnName ?? raw.column_name ?? raw.name,
    );
    if (resolvedName !== undefined) payload.new_column_name = resolvedName;
    return payload;
  }
  if (kind === "extract_entities") {
    const resolvedCol = coerceOptionalStr(raw.columnId ?? raw.column_id, raw.inputColumn ?? raw.input_column);
    let resolvedInstruction = coerceOptionalStr(raw.instruction, undefined);
    const entities = asList<unknown>(raw.entities ?? []);
    if (resolvedInstruction && entities.length > 0) {
      throw new Error("Give ExtractEntitiesSource either instruction or entities, not both.");
    }
    if (entities.length > 0) {
      resolvedInstruction = `Extract entities: ${entities.map((e) => String(e)).join(", ")}`;
    }
    if (!resolvedCol) throw new Error("ExtractEntitiesSource requires columnId (or inputColumn)");
    if (!resolvedInstruction) throw new Error("ExtractEntitiesSource requires instruction (or entities)");
    const payload: Record<string, unknown> = {
      column_id: resolvedCol,
      instruction: resolvedInstruction,
      language_model_id: coerceOptionalStr(raw.languageModelId ?? raw.language_model_id, raw.model) ?? "gpt-4o",
      concurrency: Math.trunc(Number(raw.concurrency ?? 5)),
    };
    const resolvedName = coerceOptionalStr(
      raw.newColumnName ?? raw.new_column_name,
      raw.columnName ?? raw.column_name ?? raw.name,
    );
    if (resolvedName !== undefined) payload.new_column_name = resolvedName;
    return payload;
  }
  if (kind === "code") {
    const payload: Record<string, unknown> = {
      code: String(raw.code ?? ""),
      concurrency: Math.trunc(Number(raw.concurrency ?? 5)),
    };
    const resolvedName = coerceOptionalStr(
      raw.newColumnName ?? raw.new_column_name,
      raw.columnName ?? raw.column_name ?? raw.name,
    );
    if (resolvedName !== undefined) payload.new_column_name = resolvedName;
    const timeoutS = raw.timeoutS ?? raw.timeout_s;
    if (timeoutS !== undefined && timeoutS !== null) payload.timeout_s = Math.trunc(Number(timeoutS));
    return payload;
  }
  return raw;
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

function needsColumnUuidLookup(colRef: unknown): colRef is string {
  return typeof colRef === "string" && colRef.length > 0 && !UUID_RE.test(colRef);
}

function inferRerunOpFromColumn(col: Record<string, unknown> | null): string | undefined {
  if (!col) return undefined;
  for (const key of ["operation_type", "source", "origin_type"] as const) {
    const raw = col[key];
    if (typeof raw === "string" && raw.trim()) {
      const norm = raw.trim().toLowerCase().replace(/-/g, "_").replace(/ /g, "_");
      if (VALID_RERUN_OPERATIONS.has(norm)) return norm;
      if (norm in SOURCE_TO_RERUN_OP) return SOURCE_TO_RERUN_OP[norm];
    }
  }
  return undefined;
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
          output = cell.value !== undefined ? cell.value : cell.output !== undefined ? cell.output : cell.response ?? null;
          score = cell.score !== undefined ? cell.score : cell.eval_score ?? null;
          break;
        }
      }
    } else if (isRecord(cells)) {
      const match = colId in cells ? cells[colId] : cells[colName];
      if (isRecord(match)) {
        cellDetail = { ...match };
        output = match.value !== undefined ? match.value : match.output !== undefined ? match.output : match.response ?? null;
        score = match.score !== undefined ? match.score : match.eval_score ?? null;
      } else if (match !== undefined) {
        output = match;
      }
    } else if (colId && isRecord(row[colId])) {
      // The table endpoint answers with the cells of a row keyed by the id of their column.
      cellDetail = { ...row[colId] };
      output = cellDetail.cell_value ?? null;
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
  for (const key of ["new_column_id", "column_id", "eval_id", "id", "new_column_name", "name", "column_name"] as const) {
    const val = result[key];
    if (val !== undefined && val !== null && val !== "") {
      return String(val);
    }
  }
  return fallbackName ?? "";
}

function payloadFallbackName(payload: Record<string, unknown>): string {
  return String(payload.new_column_name ?? payload.column_name ?? payload.name ?? "");
}

type ColumnWaitOptions = {
  readonly wait?: boolean;
  readonly timeoutMs?: number;
  readonly pollIntervalMs?: number;
  readonly sleep?: (ms: number) => Promise<void>;
};

/** A dataset row normalized for code-first experiment runners. */
export interface DatasetExample {
  readonly row_id: string;
  readonly values: Record<string, unknown>;
}

export interface GetExamplesOptions {
  /** Maximum rows to return. Omit to fetch all available rows. */
  readonly limit?: number;
  /** Zero-based row offset applied after fetching pages. */
  readonly offset?: number;
  /** Page size sent to the dataset table endpoint. */
  readonly pageSize?: number;
  readonly search?: string | Record<string, unknown>;
  readonly filters?: string;
  readonly exactSnapshot?: boolean;
  readonly options?: RequestOptions;
}

export interface DatasetExamplesResult {
  readonly examples: DatasetExample[];
  readonly total: number;
  readonly has_more: boolean;
  readonly columns?: string[];
}

/** `client.datasets`: generated `datasets.*` methods plus native dataset-run options. */
export class Datasets extends DatasetsResource {
  /**
   * Fetch dataset rows as `{ row_id, values }` records for local SDK runners.
   * The table endpoint is paginated; callers can pass `limit` or omit it to
   * consume every available page. An evaluation without a result is null, as in
   * `Dataset.download`.
   */
  async getExamples(
    datasetId: string,
    params: GetExamplesOptions = {},
  ): Promise<DatasetExamplesResult> {
    const id = String(datasetId ?? "").trim();
    if (!id) throw new Error("datasetId must be a non-empty string");
    const limit = params.limit === undefined ? undefined : Math.max(0, Math.trunc(params.limit));
    if (limit !== undefined && !Number.isFinite(limit)) throw new Error("limit must be finite");
    const offset = Math.max(0, Math.trunc(params.offset ?? 0));
    const pageSize = Math.max(1, Math.min(1000, Math.trunc(params.pageSize ?? 100)));
    const examples: DatasetExample[] = [];
    const columns: string[] = [];
    let pageIndex = 0;
    let hasMore = true;
    let total: number | undefined;

    const appendColumns = (data: Record<string, unknown>): void => {
      const raw = data.column_config ?? data.columns;
      if (!Array.isArray(raw)) return;
      for (const col of raw) {
        if (!isRecord(col)) continue;
        const name = String(col.name ?? col.id ?? "").trim();
        if (name && !columns.includes(name)) columns.push(name);
      }
    };
    const appendRows = (data: Record<string, unknown>): number => {
      appendColumns(data);
      const rawRows = extractTableRows(data);
      const config = Array.isArray(data.column_config)
        ? data.column_config.filter(isRecord)
        : Array.isArray(data.columns)
          ? data.columns.filter(isRecord)
          : [];
      const idToName = new Map<string, string>();
      const resultColumns = new Map<string, { source: unknown; data_type: unknown }>();
      for (const col of config) {
        const cid = String(col.id ?? "").trim();
        const name = String(col.name ?? cid).trim();
        if (cid && name) idToName.set(cid, name);
        const column = { source: col.origin_type ?? col.source, data_type: col.data_type };
        if (name && isResultColumn(column)) resultColumns.set(name, column);
      }
      // The cell of a stopped or running evaluation still holds the result of the run before.
      const valueOf = (name: string, value: unknown, cell: unknown): unknown => {
        const column = resultColumns.get(name);
        if (!column) return value;
        const status = isRecord(cell) ? cell.status : undefined;
        return storedValue(column, { value: value === cell && status !== undefined ? null : value, status });
      };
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
            const name = String(cell.column_name ?? cell.columnName ?? idToName.get(cid) ?? cid).trim();
            if (!name) continue;
            values[name] = valueOf(name, cell.value ?? cell.cell_value ?? cell.cellValue ?? cell.output ?? null, cell);
          }
        } else if (isRecord(cells)) {
          for (const [key, cell] of Object.entries(cells)) {
            const name = idToName.get(key) ?? key;
            if (isRecord(cell)) {
              const empty = ["value", "cell_value", "cellValue", "output"].some((k) => k in cell) ? null : cell;
              values[name] = valueOf(name, cell.value ?? cell.cell_value ?? cell.cellValue ?? cell.output ?? empty, cell);
            } else {
              values[name] = valueOf(name, cell, cell);
            }
          }
        } else if (isRecord(raw.values)) {
          for (const [key, value] of Object.entries(raw.values)) values[idToName.get(key) ?? key] = value;
        } else {
          for (const [key, value] of Object.entries(raw)) {
            if (["id", "row_id", "rowId", "order", "dataset_id", "workspace_id", "cells"].includes(key)) continue;
            const name = idToName.get(key) ?? key;
            if (isRecord(value) && ("value" in value || "cell_value" in value || "cellValue" in value)) {
              values[name] = valueOf(name, value.value ?? value.cell_value ?? value.cellValue ?? null, value);
            } else {
              values[name] = valueOf(name, value, value);
            }
          }
        }
        examples.push({ row_id: rowId, values });
      }
      return rawRows.length;
    };

    // A hard cap prevents malformed metadata from causing an unbounded loop.
    for (let page = 0; page < 10000 && hasMore; page += 1) {
      const raw = await this._t.raw(
        "GET",
        `/model-hub/develops/${encodeURIComponent(id)}/get-dataset-table/`,
        {
          query: {
            page_size: pageSize,
            current_page_index: pageIndex,
            ...(params.search !== undefined
              ? {
                  search: JSON.stringify(
                    isRecord(params.search)
                      ? params.search
                      : { key: String(params.search), type: ["text"] },
                  ),
                }
              : {}),
            ...(params.filters !== undefined ? { filters: params.filters } : {}),
            ...(params.exactSnapshot !== undefined ? { exact_snapshot: params.exactSnapshot } : {}),
          },
          unwrap: null,
        },
        params.options,
      );
      const data = unwrapResult(raw);
      const count = appendRows(data);
      const metadata = isRecord(data.metadata) ? data.metadata : {};
      const rawTotal = data.total ?? metadata.total ?? metadata.total_rows;
      if (typeof rawTotal === "number" && Number.isFinite(rawTotal)) total = rawTotal;
      if (limit !== undefined && examples.length >= offset + limit) {
        hasMore = total !== undefined ? offset + limit < total : count >= pageSize;
        break;
      }
      if (metadata.has_more === false || data.has_more === false) {
        hasMore = false;
      } else if (metadata.has_more === true || data.has_more === true) {
        hasMore = true;
      } else if (typeof metadata.total_pages === "number" || typeof data.total_pages === "number") {
        const totalPages = Number(metadata.total_pages ?? data.total_pages);
        hasMore = pageIndex + 1 < totalPages;
      } else {
        hasMore = count >= pageSize && count > 0;
      }
      if (hasMore) pageIndex += 1;
      if (count === 0) hasMore = false;
    }
    const sliced = examples.slice(offset, limit === undefined ? undefined : offset + limit);
    const resolvedTotal = total ?? examples.length;
    return {
      examples: sliced,
      total: resolvedTotal,
      has_more: hasMore || offset + sliced.length < resolvedTotal,
      columns,
    };
  }

  private async _resolveColumnUuid(
    datasetId: string,
    colRef: string,
    options?: RequestOptions,
  ): Promise<string> {
    if (!needsColumnUuidLookup(colRef)) return colRef;
    const table = await this._t.raw(
      "GET",
      `/model-hub/develops/${encodeURIComponent(datasetId)}/get-dataset-table/`,
      { query: { column_config_only: "true" }, unwrap: null },
      options,
    );
    const found = findColumn(table, colRef);
    if (found && found.id) return String(found.id);
    return colRef;
  }

  private async _resolveDynamicColumnRefs(
    datasetId: string,
    payload: Record<string, unknown>,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    if (needsColumnUuidLookup(payload.column_id)) {
      payload.column_id = await this._resolveColumnUuid(datasetId, payload.column_id, options);
    }
    return payload;
  }

  private async _maybeWaitColumn(
    datasetId: string,
    started: Record<string, unknown>,
    fallbackName: string,
    waitOpts?: ColumnWaitOptions,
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

  private async _runDynamicColumn(
    datasetId: string,
    path: string,
    source: unknown,
    kind: string,
    waitOpts?: ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const payload = await this._resolveDynamicColumnRefs(
      datasetId,
      normalizeDynamicPayload(source, kind),
      options,
    );
    const started = unwrapResult(
      await this._t.raw("POST", path, { body: payload, unwrap: null }, options),
    );
    return this._maybeWaitColumn(datasetId, started, payloadFallbackName(payload), waitOpts, options);
  }

  runExperiment(
    datasetId: string,
    params: {
      readonly name: string;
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
      messages: params.messages === undefined ? undefined : asList(params.messages),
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
    const ids = oneList<string>({ runPromptIds: params.runPromptIds, columnId: params.columnId }) ?? [];
    if (ids.length === 0) {
      throw new Error("runPromptIds (or columnId) is required");
    }
    const body: Record<string, unknown> = {
      run_prompt_ids: ids,
      row_ids: asList(params.rowIds),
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
      readonly evalType?: string;
      readonly saveAsTemplate?: boolean;
      readonly experimentId?: string;
      readonly compositeWeightOverrides?: Record<string, unknown>;
      readonly pinnedVersionId?: string;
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
    if (params.evalType !== undefined) body.eval_type = params.evalType;
    if (params.saveAsTemplate !== undefined) body.save_as_template = Boolean(params.saveAsTemplate);
    if (params.experimentId !== undefined) body.experiment_id = params.experimentId;
    if (params.compositeWeightOverrides !== undefined) {
      body.composite_weight_overrides = { ...params.compositeWeightOverrides };
    }
    if (params.pinnedVersionId !== undefined) body.pinned_version_id = params.pinnedVersionId;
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
    _datasetId: string,
    params: {
      readonly userEvalMetricIds?: ReadonlyArray<string>;
      readonly evalIds?: ReadonlyArray<string>;
      readonly evalId?: string;
      readonly rowIds: ReadonlyArray<string>;
      readonly selectedAllRows?: boolean;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const resolvedIds =
      oneList<string>({
        userEvalMetricIds: params.userEvalMetricIds,
        evalIds: params.evalIds,
        evalId: params.evalId,
      }) ?? [];
    if (resolvedIds.length === 0) {
      throw new Error("userEvalMetricIds (or evalId) is required");
    }
    const body: Record<string, unknown> = {
      user_eval_metric_ids: resolvedIds,
      row_ids: asList(params.rowIds),
      selected_all_rows: Boolean(params.selectedAllRows),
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
      readonly experimentId?: string;
      readonly failedOnly?: boolean;
      readonly extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { ...(params.extra ?? {}) };
    const resolvedIds = oneList<string>({ userEvalIds: params.userEvalIds, evalIds: params.evalIds });
    if (resolvedIds !== undefined) body.user_eval_ids = resolvedIds;
    if (params.experimentId !== undefined) body.experiment_id = params.experimentId;
    if (params.failedOnly !== undefined) body.failed_only = Boolean(params.failedOnly);
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/start_evals_process/`,
        { body, unwrap: null },
        options,
      ),
    );
  }

  async stopEval(
    datasetId: string,
    evalId: string,
    params?: { readonly experimentId?: string },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>>;
  async stopEval(
    datasetId: string,
    evalId: string,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>>;
  async stopEval(
    datasetId: string,
    evalId: string,
    paramsOrOptions?: { readonly experimentId?: string } | RequestOptions,
    maybeOptions?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const isParams =
      isRecord(paramsOrOptions) && "experimentId" in paramsOrOptions && !isRequestOptionsLike(paramsOrOptions);
    const body: Record<string, unknown> = {};
    if (isParams && paramsOrOptions.experimentId !== undefined) {
      body.experiment_id = paramsOrOptions.experimentId;
    }
    const options = isParams
      ? maybeOptions
      : (paramsOrOptions as RequestOptions | undefined) ?? maybeOptions;
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/stop_user_eval/${encodeURIComponent(evalId)}/`,
        { body, unwrap: null },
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
    return this._runDynamicColumn(
      datasetId,
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/add-api-column/`,
      source,
      "api",
      source,
      options,
    );
  }

  async runVectorDbColumn(
    datasetId: string,
    source: (VectorDBSource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._runDynamicColumn(
      datasetId,
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/add_vector_db_column/`,
      source,
      "vector_db",
      source,
      options,
    );
  }

  async runClassifyColumn(
    datasetId: string,
    source: (ClassifySource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._runDynamicColumn(
      datasetId,
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/classify-column/`,
      source,
      "classify",
      source,
      options,
    );
  }

  async runConditionalColumn(
    datasetId: string,
    source: (ConditionalSource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._runDynamicColumn(
      datasetId,
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/conditional-column/`,
      source,
      "conditional",
      source,
      options,
    );
  }

  async runExtractJsonColumn(
    datasetId: string,
    source: (ExtractJsonSource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._runDynamicColumn(
      datasetId,
      `/model-hub/develops/${encodeURIComponent(datasetId)}/extract-json-column/`,
      source,
      "extract_json",
      source,
      options,
    );
  }

  async runExtractEntities(
    datasetId: string,
    source: (ExtractEntitiesSource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._runDynamicColumn(
      datasetId,
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/extract-entities/`,
      source,
      "extract_entities",
      source,
      options,
    );
  }

  async runCodeColumn(
    datasetId: string,
    source: (CodeSource | Record<string, unknown>) & ColumnWaitOptions,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return this._runDynamicColumn(
      datasetId,
      `/model-hub/datasets/${encodeURIComponent(datasetId)}/execute-code/`,
      source,
      "code",
      source,
      options,
    );
  }

  async rerunColumn(
    columnId: string,
    params: {
      readonly operationType?: string;
      readonly config?: Record<string, unknown>;
      readonly scope?: string;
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
    if (params.rowIds !== undefined) {
      // rerun-operation reruns a whole column by scope; it has no row selection.
      throw new Error(
        "rerunColumn cannot rerun selected rows; pass scope 'all', 'changed' or 'failed' instead of rowIds",
      );
    }
    let resolvedOp = params.operationType;
    if (!resolvedOp && params.datasetId) {
      const table = await this._t.raw(
        "GET",
        `/model-hub/develops/${encodeURIComponent(params.datasetId)}/get-dataset-table/`,
        { query: { column_config_only: "true" }, unwrap: null },
        options,
      );
      resolvedOp = inferRerunOpFromColumn(findColumn(table, columnId));
    }
    if (!resolvedOp || !VALID_RERUN_OPERATIONS.has(resolvedOp)) {
      throw new Error(
        `operationType is required and must be one of ${[...VALID_RERUN_OPERATIONS].sort().join(", ")}`,
      );
    }
    const scope = params.scope ?? "all";
    if (!VALID_RERUN_SCOPES.has(scope)) {
      throw new Error(`scope must be one of ${[...VALID_RERUN_SCOPES].sort().join(", ")}`);
    }
    const body: Record<string, unknown> = {
      operation_type: resolvedOp,
      ...(params.extra ?? {}),
    };
    // "all" is the server default; servers without `scope` refuse the field.
    if (scope !== "all") body.scope = scope;
    if (params.config !== undefined) body.config = { ...params.config };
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
      readonly name?: string;
      readonly optimizeType?: string;
      readonly modelConfig?: Record<string, unknown>;
      readonly columnId?: string;
      readonly messages?: ReadonlyArray<Record<string, unknown>>;
      readonly userEvalTemplateIds?: ReadonlyArray<string>;
      readonly evalIds?: ReadonlyArray<string>;
      readonly userEvalTemplateMapping?: Record<string, unknown>;
      readonly promptName?: string;
      readonly promptTemplateId?: string;
      readonly optimizerAlgorithm?: string;
      readonly optimizerModelId?: string;
      readonly optimizerConfig?: Record<string, unknown>;
      readonly config?: Record<string, unknown>;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly sleep?: (ms: number) => Promise<void>;
      readonly extra?: Record<string, unknown>;
    } = {},
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const resolvedEvals =
      oneList<string>({ userEvalTemplateIds: params.userEvalTemplateIds, evalIds: params.evalIds }) ?? [];
    const resolvedCol = params.columnId ?? params.promptTemplateId;
    const extraCopy: Record<string, unknown> = { ...(params.extra ?? {}) };
    const resolvedName =
      params.name ??
      (typeof extraCopy.optimization_name === "string"
        ? extraCopy.optimization_name
        : `optimization-${datasetId.slice(0, 8)}`);
    delete extraCopy.optimization_name;

    let path: string;
    let body: Record<string, unknown>;
    if (params.optimizerAlgorithm !== undefined) {
      if (!resolvedCol) {
        throw new Error("columnId is required when optimizerAlgorithm is specified");
      }
      if (params.messages !== undefined && params.messages !== null) {
        throw new Error("messages cannot be sent with optimizerAlgorithm: it optimizes the prompt of columnId");
      }
      delete extraCopy.prompt_template_id;
      path = "/model-hub/dataset-optimization/";
      body = {
        name: resolvedName,
        column_id: resolvedCol,
        optimizer_algorithm: params.optimizerAlgorithm,
        optimizer_config: { ...(params.optimizerConfig ?? params.config ?? {}) },
        user_eval_template_ids: resolvedEvals,
        ...extraCopy,
      };
      if (params.optimizerModelId !== undefined) body.optimizer_model_id = params.optimizerModelId;
    } else {
      path = "/model-hub/optimisation/create/";
      let resolvedModelCfg = params.modelConfig ? { ...params.modelConfig } : {};
      if (Object.keys(resolvedModelCfg).length === 0 && params.optimizerModelId) {
        resolvedModelCfg = { model_name: params.optimizerModelId };
      }
      body = {
        name: resolvedName,
        dataset_id: datasetId,
        optimize_type: params.optimizeType ?? "PROMPT_TEMPLATE",
        model_config: resolvedModelCfg,
        ...extraCopy,
      };
      if (resolvedCol !== undefined) body.column_id = resolvedCol;
      if (params.messages !== undefined) body.messages = asList(params.messages).map((m) => ({ ...m }));
      if (resolvedEvals.length > 0) body.user_eval_template_ids = resolvedEvals;
      const mapping = params.userEvalTemplateMapping ?? params.config;
      if (isRecord(mapping)) body.user_eval_template_mapping = { ...mapping };
      if (params.promptName !== undefined) body.prompt_name = params.promptName;
    }

    const started = unwrapResult(
      await this._t.raw("POST", path, { body, unwrap: null }, options),
    );
    if (params.wait) {
      const optId = String(started.id ?? started.optimization_id ?? "");
      if (optId) {
        const final = await this.waitForOptimization(
          optId,
          {
            timeoutMs: params.timeoutMs,
            pollIntervalMs: params.pollIntervalMs,
            sleep: params.sleep,
          },
          options,
        );
        return { ...started, ...final };
      }
    }
    return started;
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
      readonly name?: string;
      readonly newColumnName?: string;
      readonly expression?: string;
      readonly expr?: string;
      readonly reads?: ReadonlyArray<string>;
      readonly dryRun?: boolean;
      readonly firstNRows?: number;
      readonly columnId?: string;
      readonly scope?: string;
      readonly wait?: boolean;
      readonly timeoutMs?: number;
      readonly pollIntervalMs?: number;
      readonly sleep?: (ms: number) => Promise<void>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const resolvedExpr = params.expr ?? params.expression;
    if (resolvedExpr === undefined) {
      throw new Error("expr (or expression) is required");
    }
    const resolvedName = coerceOptionalStr(params.newColumnName, params.name) ?? "";
    const body: Record<string, unknown> = { expr: resolvedExpr, ...(params.extra ?? {}) };
    if (resolvedName) body.new_column_name = resolvedName;
    if (params.reads !== undefined) body.reads = asList(params.reads);
    if (params.dryRun !== undefined) body.dry_run = Boolean(params.dryRun);
    if (params.firstNRows !== undefined) body.first_n_rows = Math.trunc(params.firstNRows);
    if (params.columnId !== undefined) body.column_id = params.columnId;
    if (params.scope !== undefined) {
      if (!VALID_RERUN_SCOPES.has(params.scope)) {
        throw new Error(`scope must be one of ${[...VALID_RERUN_SCOPES].sort().join(", ")}`);
      }
      body.scope = params.scope;
    }
    const started = unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/develops/${encodeURIComponent(datasetId)}/add_expression_column/`,
        { body, unwrap: null },
        options,
      ),
    );
    if (params.dryRun) return started;
    return this._maybeWaitColumn(datasetId, started, resolvedName, params, options);
  }

  async compare(
    datasetId: string,
    params: {
      readonly datasetIds?: ReadonlyArray<string>;
      readonly compareDatasetIds?: ReadonlyArray<string>;
      readonly baseColumnName: string;
      readonly compareId?: string;
      readonly pageSize?: number;
      readonly currentPageIndex?: number;
      readonly datasetInfo?: Record<string, unknown>;
      readonly commonColumnNames?: ReadonlyArray<string>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const resolvedDs =
      oneList<string>({ datasetIds: params.datasetIds, compareDatasetIds: params.compareDatasetIds }) ?? [];
    if (resolvedDs.length === 0) {
      throw new Error("datasetIds is required");
    }
    if (!params.baseColumnName || !params.baseColumnName.trim()) {
      throw new Error("baseColumnName is required");
    }
    const body: Record<string, unknown> = {
      dataset_ids: resolvedDs,
      base_column_name: params.baseColumnName,
      ...(params.extra ?? {}),
    };
    if (params.compareId !== undefined) body.compare_id = params.compareId;
    if (params.pageSize !== undefined) body.page_size = Math.trunc(params.pageSize);
    if (params.currentPageIndex !== undefined) {
      body.current_page_index = Math.trunc(params.currentPageIndex);
    }
    if (params.datasetInfo !== undefined) body.dataset_info = { ...params.datasetInfo };
    if (params.commonColumnNames !== undefined) {
      body.common_column_names = asList(params.commonColumnNames);
    }
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/datasets/${encodeURIComponent(datasetId)}/compare-datasets/`,
        { body, unwrap: null },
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
    if (params.rowIds) body.row_ids = asList(params.rowIds);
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
    params: {
      readonly runId: string;
      readonly rowIds?: ReadonlyArray<string>;
      readonly extra?: Record<string, unknown>;
    },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { run_id: params.runId, ...(params.extra ?? {}) };
    if (params.rowIds) body.row_ids = asList(params.rowIds);
    return unwrapResult(
      await this._t.raw(
        "POST",
        `/model-hub/eval-templates/${encodeURIComponent(templateId)}/remote/score-run/`,
        { body, unwrap: null },
        options,
      ),
    );
  }

  async getRemoteScoreJob(jobId: string, options?: RequestOptions): Promise<Record<string, unknown>>;
  async getRemoteScoreJob(
    templateId: string,
    jobId: string,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>>;
  async getRemoteScoreJob(
    templateIdOrJobId: string,
    jobIdOrOptions?: string | RequestOptions,
    maybeOptions?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const resolvedJobId = typeof jobIdOrOptions === "string" ? jobIdOrOptions : templateIdOrJobId;
    const options =
      typeof jobIdOrOptions === "string"
        ? maybeOptions
        : (jobIdOrOptions as RequestOptions | undefined) ?? maybeOptions;
    return unwrapResult(
      await this._t.raw(
        "GET",
        `/model-hub/eval-templates/remote/jobs/${encodeURIComponent(resolvedJobId)}/`,
        { unwrap: null },
        options,
      ),
    );
  }

  async waitForRemoteScoreJob(
    jobId: string,
    params?: { readonly timeoutMs?: number; readonly pollIntervalMs?: number; readonly sleep?: (ms: number) => Promise<void> },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>>;
  async waitForRemoteScoreJob(
    templateId: string,
    jobId: string,
    params?: { readonly timeoutMs?: number; readonly pollIntervalMs?: number; readonly sleep?: (ms: number) => Promise<void> },
    options?: RequestOptions,
  ): Promise<Record<string, unknown>>;
  async waitForRemoteScoreJob(
    templateIdOrJobId: string,
    jobIdOrParams?:
      | string
      | { readonly timeoutMs?: number; readonly pollIntervalMs?: number; readonly sleep?: (ms: number) => Promise<void> },
    paramsOrOptions?:
      | { readonly timeoutMs?: number; readonly pollIntervalMs?: number; readonly sleep?: (ms: number) => Promise<void> }
      | RequestOptions,
    maybeOptions?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    const hasTwoIds = typeof jobIdOrParams === "string";
    const resolvedJobId = hasTwoIds ? jobIdOrParams : templateIdOrJobId;
    const waitParams = (hasTwoIds ? paramsOrOptions : jobIdOrParams) as
      | { readonly timeoutMs?: number; readonly pollIntervalMs?: number; readonly sleep?: (ms: number) => Promise<void> }
      | undefined;
    const options = (hasTwoIds ? maybeOptions : paramsOrOptions) as RequestOptions | undefined;

    const timeoutMs = waitParams?.timeoutMs ?? 600_000;
    const pollIntervalMs = waitParams?.pollIntervalMs ?? 2_000;
    const sleep = waitParams?.sleep ?? defaultSleep;
    if (timeoutMs <= 0 || pollIntervalMs <= 0) throw new RangeError("timeoutMs and pollIntervalMs must be positive");
    const deadline = Date.now() + timeoutMs;
    while (true) {
      const job = await this.getRemoteScoreJob(resolvedJobId, options);
      const status = String(job.status ?? job.state ?? "").trim().toLowerCase();
      if (COLUMN_TERMINAL.has(status)) return job;
      const remaining = deadline - Date.now();
      if (remaining <= 0) throw new Error(`remote score job ${resolvedJobId} did not finish within ${timeoutMs}ms`);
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
          `/simulate/test-executions/${encodeURIComponent(executionId)}/`,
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
