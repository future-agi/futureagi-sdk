import { AxiosResponse } from 'axios';
import { v4 as uuidv4, v5 as uuidv5 } from 'uuid';
import * as fs from 'fs';
import * as path from 'path';
import FormData from 'form-data';
import { APIKeyAuth, APIKeyAuthConfig, ResponseHandler, responseReason } from '../api/auth';
import { handwrittenUserAgent } from '../api/user-agent';
import { HttpMethod, RequestConfig } from '../api/types';
import { Routes } from '../utils/routes';
import { DEFAULT_SETTINGS } from '../utils/constants';
import { asList } from '../utils/lists';
import {
    DatasetError,
    DatasetNotFoundError,
    DatasetAuthError,
    DatasetValidationError,
    RateLimitError,
    ServerError,
    ServiceUnavailableError,
} from '../utils/errors';
import {
    DatasetConfig,
    DatasetTable,
    HuggingfaceDatasetConfig,
    Column,
    Row,
    Cell,
    createColumn,
    createRow,
    createCell,
    DatasetTableUtils,
    DataTypeChoices,
    SourceChoices,
    ModelTypes,
} from './types';

const DEFAULT_API_TIMEOUT = 30000; // 30 seconds in milliseconds
const MIN_API_TIMEOUT = 1000;
const LONGEST_TIMER = 2 ** 31 - 1; // a longer one ends at once
let shortTimeoutWarned = false;

/** The time limit of dataset calls. They took no notice of the client's timeout before, so a value that was meant as
 * seconds, such as 30, did no harm: it is still left out. */
function apiTimeout(timeout: number | undefined): number {
    if (!timeout) return DEFAULT_API_TIMEOUT;
    if (timeout >= MIN_API_TIMEOUT) return Math.min(timeout, LONGEST_TIMER); // Infinity is no limit
    if (!shortTimeoutWarned) {
        shortTimeoutWarned = true;
        console.warn(
            `timeout is in milliseconds: dataset calls ignore ${timeout} and use ${DEFAULT_API_TIMEOUT}. ` +
                `Values from ${MIN_API_TIMEOUT} on apply.`
        );
    }
    return DEFAULT_API_TIMEOUT;
}

/** Milliseconds to wait for the server to import an uploaded file, and between two looks. */
const IMPORT_TIMEOUT = 120_000;
const IMPORT_POLL_INTERVAL = 1_000;

/** Keys of a table row that are not column ids. */
const ROW_FIELDS = new Set(['row_id', 'order', 'row_meta']);

const DOWNLOADED_ROWS = '5f0c1f0e-6c1b-4a55-9a53-0f3f4f1d2b7c';
const idEnd = (start: string) => uuidv5(start, DOWNLOADED_ROWS).slice(-12);

/** An id for a downloaded row: random, but its last part follows from the rest, so that any copy of the row shows it. */
function downloadedRowId(): string {
    const start = uuidv4().slice(0, 23);
    return `${start}-${idEnd(start)}`;
}

/** Whether a download made this id, and not the caller. */
function isDownloadedRowId(id: unknown): boolean {
    return typeof id === 'string' && id.length === 36 && id.slice(24) === idEnd(id.slice(0, 23));
}

/**
 * Simple LRU Cache implementation
 */
class LRUCache<K, V> {
    private capacity: number;
    private cache: Map<K, V>;
    private accessOrder: K[];

    constructor(capacity: number = 100) {
        this.capacity = capacity;
        this.cache = new Map();
        this.accessOrder = [];
    }

    get(key: K): V | null {
        if (this.cache.has(key)) {
            const index = this.accessOrder.indexOf(key);
            if (index > -1) {
                this.accessOrder.splice(index, 1);
            }
            this.accessOrder.push(key);
            return this.cache.get(key) || null;
        }
        return null;
    }

    put(key: K, value: V): void {
        if (this.cache.has(key)) {
            const index = this.accessOrder.indexOf(key);
            if (index > -1) {
                this.accessOrder.splice(index, 1);
            }
        } else if (this.cache.size >= this.capacity) {
            if (this.accessOrder.length > 0) {
                const oldest = this.accessOrder.shift();
                if (oldest !== undefined) {
                    this.cache.delete(oldest);
                }
            }
        }

        this.cache.set(key, value);
        this.accessOrder.push(key);
    }

    clear(): void {
        this.cache.clear();
        this.accessOrder = [];
    }
}

/**
 * Response handler for dataset operations
 */
export class DatasetResponseHandler extends ResponseHandler {
    static _parseSuccess(response: AxiosResponse): DatasetConfig | DatasetTable {
        const data = response.data;
        const url = response.config.url || '';

        if (url.includes(Routes.dataset_names)) {
            // After a redirect the query is part of the URL.
            const name = response.config.params?.search_text ??
                new URLSearchParams(url.split('?')[1]).get('search_text');
            if (typeof name !== 'string') {
                throw new DatasetError("The dataset lookup was redirected without the dataset name.");
            }
            const datasets = data.result?.datasets?.filter((dataset: { name: string }) =>
                dataset.name === name
            );
            if (!datasets || datasets.length === 0) {
                throw new DatasetNotFoundError("No dataset found matching the criteria.");
            }
            if (datasets.length > 1) {
                throw new DatasetError(`Multiple datasets found with the name '${name}'.`);
            }

            return {
                id: datasets[0].dataset_id,
                name: datasets[0].name,
                model_type: datasets[0].model_type,
            };
        }

        if (url.includes('/get-dataset-table/')) {
            const id = url.split('/').slice(-3, -2)[0];
            const result = data.result;

            const columns: Column[] = result.column_config.map((col: any) => ({
                id: col.id,
                name: col.name,
                data_type: col.data_type,
                source: col.origin_type,
                source_id: col.source_id,
                is_frozen: col.is_frozen?.is_frozen || false,
                is_visible: col.is_visible,
                eval_tags: col.eval_tag || [],
                average_score: col.average_score,
                order_index: col.order_index,
            }));

            // Stored rows are taken as they are: the limits of createRow and createCell are for new ones.
            const rows: Row[] = result.table.map((row: any) => ({
                id: downloadedRowId(),
                row_id: row.row_id,
                order: row.order ?? 0,
                cells: Object.entries(row)
                    .filter(([key]) => !ROW_FIELDS.has(key))
                    .map(([columnId, value]: [string, any]): Cell => ({
                        column_id: columnId,
                        row_id: row.row_id,
                        value: value?.cell_value,
                        value_infos: value?.value_infos ? [value.value_infos] : [],
                        metadata: value?.metadata ?? {},
                        status: value?.status,
                        failure_reason: value?.failure_reason,
                    })),
            }));

            return {
                id,
                columns,
                rows,
                metadata: { ...result.metadata, is_processing_data: result.is_processing_data === true },
            };
        }

        if (url.includes(Routes.dataset_empty) ||
            url.includes(Routes.dataset_local) ||
            url.includes(Routes.dataset_huggingface)) {
            return {
                id: data.result.dataset_id,
                name: data.result.dataset_name,
                model_type: data.result.dataset_model_type,
            };
        }

        return data;
    }

    static _handleError(response: AxiosResponse): never {
        const errorMap = {
            400: DatasetValidationError,
            401: DatasetAuthError,
            403: DatasetAuthError,
            404: DatasetNotFoundError,
            429: RateLimitError,
            500: ServerError,
            503: ServiceUnavailableError,
        };

        const ErrorClass = errorMap[response.status as keyof typeof errorMap] || DatasetError;

        const message = responseReason(response) || response.statusText ||
            `HTTP error ${response.status} with no descriptive message.`;

        if (response.status > 500 && response.status < 600 && ErrorClass === DatasetError) {
            throw new ServerError(message);
        }

        throw new ErrorClass(message);
    }
}

/**
 * Dataset manager class for handling dataset operations
 */
export class Dataset extends APIKeyAuth {
    private static _datasetInstanceCache = new LRUCache<string, Dataset>(100);
    private _datasetConfig: DatasetConfig | null = null;
    private readonly _apiTimeout: number;
    /** Id of a dataset whose import was waited for in vain. */
    private _importNotAwaited?: string;

    constructor(config: APIKeyAuthConfig & { datasetConfig?: DatasetConfig } = {}) {
        super({ ...config, userAgent: config.userAgent ?? handwrittenUserAgent() });
        this._apiTimeout = apiTimeout(config.timeout);

        if (config.datasetConfig) {
            // Directly assign; caller will decide whether to call create()
            this._datasetConfig = config.datasetConfig;
        }
    }

    private async _initializeDatasetConfig(datasetConfig: DatasetConfig): Promise<void> {
        try {
            const fetchedConfig = await this._fetchDatasetConfig(datasetConfig.name);
            this._datasetConfig = fetchedConfig;
        } catch (error) {
            if (error instanceof DatasetNotFoundError) {
                this._datasetConfig = datasetConfig;
            } else {
                throw new DatasetError(`Failed to initialize dataset configuration for ${datasetConfig.name}: ${error}`);
            }
        }
    }

    // Instance methods for chaining
    async create(source?: string | HuggingfaceDatasetConfig): Promise<Dataset> {
        if (!this._datasetConfig) {
            throw new DatasetError("dataset_config must be set before creating a dataset.");
        }

        if (this._datasetConfig.id) {
            throw new DatasetError(`Dataset '${this._datasetConfig.name}' appears to already exist with ID: ${this._datasetConfig.id}.`);
        }

        // Optional in the config, but the server refuses a file or a Hugging Face source without one.
        const model_type = this._datasetConfig.model_type ?? ModelTypes.GENERATIVE_LLM;
        const responseConfig = await this._createDataset({ ...this._datasetConfig, model_type }, source);
        this._datasetConfig = {
            ...this._datasetConfig,
            id: responseConfig.id,
            name: responseConfig.name,
            model_type: responseConfig.model_type,
        };

        return this;
    }

    async download(
        filePath?: string,
        loadToMemory: boolean = false,
        format?: 'csv' | 'json' | 'jsonl',
    ): Promise<Dataset | string | object> {
        if (!this._datasetConfig?.name) {
            throw new DatasetError("Dataset name must be configured to download.");
        }
        if (!this._datasetConfig.id) {
            throw new DatasetError(`Dataset '${this._datasetConfig.name}' must have an ID to be downloaded. Fetch config first if ID is missing.`);
        }

        const result = await this._downloadDataset(this._datasetConfig.name, filePath, loadToMemory, format);
        return loadToMemory ? result : this;
    }

    async delete(): Promise<void> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset ID must be configured to delete.");
        }

        await this._deleteDataset();
        this._datasetConfig = null;
    }

    getConfig(): DatasetConfig {
        if (!this._datasetConfig) {
            throw new DatasetError("No dataset configured for this instance.");
        }
        return this._datasetConfig;
    }

    async addColumns(columns: Array<Column | Partial<Column>>): Promise<Dataset> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset must be configured with an ID to add columns.");
        }

        if (!columns || columns.length === 0) {
            throw new DatasetValidationError("Columns list cannot be empty.");
        }

        const processedColumns: Column[] = columns.map(col => {
            if ('id' in col && col.id) {
                // Already a complete Column
                return col as Column;
            } else {
                // Create column from partial data
                return createColumn({
                    name: col.name || '',
                    data_type: col.data_type || DataTypeChoices.TEXT,
                    source: col.source,
                    source_id: col.source_id,
                    metadata: col.metadata,
                    is_frozen: col.is_frozen,
                    is_visible: col.is_visible,
                    eval_tags: col.eval_tags,
                    average_score: col.average_score,
                    order_index: col.order_index,
                });
            }
        });

        await this._addColumns(processedColumns);
        return this;
    }

    async addRows(rows: Array<Row | Partial<Row>>): Promise<Dataset> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset must be configured with an ID to add rows.");
        }

        if (!rows || rows.length === 0) {
            throw new DatasetValidationError("Rows list cannot be empty.");
        }

        const unnamed = rows.flatMap(row => row.cells ?? []).filter(cell => !cell.column_name && cell.column_id);
        const columnNames = unnamed.length
            ? new Map((await this._getColumns(columns => {
                  const ids = new Set(columns.map(column => column.id));
                  return unnamed.every(cell => ids.has(cell.column_id!));
              })).map(column => [column.id, column.name]))
            : undefined;

        const processedRows: Row[] = rows.map(given => {
            const row = columnNames
                ? {
                      ...given,
                      cells: given.cells?.map(cell => ({
                          ...cell,
                          column_name: cell.column_name || columnNames.get(cell.column_id ?? ''),
                      })),
                  }
                : given;
            if ('id' in row && row.id) {
                // Already a complete Row. The server stores an id only once, so a downloaded row gets a new one in each call.
                return (isDownloadedRowId(row.id) ? { ...row, id: uuidv4() } : row) as Row;
            } else {
                // Create row from partial data
                const cells = row.cells?.map(cell =>
                    'column_id' in cell && cell.column_id ?
                    cell as Cell :
                    createCell({
                        column_id: cell.column_id || '',
                        row_id: row.id || uuidv4(),
                        column_name: cell.column_name,
                        value: cell.value,
                        value_infos: cell.value_infos,
                        metadata: cell.metadata,
                        status: cell.status,
                        failure_reason: cell.failure_reason,
                    })
                ) || [];

                return createRow({ cells, order: row.order });
            }
        });

        await this._addRows(processedRows);
        return this;
    }

    async getColumnId(columnName: string): Promise<string | null> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset must be configured with an ID to get a column ID.");
        }
        if (!columnName) {
            throw new DatasetValidationError("Column name cannot be empty.");
        }

        return this._findColumnId([columnName]);
    }

    /** The id of the column with the first of these names that the dataset has. */
    private async _findColumnId(names: string[]): Promise<string | null> {
        const find = (columns: Column[]) => names.map(name => columns.find(col => col.name === name)).find(Boolean);
        return find(await this._getColumns(columns => Boolean(find(columns))))?.id || null;
    }

    /** The columns of the dataset. A running import is waited for only while `complete` misses a column. */
    private async _getColumns(complete: (columns: Column[]) => boolean): Promise<Column[]> {
        return (await this._getImportedPage(1, page => complete(page.columns))).columns;
    }

    private async _getPage(pageIndex: number, pageSize: number): Promise<DatasetTable> {
        return this.request<DatasetTable>(
            {
                method: HttpMethod.GET,
                url: `${this._baseUrl}/${Routes.dataset_table.replace('{dataset_id}', this._datasetConfig?.id ?? '')}`,
                params: { page_size: pageSize, current_page_index: pageIndex },
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        ) as Promise<DatasetTable>;
    }

    /**
     * The first page of the dataset, once the server has finished importing the file it was created from or `complete`
     * accepts the page: the server answers the creation before it has written the columns and cells of the file.
     * After IMPORT_TIMEOUT the page is returned as it is, with a warning.
     */
    private async _getImportedPage(
        pageSize: number,
        complete: (page: DatasetTable) => boolean = () => false,
    ): Promise<DatasetTable> {
        const id = this._datasetConfig?.id;
        const deadline = Date.now() + IMPORT_TIMEOUT;
        for (;;) {
            const page = await this._getPage(0, pageSize);
            if (!page.metadata?.is_processing_data || complete(page)) {
                return page;
            }
            if (this._importNotAwaited === id || Date.now() >= deadline) {
                // Some imports never finish: later calls do not wait again.
                this._importNotAwaited = id;
                console.warn(
                    `The server is still importing dataset '${this._datasetConfig?.name}'. Some columns or cells may be missing.`
                );
                return page;
            }
            await new Promise(resolve => setTimeout(resolve, IMPORT_POLL_INTERVAL));
        }
    }

    /** `text` with each `{{column name}}` written as `{{column id}}`, which is how the server refers to columns. */
    private async _withColumnIds(text: string): Promise<string> {
        const refs = new Set<string>(text.match(/\{\{(.*?)\}\}/g) ?? []);
        for (const ref of refs) {
            const name = ref.slice(2, -2);
            const columnId = await this._findColumnId([name, name.trim()]);
            if (!columnId) {
                throw new DatasetError(
                    `Referenced column '${ref}' not found in dataset '${this._datasetConfig?.name}'`
                );
            }
            text = text.split(ref).join(`{{${columnId}}}`);
        }
        return text;
    }

    async addRunPrompt(options: {
        name: string;
        model: string;
        messages: Array<{ role: string; content: string }>;
        outputFormat?: string;
        concurrency?: number;
        maxTokens?: number;
        temperature?: number;
        presencePenalty?: number;
        frequencyPenalty?: number;
        topP?: number;
        tools?: Array<Record<string, any>>;
        toolChoice?: any;
        responseFormat?: Record<string, any>;
    }): Promise<Dataset> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset must be configured with an ID to add a run prompt column.");
        }

        const {
            name,
            model,
            messages,
            outputFormat = "string",
            concurrency = 5,
            maxTokens = 500,
            temperature = 0.5,
            presencePenalty = 1,
            frequencyPenalty = 1,
            topP = 1,
            tools,
            toolChoice,
            responseFormat,
        } = options;

        if (!name) {
            throw new DatasetValidationError("Run prompt column name cannot be empty.");
        }
        if (!model) {
            throw new DatasetValidationError("Model cannot be empty for run prompt.");
        }
        if (!messages || messages.length === 0) {
            throw new DatasetValidationError("Messages list cannot be empty for run prompt.");
        }

        // Process messages to handle column references and format conversion (parity with Python SDK)
        const processedMessages = [];

        for (const msg of messages) {
            const processedMsg: any = { ...msg };

            // Set default role if not provided
            if (!processedMsg.role) {
                processedMsg.role = "user";
            }

            if (processedMsg.content) {
                const content = processedMsg.content;

                // Convert string content to the expected list format
                if (typeof content === "string") {
                    // Convert to expected format: list of dictionaries
                    processedMsg.content = [{ type: "text", text: await this._withColumnIds(content) }];

                } else if (Array.isArray(content)) {
                    // Handle list content (already in expected format)
                    const processedContent = [];
                    for (const contentItem of content) {
                        if (typeof contentItem === "object" && contentItem !== null) {
                            const processedItem = { ...contentItem };
                            // Handle column references in dict content
                            if (processedItem.text) {
                                processedItem.text = await this._withColumnIds(processedItem.text);
                            }
                            processedContent.push(processedItem);
                        } else {
                            // If list item is not a dict, treat as text
                            processedContent.push({ type: "text", text: String(contentItem) });
                        }
                    }
                    processedMsg.content = processedContent;
                }
            }

            processedMessages.push(processedMsg);
        }

        // Build payload in parity with Python SDK
        const payload: Record<string, any> = {
            dataset_id: this._datasetConfig.id,
            name,
            config: {
                model,
                output_format: outputFormat,
                concurrency,
                messages: processedMessages,
                max_tokens: maxTokens,
                temperature,
                presence_penalty: presencePenalty,
                frequency_penalty: frequencyPenalty,
                top_p: topP,
            },
        };

        if (tools) {
            payload.config.tools = tools;
        }
        if (typeof toolChoice !== "undefined") {
            payload.config.tool_choice = toolChoice;
        }
        if (responseFormat) {
            payload.config.response_format = responseFormat;
        }

        const url = `${this._baseUrl}/${Routes.dataset_add_run_prompt_column}`;
        await this.request(
            {
                method: HttpMethod.POST,
                url,
                json: payload,
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        );

        return this;
    }

    async addEvaluation(options: {
        name: string;
        evalTemplate: string;
        requiredKeysToColumnNames: Record<string, string>;
        saveAsTemplate?: boolean;
        run?: boolean;
        reasonColumn?: boolean;
        config?: Record<string, any>;
        model: string;
        errorLocalizer?: boolean;
        kbId?: string;
    }): Promise<Dataset> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset must be configured with an ID to add evaluation.");
        }

        const {
            name,
            evalTemplate,
            requiredKeysToColumnNames,
            saveAsTemplate = false,
            run = true,
            reasonColumn = false,
            config,
            model,
            errorLocalizer = false,
            kbId,
        } = options;

        if (!name) {
            throw new DatasetValidationError("Evaluation name cannot be empty.");
        }
        if (!evalTemplate) {
            throw new DatasetValidationError("Evaluation template cannot be empty.");
        }
        if (!requiredKeysToColumnNames || Object.keys(requiredKeysToColumnNames).length === 0) {
            throw new DatasetValidationError("Required keys to column names mapping cannot be empty.");
        }
        if (!model) {
            throw new DatasetValidationError("Model cannot be empty for evaluation.");
        }

        // --- Fetch evaluation template details -------------------------------------------------
        // Define a lightweight response handler (avoids cross-package deps)
        class EvalInfoResponseHandler extends ResponseHandler {
            static _parseSuccess(response: AxiosResponse): any {
                const data = response.data;
                if (data && data.result) {
                    return data.result;
                }
                throw new DatasetError(`Failed to fetch evaluation info: ${JSON.stringify(data)}`);
            }
            static _handleError(response: AxiosResponse): never {
                const reason = responseReason(response);
                if (response.status === 401) {
                    throw new DatasetAuthError(`Authentication failed while fetching evaluation info${reason ? `: ${reason}` : '.'}`);
                }
                if (response.status === 403) {
                    throw new DatasetAuthError(`Access denied while fetching evaluation info: ${reason || response.statusText}`);
                }
                throw new DatasetError(
                    `Failed to fetch evaluation info: ${response.status} ${response.statusText}${reason ? `: ${reason}` : ''}`
                );
            }
        }

        // Fetch all templates once and filter locally (mirrors Python SDK logic)
        const allTemplates = await this.request<any>(
            {
                method: HttpMethod.GET,
                url: `${this._baseUrl}/${Routes.get_eval_templates}`,
                timeout: this._apiTimeout,
            },
            EvalInfoResponseHandler
        ) as Array<Record<string, any>>;

        const nameOf = (tpl: any): string => tpl.name || tpl.eval_name || tpl.template_name || "";
        const alike = allTemplates.filter((tpl: any) => nameOf(tpl).toLowerCase() === evalTemplate.toLowerCase());
        const exact = alike.find((tpl: any) => nameOf(tpl) === evalTemplate);
        const names = [...new Set(alike.map(nameOf))];
        if (!exact && names.length > 1) {
            throw new DatasetValidationError(
                `Evaluation template '${evalTemplate}' fits more than one evaluator: ${names.map(n => `'${n}'`).join(', ')}. ` +
                `Nothing was added. Use the exact name.`
            );
        }
        const matchedListItem = exact ?? alike[0];

        if (!matchedListItem) {
            throw new DatasetValidationError(`Unknown or unsupported evaluation template: ${evalTemplate}`);
        }

        // Resolve eval_id — use eval_id first, fall back to id (UUID)
        const candidateId = matchedListItem.eval_id ?? matchedListItem.id;
        if (candidateId === undefined || candidateId === null) {
            throw new DatasetError(`Failed to determine eval_id for template '${evalTemplate}'.`);
        }

        const isCustomEval = candidateId === 0;
        let templateId: string;
        let templateConfig: Record<string, any>;

        if (isCustomEval && matchedListItem.id) {
            // Custom evals have eval_id=0. Use UUID and config from get-evals directly
            // instead of hitting /eval/0/ which won't resolve.
            templateId = matchedListItem.id;
            templateConfig = matchedListItem.config || {};
        } else {
            // Built-in evals: fetch detailed info from /eval/{eval_id}/
            const templateDetail = await this.request<any>(
                {
                    method: HttpMethod.GET,
                    url: `${this._baseUrl}/${Routes.evaluate_template.replace('{eval_id}', String(candidateId))}`,
                    timeout: this._apiTimeout,
                },
                EvalInfoResponseHandler
            ) as Record<string, any>;

            templateId = templateDetail.id;
            templateConfig = templateDetail.config || {};
        }

        if (!templateId) {
            throw new DatasetError(`template_id not found for evaluation template '${evalTemplate}'.`);
        }

        // --- Build column mapping -------------------------------------------------------------
        const requiredKeys: string[] = templateConfig.required_keys || [];
        const optionalKeys: string[] = templateConfig.optional_keys || [];
        for (const key of requiredKeys) {
            if (!(key in requiredKeysToColumnNames)) {
                throw new DatasetValidationError(`Required key '${key}' not found in requiredKeysToColumnNames for template '${evalTemplate}'.`);
            }
        }
        // A code evaluator need not declare its inputs, and it scores a row without them instead of failing. Other
        // evaluators may take an undeclared key as one of their settings.
        const takesAnyKey = requiredKeys.length === 0 || templateConfig.eval_type_id === 'CustomCodeEval';
        const mapping: Record<string, string> = {};
        for (const [key, columnName] of Object.entries(requiredKeysToColumnNames)) {
            const isRequired = requiredKeys.length === 0 || requiredKeys.includes(key);
            if (!isRequired && !takesAnyKey && !optionalKeys.includes(key)) {
                console.warn(`Key '${key}' is left out: template '${evalTemplate}' does not declare it.`);
                continue;
            }
            const columnId = columnName ? await this.getColumnId(columnName) : null;
            if (columnId) {
                mapping[key] = columnId;
            } else if (!isRequired) {
                console.warn(`Key '${key}' is left out: the dataset has no column '${columnName}'.`);
            } else if (!columnName) {
                throw new DatasetValidationError(`Column name mapping for key '${key}' cannot be empty.`);
            } else {
                throw new DatasetError(`Column '${columnName}' (mapped from key '${key}') not found in dataset '${this._datasetConfig.name}'.`);
            }
        }

        // --- Prepare payload ------------------------------------------------------------------
        const evalConfigPayload: Record<string, any> = {
            template_id: templateId,
            run,
            name,
            save_as_template: saveAsTemplate,
            config: {
                mapping,
                config: config || {},
                reason_column: reasonColumn,
            },
        };

        // Add optional fields to the top level payload
        if (model) {
            evalConfigPayload.model = model;
        }
        if (errorLocalizer) {
            evalConfigPayload.error_localizer = errorLocalizer;
        }
        if (kbId) {
            evalConfigPayload.kb_id = kbId;
        }

        const url = `${this._baseUrl}/${Routes.dataset_add_evaluation.replace('{dataset_id}', this._datasetConfig.id)}`;
        await this.request(
            {
                method: HttpMethod.POST,
                url,
                json: evalConfigPayload,
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        );

        return this;
    }

    /** Statistics of the dataset's evaluations; `column_ids` limits them to those that use a column. */
    async getEvalStats(params?: { column_ids?: string }): Promise<Record<string, any>> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset must be configured with an ID to get evaluation stats.");
        }

        const url = `${this._baseUrl}/${Routes.dataset_eval_stats.replace('{dataset_id}', this._datasetConfig.id)}`;
        const response = await this.request<any>(
            {
                method: HttpMethod.GET,
                url,
                params,
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        );

        return response.result || {};
    }

    async addOptimization(options: {
        optimizationName: string;
        promptColumnName: string;
        optimizeType?: string;
        modelConfig?: Record<string, any>;
        messages?: Array<Record<string, any>>;
        userEvalTemplateIds?: string[];
        userEvalTemplateMapping?: Record<string, string>;
    }): Promise<Dataset> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset must be configured with an ID to add optimization.");
        }

        const {
            optimizationName,
            promptColumnName,
            optimizeType = "PROMPT_TEMPLATE",
            modelConfig,
            messages,
            userEvalTemplateIds,
            userEvalTemplateMapping,
        } = options;

        if (!optimizationName) {
            throw new DatasetValidationError("Optimization name cannot be empty.");
        }
        if (!promptColumnName) {
            throw new DatasetValidationError("Prompt column name cannot be empty.");
        }

        const validOptimizeTypes = ["PROMPT_TEMPLATE", "MODEL_PARAMETERS", "HYBRID"];
        if (!validOptimizeTypes.includes(optimizeType)) {
            throw new DatasetValidationError(
                `Invalid optimize_type: '${optimizeType}'. Must be one of: ${validOptimizeTypes.join(", ")}`
            );
        }

        const columnId = await this.getColumnId(promptColumnName);
        if (!columnId) {
            throw new DatasetError(
                `Prompt Column '${promptColumnName}' not found in dataset '${this._datasetConfig.name}'`
            );
        }

        let evalTemplateIds = asList(userEvalTemplateIds ?? [])
            .filter((id): id is string => Boolean(id))
            .map(String);

        if (evalTemplateIds.length === 0) {
            const metricsUrl = `${this._baseUrl}/model-hub/metrics/by-column/`;
            try {
                const metricsResponse = await this.request<any>(
                    {
                        method: HttpMethod.GET,
                        url: metricsUrl,
                        params: { column_id: columnId },
                        timeout: this._apiTimeout,
                    },
                    DatasetResponseHandler
                );
                const result = Array.isArray(metricsResponse?.result) ? metricsResponse.result : [];
                evalTemplateIds = result
                    .filter((metric: any) => metric && typeof metric === "object" && metric.id)
                    .map((metric: any) => String(metric.id));
            } catch {
                evalTemplateIds = [];
            }
        }

        if (evalTemplateIds.length === 0) {
            try {
                const evalStats = await this.getEvalStats({ column_ids: columnId });
                const list = Array.isArray(evalStats)
                    ? evalStats
                    : Array.isArray(evalStats?.result)
                      ? evalStats.result
                      : [];
                // Each entry is an eval template; the evaluations of the dataset are in its "result".
                evalTemplateIds = list
                    .flatMap((template: any) => (Array.isArray(template?.result) ? template.result : []))
                    .filter((metric: any) => metric && typeof metric === "object" && metric.id)
                    .map((metric: any) => String(metric.id));
            } catch {
                evalTemplateIds = [];
            }
        }

        if (evalTemplateIds.length === 0) {
            throw new DatasetError(
                `No evaluation templates found for optimization in dataset '${this._datasetConfig.name}'. ` +
                    `Please ensure you have added evaluations to the dataset before setting up optimization. ` +
                    `The column '${promptColumnName}' needs to be referenced by at least one evaluation.`
            );
        }

        const mapping: Record<string, string> =
            userEvalTemplateMapping ??
            Object.fromEntries(evalTemplateIds.map((evalId) => [String(evalId), String(evalId)]));

        const url = `${this._baseUrl}/${Routes.dataset_optimization_create}`;
        await this.request(
            {
                method: HttpMethod.POST,
                url,
                json: {
                    name: optimizationName,
                    column_id: columnId,
                    optimize_type: optimizeType,
                    user_eval_template_ids: evalTemplateIds,
                    dataset_id: String(this._datasetConfig.id),
                    model_config: modelConfig || {},
                    messages: messages || [],
                    user_eval_template_mapping: mapping,
                },
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        );

        return this;
    }

    // Private methods
    private async _fetchDatasetConfig(datasetName: string): Promise<DatasetConfig> {
        const url = `${this._baseUrl}/${Routes.dataset_names}`;
        const response = await this.request<DatasetConfig>(
            {
                method: HttpMethod.GET,
                url,
                params: { search_text: datasetName },
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        ) as DatasetConfig;

        return response;
    }

    private async _createDataset(
        config: DatasetConfig,
        source?: string | HuggingfaceDatasetConfig
    ): Promise<DatasetConfig> {
        if (!source) {
            return this._createEmptyDataset(config);
        }

        if (typeof source === 'string') {
            return this._createFromFile(config, source);
        }

        if (typeof source.name !== 'string') {
            throw new DatasetValidationError(
                "A dataset source is the path of a file or a Hugging Face config with a name. Use addColumns and addRows for rows in memory."
            );
        }

        return this._createFromHuggingface(config, source);
    }

    private async _createEmptyDataset(config: DatasetConfig): Promise<DatasetConfig> {
        const url = `${this._baseUrl}/${Routes.dataset_empty}`;
        const response = await this.request<DatasetConfig>(
            {
                method: HttpMethod.POST,
                url,
                json: {
                    new_dataset_name: config.name,
                    model_type: config.model_type,
                },
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        ) as DatasetConfig;

        return response;
    }

    private async _createFromFile(config: DatasetConfig, filePath: string): Promise<DatasetConfig> {
        const url = `${this._baseUrl}/${Routes.dataset_local}`;

        if (!fs.existsSync(filePath)) {
            throw new DatasetError(`File not found at path: ${filePath}`);
        }

        const formData = new FormData();
        formData.append('file', fs.createReadStream(filePath));
        formData.append('new_dataset_name', config.name);
        formData.append('model_type', config.model_type);

        const response = await this.request<DatasetConfig>(
            {
                method: HttpMethod.POST,
                url,
                data: formData,
                headers: formData.getHeaders(),
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        ) as DatasetConfig;

        return response;
    }

    private async _createFromHuggingface(
        config: DatasetConfig,
        hfConfig: HuggingfaceDatasetConfig
    ): Promise<DatasetConfig> {
        const url = `${this._baseUrl}/${Routes.dataset_huggingface}`;
        const response = await this.request<DatasetConfig>(
            {
                method: HttpMethod.POST,
                url,
                json: {
                    name: config.name,
                    model_type: config.model_type,
                    huggingface_dataset_name: hfConfig.name,
                    huggingface_dataset_config: hfConfig.subset,
                    huggingface_dataset_split: hfConfig.split,
                    num_rows: hfConfig.num_rows,
                },
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        ) as DatasetConfig;

        return response;
    }

    private async _downloadDataset(
        name: string,
        filePath?: string,
        loadToMemory: boolean = false,
        format?: 'csv' | 'json' | 'jsonl',
    ): Promise<string | object> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset ID is required for download.");
        }

        const pageSize = 500;

        const maxPages = 10_000;
        let pageIndex = 0;
        let pagesFetched = 1;
        let page = await this._getImportedPage(pageSize);
        const datasetTable = { ...page, rows: [...page.rows] };
        while (true) {
            const { has_more, next_page_index, total_pages } = page.metadata ?? {};
            // An older server says nothing about pages: a full page can have another one after it.
            const uncounted = has_more == null && total_pages == null;
            const moreByCount = uncounted
                ? page.rows.length >= pageSize
                : Number.isSafeInteger(total_pages) && pageIndex + 1 < total_pages;
            if (!(has_more ?? moreByCount)) break;
            if (pagesFetched > 1 && page.rows.length === 0) {
                throw new DatasetError(`Incomplete dataset download: empty page ${pageIndex} reported more pages.`);
            }
            if (pagesFetched >= maxPages) {
                throw new DatasetError(`Incomplete dataset download: exceeded maximum page limit (${maxPages}).`);
            }

            const next = next_page_index ?? (has_more || moreByCount ? pageIndex + 1 : undefined);
            if (!Number.isSafeInteger(next) || next <= pageIndex) {
                throw new DatasetError(`Incomplete dataset download: invalid next page after page ${pageIndex}.`);
            }
            pageIndex = next;
            const firstRow = page.rows[0]?.row_id;
            page = await this._getPage(pageIndex, pageSize);
            pagesFetched += 1;
            if (uncounted && firstRow && page.rows[0]?.row_id === firstRow) {
                console.warn(`The server sends the same ${page.rows.length} rows for every page of dataset '${name}'. The download may be incomplete.`);
                break;
            }
            datasetTable.rows.push(...page.rows);
            datasetTable.metadata = page.metadata;
        }
        if (datasetTable.metadata?.query_complete === false) {
            throw new DatasetError('Dataset download is incomplete. Please retry the export.');
        }

        if (loadToMemory) {
            return datasetTable;
        }

        let outputPath: string;
        if (filePath) {
            outputPath = filePath;
        } else {
            // A name with a slash leads to a folder below the current one, never out of it.
            const parts = String(name ?? '').split(/[\\/]/).map(part => part.trim());
            if (path.parse(name).root || parts.some(part => ['', '.', '..'].includes(part))) {
                throw new DatasetError(`The dataset name ${JSON.stringify(name)} is no file name: give download() a file path.`);
            }
            outputPath = `${name}.${format ?? 'csv'}`;
        }
        const pathFormat = path.extname(outputPath).slice(1).toLowerCase();
        const inferredFormat = format ?? (['csv', 'json', 'jsonl'].includes(pathFormat) ? pathFormat : 'csv');
        if (!['csv', 'json', 'jsonl'].includes(inferredFormat)) {
            throw new DatasetError(`Unsupported dataset download format: ${inferredFormat}`);
        }
        const content = inferredFormat === 'json'
            ? JSON.stringify(DatasetTableUtils.toRecords(datasetTable), null, 2)
            : inferredFormat === 'jsonl'
                ? DatasetTableUtils.toJsonl(datasetTable)
                : DatasetTableUtils.toCsv(datasetTable);

        try {
            fs.writeFileSync(outputPath, content);
        } catch (error) {
            throw new DatasetError(`Failed to write dataset to file: ${error}`);
        }

        return outputPath;
    }

    private async _deleteDataset(): Promise<void> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset ID is required for deletion.");
        }

        const url = `${this._baseUrl}/${Routes.dataset_delete}`;
        await this.request(
            {
                method: HttpMethod.DELETE,
                url,
                json: { dataset_ids: [this._datasetConfig.id] },
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        );
    }

    private async _addColumns(columns: Column[]): Promise<void> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset ID is required to add columns.");
        }

        const url = `${this._baseUrl}/${Routes.dataset_add_columns.replace('{dataset_id}', this._datasetConfig.id)}`;
        await this.request(
            {
                method: HttpMethod.POST,
                url,
                json: { new_columns_data: columns },
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        );
    }

    /**
     * A row as the add-rows endpoint takes it: an id and cells of `column_name` and `value` only.
     * The server refuses any other field (a stored cell's column_id, row_id, value_infos,
     * metadata, status and failure_reason are not part of a new cell).
     */
    private static _rowForRequest(row: Row): { id?: string; cells: Array<{ column_name: string; value: any }> } {
        const cells = (row.cells || []).map(cell => {
            if (!cell.column_name) {
                throw new DatasetValidationError("Each cell needs a column_name, or the column_id of a column of this dataset.");
            }
            return { column_name: cell.column_name, value: cell.value };
        });
        // The id is optional: a row without one is sent without an id field.
        if (row.id === undefined || row.id === null || row.id === '') {
            return { cells };
        }
        return { id: String(row.id), cells };
    }

    private async _addRows(rows: Row[]): Promise<void> {
        if (!this._datasetConfig?.id) {
            throw new DatasetError("Dataset ID is required to add rows.");
        }

        const serializedRows = rows.map(row => Dataset._rowForRequest(row));

        const url = `${this._baseUrl}/${Routes.dataset_add_rows.replace('{dataset_id}', this._datasetConfig.id)}`;
        await this.request(
            {
                method: HttpMethod.POST,
                url,
                json: { rows: serializedRows },
                timeout: this._apiTimeout,
            },
            DatasetResponseHandler
        );
    }

    // Static methods
    static async createDataset(
        datasetConfig: DatasetConfig,
        source?: string | HuggingfaceDatasetConfig,
        options?: APIKeyAuthConfig
    ): Promise<Dataset> {
        const instance = new Dataset({ ...options, datasetConfig });
        return instance.create(source);
    }

    static async downloadDataset(
        datasetName: string,
        filePath?: string,
        loadToMemory: boolean = false,
        options?: APIKeyAuthConfig
    ): Promise<string | object> {
        const instance = new Dataset(options);
        const config = await instance._fetchDatasetConfig(datasetName);
        instance._datasetConfig = config;
        return instance.download(filePath, loadToMemory);
    }

    static async deleteDataset(datasetName: string, options?: APIKeyAuthConfig): Promise<void> {
        const instance = new Dataset(options);
        const config = await instance._fetchDatasetConfig(datasetName);
        instance._datasetConfig = config;
        await instance.delete();
    }

    static async getDatasetConfig(
        datasetName: string,
        options?: APIKeyAuthConfig
    ): Promise<DatasetConfig> {
        const instance = new Dataset(options);
        return instance._fetchDatasetConfig(datasetName);
    }

    static async addDatasetColumns(
        datasetName: string,
        columns: Array<Column | Partial<Column>>,
        options?: APIKeyAuthConfig
    ): Promise<void> {
        const instance = new Dataset(options);
        const config = await instance._fetchDatasetConfig(datasetName);
        instance._datasetConfig = config;
        await instance.addColumns(columns);
    }

    static async addDatasetRows(
        datasetName: string,
        rows: Array<Row | Partial<Row>>,
        options?: APIKeyAuthConfig
    ): Promise<void> {
        const instance = new Dataset(options);
        const config = await instance._fetchDatasetConfig(datasetName);
        instance._datasetConfig = config;
        await instance.addRows(rows);
    }

    /**
     * Unified helper that always returns a ready-to-use Dataset instance.
     * If the dataset already exists it is fetched; otherwise it is created (unless createIfMissing === false).
     */
    static async open(
        datasetName: string,
        opts: {
            createIfMissing?: boolean;
        } & APIKeyAuthConfig = {}
    ): Promise<Dataset> {

        const { createIfMissing = true, ...authOpts } = opts;

        try {
            // Try to fetch existing
            const cfg = await Dataset.getDatasetConfig(datasetName, authOpts);
            return new Dataset({ ...authOpts, datasetConfig: cfg });
        } catch (err) {
            if (err instanceof DatasetNotFoundError && createIfMissing) {
                // Create new dataset then return instance
                const dsConfig: DatasetConfig = {
                    name: datasetName,
                    model_type: ModelTypes.GENERATIVE_LLM,
                } as DatasetConfig;

                const instance = new Dataset({ ...authOpts, datasetConfig: dsConfig });
                await instance.create();
                return instance;
            }
            throw err;
        }
    }
}
