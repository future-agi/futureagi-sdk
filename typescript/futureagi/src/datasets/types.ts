import { v4 as uuidv4 } from 'uuid';
import { DatasetValidationError } from '../utils/errors';

// Data type choices for dataset columns
export enum DataTypeChoices {
    TEXT = "text",
    BOOLEAN = "boolean",
    INTEGER = "integer",
    FLOAT = "float",
    JSON = "json",
    ARRAY = "array",
    IMAGE = "image",
    DATETIME = "datetime",
    AUDIO = "audio",
    IMAGES = "images",
    DOCUMENT = "document",
    PERSONA = "persona",
    OTHERS = "others"
}

// Source choices for dataset columns
export enum SourceChoices {
    EVALUATION = "evaluation",
    EVALUATION_TAGS = "evaluation_tags",
    EVALUATION_REASON = "evaluation_reason",
    RUN_PROMPT = "run_prompt",
    EXPERIMENT = "experiment",
    OPTIMISATION = "optimisation",
    EXPERIMENT_EVALUATION = "experiment_evaluation",
    EXPERIMENT_EVALUATION_TAGS = "experiment_evaluation_tags",
    OPTIMISATION_EVALUATION = "optimisation_evaluation",
    ANNOTATION_LABEL = "annotation_label",
    OPTIMISATION_EVALUATION_TAGS = "optimisation_evaluation_tags",
    EXTRACTED_JSON = "extracted_json",
    CLASSIFICATION = "classification",
    EXTRACTED_ENTITIES = "extracted_entities",
    API_CALL = "api_call",
    PYTHON_CODE = "python_code",
    VECTOR_DB = "vector_db",
    CONDITIONAL = "conditional",
    EVAL_PLAYGROUND = "eval_playground",
    OTHERS = "OTHERS"
}

export enum ModelTypes {
    GENERATIVE_LLM = "GenerativeLLM",
    GENERATIVE_IMAGE = "GenerativeImage"
}

// Utility functions for data types
export const DataTypeUtils = {
    getJavaScriptType(data_type: DataTypeChoices): string {
        const typeMapping = {
            [DataTypeChoices.TEXT]: 'string',
            [DataTypeChoices.BOOLEAN]: 'boolean',
            [DataTypeChoices.INTEGER]: 'number',
            [DataTypeChoices.FLOAT]: 'number',
            [DataTypeChoices.JSON]: 'object',
            [DataTypeChoices.ARRAY]: 'object',
            [DataTypeChoices.IMAGE]: 'string',
            [DataTypeChoices.AUDIO]: 'string',
            [DataTypeChoices.DATETIME]: 'string',
            [DataTypeChoices.IMAGES]: 'object',
            [DataTypeChoices.DOCUMENT]: 'string',
            [DataTypeChoices.PERSONA]: 'object',
            [DataTypeChoices.OTHERS]: 'string',
        };
        return typeMapping[data_type] || 'string';
    },

    getSourceChoices(): Array<{ value: string; displayName: string }> {
        return Object.values(SourceChoices).map(source => ({
            value: source,
            displayName: source.replace(/_/g, ' ').toLowerCase()
                .split(' ')
                .map(word => word.charAt(0).toUpperCase() + word.slice(1))
                .join(' ')
        }));
    }
};

// Column interface for dataset tables
export interface Column {
    id: string;
    name: string;
    data_type: DataTypeChoices;
    source?: SourceChoices;
    source_id?: string;
    metadata?: Record<string, any>;
    is_frozen?: boolean;
    is_visible?: boolean;
    eval_tags?: string[];
    average_score?: number;
    order_index?: number;
}

// Cell interface for dataset tables
export interface Cell {
    column_id?: string;
    row_id?: string;
    column_name?: string;
    value?: any;
    value_infos?: Array<Record<string, any>>;
    metadata?: Record<string, any>;
    status?: string;
    failure_reason?: string;
}

// Row interface for dataset tables
export interface Row {
    /**
     * Id a new row is sent with. The server stores a row with the same id once, so a repeated call adds nothing. A
     * downloaded row has an id of its own here, and `addRows` adds it as another row each time. Set your own id to
     * make a repeated call safe.
     */
    id: string;
    /** The server's id of a downloaded row. */
    row_id?: string;
    order?: number;
    cells: Cell[];
}

// Dataset configuration interface
export interface DatasetConfig {
    id?: string;
    name: string;
    model_type?: ModelTypes.GENERATIVE_LLM;
    column_order?: string[];
}

// Hugging Face dataset configuration
export interface HuggingfaceDatasetConfig {
    name: string;
    subset?: string;
    split?: string;
    num_rows?: number;
}

// Dataset table interface
export interface DatasetTable {
    id: string;
    columns: Column[];
    rows: Row[];
    metadata?: Record<string, any>;
    dataset_config?: DatasetConfig;
}

// Column creation helper
export function createColumn(options: {
    name: string;
    data_type: DataTypeChoices;
    source?: SourceChoices;
    source_id?: string;
    metadata?: Record<string, any>;
    is_frozen?: boolean;
    is_visible?: boolean;
    eval_tags?: string[];
    average_score?: number;
    order_index?: number;
}): Column {
    if (!options.name?.trim()) {
        throw new DatasetValidationError("Column name cannot be empty");
    }
    if (options.name.length > 255) {
        throw new DatasetValidationError("Column name too long (max 255 characters)");
    }

    return {
        id: uuidv4(),
        name: options.name.trim(),
        data_type: options.data_type,
        source: options.source || SourceChoices.OTHERS,
        source_id: options.source_id,
        metadata: options.metadata || {},
        is_frozen: options.is_frozen || false,
        is_visible: options.is_visible !== false,
        eval_tags: options.eval_tags || [],
        average_score: options.average_score,
        order_index: options.order_index || 0,
    };
}

// Cell creation helper
export function createCell(options: {
    column_id?: string;
    row_id?: string;
    column_name?: string;
    value?: any;
    value_infos?: Array<Record<string, any>>;
    metadata?: Record<string, any>;
    status?: string;
    failure_reason?: string;
}): Cell {
    // The server stores objects and arrays of any size.
    if (options.value != null && typeof options.value !== 'object' && String(options.value).length > 65535) {
        throw new DatasetValidationError("Cell value too long (max 65535 characters)");
    }

    return {
        column_id: options.column_id,
        row_id: options.row_id,
        column_name: options.column_name,
        value: options.value,
        value_infos: options.value_infos || [],
        metadata: options.metadata || {},
        status: options.status,
        failure_reason: options.failure_reason,
    };
}

// Row creation helper
export function createRow(options: {
    cells: Cell[];
    order?: number;
}): Row {
    if (!options.cells || options.cells.length === 0) {
        throw new DatasetValidationError("Row must have at least one cell");
    }
    if (options.order != null && options.order < 0) {
        throw new DatasetValidationError("Row order must be non-negative");
    }

    const rowId = uuidv4();
    // Ensure each cell has row_id; generate column_id if missing
    const updatedCells = options.cells.map(cell => ({
        ...cell,
        row_id: cell.row_id || rowId,
        column_id: cell.column_id || uuidv4(),
    }));

    return {
        id: rowId,
        order: options.order || 0,
        cells: updatedCells,
    };
}

const BOOLEAN_TEXT = new Map([
    ['true', true], ['1', true], ['1.0', true], ['passed', true],
    ['false', false], ['0', false], ['0.0', false], ['failed', false],
]);

/** The digits of a decimal number and its power of ten, without the zeros around them: '1.50' and '15e-1' are '15e-1'. */
function decimalDigits(text: string): string {
    const [, whole, fraction = '', exponent = '0'] = /^-?(\d*)\.?(\d*)(?:e([+-]?\d+))?$/i.exec(text) ?? [];
    const digits = `${whole}${fraction}`.replace(/^0+/, '');
    let end = digits.length;
    while (digits[end - 1] === '0') end -= 1;
    return end ? `${digits.slice(0, end)}e${Number(exponent) - fraction.length + digits.length - end}` : '0';
}

/** The number that a text stands for: '1.50' is 1.5, and '+0.05' and '0.33333333333333333333' are decimals like any
 * other. Undefined for a text that is no plain number, and for one that is a code or an id rather than an amount or
 * that has no number: '02134', '+1415', a whole part with more digits than a number holds, '1e400'. */
function plainNumber(text: string): number | undefined {
    const [, sign, whole, fraction, exponent] = /^([+-]?)(0|[1-9]\d*|)(\.\d*)?(e[+-]?\d+)?$/i.exec(text) ?? [];
    const number = Number(text);
    if (whole === undefined || !Number.isFinite(number)) return undefined;
    if (sign === '+' && fraction === undefined && exponent === undefined) return undefined;
    return decimalDigits(String(Number(whole))) === decimalDigits(whole) ? number : undefined;
}

/** Whether every number in a JSON text can be held: an id with more digits than a number has would become another. */
function holdsNumbers(json: string): boolean {
    const tokens = json.match(/"[^"\\]*(?:\\.[^"\\]*)*"|-?\d[\d.eE+-]*/g) ?? [];
    return tokens.every(token => token.startsWith('"') || plainNumber(token) !== undefined);
}

/** The object or array in a cell, or the cell as it is when it holds none or would lose digits. */
function parseJsonCell(value: string, type: string): any {
    try {
        const parsed = JSON.parse(value);
        return (type === 'json' || type === 'persona' || Array.isArray(parsed)) && holdsNumbers(value) ? parsed : value;
    } catch {
        return value;
    }
}

/** Reads the text of a cell in a column of this type: undefined when it is not a value of it. A text column has none. */
function cellParser(type: string): ((value: string) => any) | undefined {
    switch (type) {
        case 'boolean':
            return value => BOOLEAN_TEXT.get(value.trim().toLowerCase());
        case 'integer':
        case 'float':
            return value => plainNumber(value.trim());
        case 'datetime':
            return value => value;
        case 'json':
        case 'persona':
        case 'array':
        case 'images':
            return value => parseJsonCell(value, type);
        default:
            return undefined;
    }
}

/**
 * The cells of a column in its type. The server sends every value as text. A column holds numbers or booleans only when
 * each of its cells is one and keeps its value, else all of them stay text. An empty cell of a typed column is null and
 * does not count for this.
 */
function parseColumn(cells: any[], dataType: DataTypeChoices | string | undefined): any[] {
    const parse = cellParser(String(dataType ?? '').toLowerCase());
    if (!parse) return cells.map(value => value ?? null);
    const values = cells.map(value => (typeof value === 'string' && !value.trim() ? null : value ?? null));
    const parsed = values.map(value => (typeof value === 'string' ? parse(value) : value));
    return parsed.includes(undefined) ? values : parsed;
}

/** The columns with the results of evaluations. The reason of a result is in a column of its own, and is kept as it is. */
const RESULT_SOURCES = new Set<string>([
    SourceChoices.EVALUATION, SourceChoices.EXPERIMENT_EVALUATION, SourceChoices.OPTIMISATION_EVALUATION,
]);

export const isResultColumn = (column: { source?: unknown }): boolean =>
    RESULT_SOURCES.has(String(column.source ?? '').trim().toLowerCase());

/**
 * The value of a cell, or null when it has no result. An evaluation that failed, was stopped or still runs says so in its
 * status only: its cell holds a message, or the result of the run before. A skipped check has the text "N/A", which in a
 * text column can be a choice of the evaluator.
 */
export function storedValue(column: { source?: unknown; data_type?: unknown }, cell: { value?: unknown; status?: unknown } | undefined): any {
    const value = cell?.value ?? null;
    const status = String(cell?.status ?? '').trim().toLowerCase();
    const hasNoResult = status !== '' && status !== 'pass';
    const isResult = isResultColumn(column);
    if (isResult && hasNoResult) return null;
    const type = String(column.data_type ?? '').toLowerCase();
    if (typeof value !== 'string' || !cellParser(type)) return value;
    const text = value.trim().toLowerCase();
    if (text === 'error') return isResult || hasNoResult ? null : value;
    return isResult && text === 'n/a' ? null : value;
}

function csvField(value: any): string {
    const text = value !== null && typeof value === 'object' ? JSON.stringify(value) : String(value);
    return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

// Dataset table utilities
export const DatasetTableUtils = {
    /** Convert rows to plain objects keyed by column name. An evaluation without a result is null. */
    toRecords(table: DatasetTable): Array<Record<string, any>> {
        const columns = table.columns.map(col => ({
            name: col.name,
            values: parseColumn(table.rows.map(row => storedValue(col, row.cells.find(c => c.column_id === col.id))), col.data_type),
        }));
        return table.rows.map((_row, index) => {
            const record: Record<string, any> = {};
            for (const { name, values } of columns) record[name] = values[index];
            return record;
        });
    },

    /**
     * Convert dataset table to JSON format
     */
    toJson(table: DatasetTable): string {
        return JSON.stringify(table, null, 2);
    },

    /** Convert dataset rows to newline-delimited JSON records. */
    toJsonl(table: DatasetTable): string {
        const lines = this.toRecords(table).map(record => JSON.stringify(record));
        return lines.length ? `${lines.join('\n')}\n` : '';
    },

    /**
     * Convert dataset table to CSV format. An evaluation without a result is an empty field.
     */
    toCsv(table: DatasetTable): string {
        if (!table.columns.length) {
            return '';
        }

        const csvLines = [table.columns.map(col => csvField(col.name)).join(',')];
        for (const row of table.rows) {
            const rowData = table.columns.map(col => {
                const cell = row.cells.find(c => c.column_id === col.id);
                return csvField((isResultColumn(col) ? storedValue(col, cell) : cell?.value) ?? '');
            });
            csvLines.push(rowData.join(','));
        }

        return csvLines.join('\n');
    },

    /**
     * Convert value based on data type. A boolean also reads the words `Passed` and `Failed`, and is null for a text that
     * says neither yes nor no.
     */
    convertValue(value: any, dataType: DataTypeChoices): any {
        if (value == null) return null;

        try {
            switch (dataType) {
                case DataTypeChoices.BOOLEAN:
                    if (typeof value === 'boolean') return value;
                    return BOOLEAN_TEXT.get(String(value).trim().toLowerCase()) ?? null;
                case DataTypeChoices.INTEGER:
                case DataTypeChoices.FLOAT: {
                    const number = dataType === DataTypeChoices.INTEGER
                        ? parseInt(String(value), 10)
                        : parseFloat(String(value));
                    return Number.isNaN(number) ? String(value) : number;
                }
                case DataTypeChoices.JSON:
                    return typeof value === 'string' ? JSON.parse(value) : value;
                case DataTypeChoices.ARRAY:
                    if (Array.isArray(value)) return value;
                    if (typeof value === 'string') {
                        const trimmed = value.trim();
                        if (trimmed.startsWith('[') && trimmed.endsWith(']')) {
                            const parsed = JSON.parse(trimmed);
                            if (Array.isArray(parsed)) return parsed;
                        }
                    }
                    return [value];
                case DataTypeChoices.DATETIME:
                    return new Date(String(value)).toISOString();
                case DataTypeChoices.TEXT:
                case DataTypeChoices.IMAGE:
                case DataTypeChoices.AUDIO:
                default:
                    return String(value);
            }
        } catch (error) {
            console.warn(`Failed to convert value "${value}" to ${dataType}:`, error);
            return String(value);
        }
    }
};

// Export all types
export type {
    Column as ColumnType,
    Cell as CellType,
    Row as RowType,
    DatasetConfig as DatasetConfigType,
    HuggingfaceDatasetConfig as HuggingfaceDatasetConfigType,
    DatasetTable as DatasetTableType,
};
