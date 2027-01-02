/**
 * Status types for knowledge base operations
 */
export enum StatusType {
    PROCESSING = "Processing",
    COMPLETED = "Completed",
    PARTIAL_COMPLETED = "PartialCompleted",
    FAILED = "Failed",
    /** The server did not report a status. */
    UNKNOWN = "Unknown"
}

/**
 * Configuration interface for Knowledge Base
 */
export interface KnowledgeBaseConfig {
    /** Unique identifier for the knowledge base */
    id?: string;
    /** Name of the knowledge base */
    name: string;
    /** Current status of the knowledge base */
    status?: string;
    /** Last error message if any */
    last_error?: string;
    /** File count when a listing does not include individual files */
    files_uploaded?: number;
    /** List of file IDs or names in the knowledge base */
    files?: string[];
}

/**
 * Response interface for knowledge base creation
 */
export interface KnowledgeBaseCreateResponse {
    kb_id: string;
    kb_name: string;
    file_ids?: string[];
    not_uploaded?: string[];
}

/**
 * Response interface for knowledge base update
 */
export interface KnowledgeBaseUpdateResponse {
    id: string;
    name: string;
    files?: string[];
    file_ids?: string[];
    not_uploaded?: string[];
}

/**
 * Response interface for knowledge base list
 */
export interface KnowledgeBaseListResponse {
    result: {
        table_data: Array<{
            id: string;
            name: string;
            status?: string;
            files_uploaded?: number;
            files?: string[];
        }>;
    };
}

/**
 * Supported file types for knowledge base uploads
 */
export const SUPPORTED_FILE_TYPES = ['pdf', 'docx', 'txt', 'rtf', 'md'] as const;
export type SupportedFileType = typeof SUPPORTED_FILE_TYPES[number];

/**
 * Content type mapping for file uploads
 */
export const CONTENT_TYPE_MAP: Record<SupportedFileType, string> = {
    pdf: 'application/pdf',
    rtf: 'application/rtf',
    txt: 'text/plain',
    md: 'text/markdown',
    docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
};

/**
 * Options for knowledge base operations
 */
export interface KnowledgeBaseOptions {
    /** FutureAGI API key */
    fiApiKey?: string;
    /** FutureAGI secret key */
    fiSecretKey?: string;
    /** FutureAGI base URL */
    fiBaseUrl?: string;
    /** Request timeout in milliseconds */
    timeout?: number;
    /** Send keyed requests over plain http to hosts that are not loopback (also FI_ALLOW_INSECURE_HTTP=1). */
    allowInsecureHttp?: boolean;
    /** Additional default headers sent on every request. */
    defaultHeaders?: Record<string, string>;
    /** Override the default User-Agent header. */
    userAgent?: string;
}

export default {
    StatusType,
    SUPPORTED_FILE_TYPES,
    CONTENT_TYPE_MAP
};
