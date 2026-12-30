import { v4 as uuidv4 } from 'uuid';
import { ModelProvider } from '../api/types';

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
    AUDIO = "audio"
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
    id: string;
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
        throw new Error("Column name cannot be empty");
    }
    if (options.name.length > 255) {
        throw new Error("Column name too long (max 255 characters)");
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
    if (options.value != null && String(options.value).length > 65535) {
        throw new Error("Cell value too long (max 65535 characters)");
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
        throw new Error("Row must have at least one cell");
    }
    if (options.order != null && options.order < 0) {
        throw new Error("Row order must be non-negative");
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

/** The number a text stands for, or undefined when the number would lose a part of the text, as in '02134', '+1415' or
 * more digits than a number holds. */
function exactNumber(text: string, integer: boolean): number | undefined {
    const number = Number(text);
    if (integer) {
        return Number.isSafeInteger(number) && String(number) === text ? number : undefined;
    }
    if (!/^-?(0|[1-9]\d*)?(\.\d*)?(e[+-]?\d+)?$/i.test(text) || !Number.isFinite(number)) return undefined;
    return decimalDigits(String(number)) === decimalDigits(text) ? number : undefined;
}

/** The value of a stored cell in its column's type. The server sends every value as text: text that is not a value of
 * the type, or that would lose a part, stays as it is, and an empty cell of a typed column is null. */
function parseCellValue(value: any, dataType: DataTypeChoices | string | undefined): any {
    if (value === null || value === undefined) return null;
    if (typeof value !== 'string') return value;
    const type = String(dataType ?? '').toLowerCase();
    if (!['boolean', 'integer', 'float', 'datetime', 'json', 'persona', 'array', 'images'].includes(type)) return value;
    const text = value.trim();
    if (!text) return null;
    switch (type) {
        case 'boolean':
            return BOOLEAN_TEXT.get(text.toLowerCase()) ?? value;
        case 'integer':
        case 'float':
            return exactNumber(text, type === 'integer') ?? value;
        case 'datetime':
            return value;
    }
    try {
        const parsed = JSON.parse(text);
        return type === 'json' || type === 'persona' || Array.isArray(parsed) ? parsed : value;
    } catch {
        return value;
    }
}

// Dataset table utilities
export const DatasetTableUtils = {
    /** Convert rows to plain objects keyed by column name. */
    toRecords(table: DatasetTable): Array<Record<string, any>> {
        return table.rows.map(row => {
            const record: Record<string, any> = {};
            for (const col of table.columns) {
                const cell = row.cells.find(c => c.column_id === col.id);
                record[col.name] = parseCellValue(cell?.value ?? null, col.data_type);
            }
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
     * Convert dataset table to CSV format
     */
    toCsv(table: DatasetTable): string {
        if (!table.columns.length || !table.rows.length) {
            return '';
        }

        // Create header
        const headers = table.columns.map(col => col.name);
        const csvLines = [headers.join(',')];

        // Add data rows
        for (const row of table.rows) {
            const rowData = table.columns.map(col => {
                const cell = row.cells.find(c => c.column_id === col.id);
                const value = cell?.value ?? '';
                // Escape CSV values
                const stringValue = value !== null && typeof value === 'object'
                    ? JSON.stringify(value)
                    : String(value);
                return stringValue.includes(',') || stringValue.includes('"') || stringValue.includes('\n')
                    ? `"${stringValue.replace(/"/g, '""')}"`
                    : stringValue;
            });
            csvLines.push(rowData.join(','));
        }

        return csvLines.join('\n');
    },

    /**
     * Convert value based on data type
     */
    convertValue(value: any, dataType: DataTypeChoices): any {
        if (value == null) return null;

        try {
            switch (dataType) {
                case DataTypeChoices.BOOLEAN:
                    if (typeof value === 'boolean') return value;
                    return String(value).toLowerCase() === 'true';
                case DataTypeChoices.INTEGER:
                    return parseInt(String(value), 10);
                case DataTypeChoices.FLOAT:
                    return parseFloat(String(value));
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
