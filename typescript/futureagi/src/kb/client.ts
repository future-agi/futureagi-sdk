import { APIKeyAuth, ResponseHandler, authError, responseReason } from '../api/auth';
import { handwrittenUserAgent } from '../api/user-agent';
import { RequestConfig, HttpMethod } from '../api/types';
import { Routes } from '../utils/routes';
import {
    KnowledgeBaseConfig,
    KnowledgeBaseCreateResponse,
    KnowledgeBaseUpdateResponse,
    KnowledgeBaseListResponse,
    KnowledgeBaseOptions,
    CONTENT_TYPE_MAP,
    SUPPORTED_FILE_TYPES,
    StatusType,
    SupportedFileType
} from './types';
import {
    SDKException,
    InvalidAuthError,
    FileNotFoundException,
    UnsupportedFileType
} from '../utils/errors';
import { AxiosResponse } from 'axios';
import * as fs from 'fs';
import * as path from 'path';
import { isBlankBaseUrlError } from '../utils/blank-base-url';
import { insecureHttpCause } from '../utils/plain-http';

class KnowledgeBaseNotFoundError extends SDKException {}

export function formatKnowledgeBaseError(value: unknown, fallback = ''): string {
    if (typeof value === 'string') return value;
    if (value === undefined || value === null) return fallback;
    try {
        return JSON.stringify(value) ?? String(value);
    } catch {
        return String(value);
    }
}

async function uploadBody(fields: Record<string, string>, paths: string[]) {
    if (!paths.length) return { data: fields };

    const form = new FormData();
    for (const [name, value] of Object.entries(fields)) form.append(name, value);
    for (const filePath of paths) {
        const filename = path.basename(filePath);
        const ext = path.extname(filename).slice(1).toLowerCase() as SupportedFileType;
        if (!SUPPORTED_FILE_TYPES.includes(ext)) throw new UnsupportedFileType(ext, filename);
        const bytes = new Uint8Array(await fs.promises.readFile(filePath));
        form.append('file', new Blob([bytes], { type: CONTENT_TYPE_MAP[ext] }), filename);
    }
    return { data: form, headers: { 'Content-Type': 'multipart/form-data' } };
}

const NO_DELETE_TARGET =
    'No Knowledge Base was given to delete: kbIds and kbNames are missing or empty, or have an empty entry. ' +
    'Nothing was deleted. Call deleteKb() without an argument to delete the open Knowledge Base.';

/** The IDs or names given to a delete. An empty entry of a list names nothing, so it is an error. */
function deleteTargets(values: string | string[] | null | undefined): string[] {
    if (values === undefined || values === null || values === '') return [];
    const entries = Array.isArray(values) ? values : [values];
    if (entries.some(entry => entry === undefined || entry === null || !String(entry).trim())) {
        throw new SDKException(NO_DELETE_TARGET);
    }
    return entries.map(String);
}

/** `kbIds` of a delete, which plain JavaScript can give as a Set, an object or a number. */
function deleteIds(values: unknown): string[] {
    const refusal = new SDKException('kb_ids must be a string or a list of strings.');
    if (values !== undefined && values !== null && typeof values !== 'string' && !Array.isArray(values)) throw refusal;
    const ids = deleteTargets(values);
    if (Array.isArray(values) && values.some(id => typeof id !== 'string')) throw refusal;
    return ids;
}

function checkUploadCount(ids: string[] | undefined, expected: number): void {
    if (!Array.isArray(ids) || ids.length !== expected) {
        throw new SDKException(`Knowledge Base upload expected ${expected} file IDs, received ${ids?.length ?? 0}.`);
    }
}

/**
 * Throws the refused keyed plain-http request (code insecure_http_origin) found in `error` or its chain of causes, so
 * the caller receives that refusal itself rather than an error that wraps it. A blank FI_BASE_URL is an SDKException
 * like the other errors of a request, and keeps the text that names the variable.
 */
function rethrowRefusal(error: unknown): void {
    const refusal = insecureHttpCause(error);
    if (refusal) {
        throw refusal;
    }
    if (isBlankBaseUrlError(error)) {
        throw new SDKException(error.message, error);
    }
}

/**
 * Response handler for Knowledge Base operations
 */
class KBResponseHandler extends ResponseHandler<
    KnowledgeBaseCreateResponse | KnowledgeBaseUpdateResponse | KnowledgeBaseListResponse | Record<string, any>,
    KnowledgeBaseConfig
> {
    /**
     * Parse successful knowledge base response
     */
    public static _parseSuccess(response: AxiosResponse): any {
        const data = response.data;
        const method = response.config.method?.toUpperCase();
        const url = response.config.url || '';

        // Treat backend payloads with { status: false } as errors
        if (data?.status === false) {
            const msg = formatKnowledgeBaseError(data.result || data.detail, 'Knowledge Base operation failed');
            throw new SDKException(msg);
        }

        if (method === HttpMethod.POST && url.includes(Routes.knowledge_base)) {
            return data.result;
        }

        if (method === HttpMethod.PATCH && url.includes(Routes.knowledge_base)) {
            return data.result;
        }

        if (method === HttpMethod.DELETE) {
            return data;
        }

        return data;
    }

    /**
     * Handle knowledge base operation errors
     */
    public static _handleError(response: AxiosResponse): never {
        if (response.status === 401 || response.status === 403) {
            throw authError(response);
        }

        const extractMsg = () => responseReason(response, ['result', 'detail', 'message']) || response.statusText;

        if (response.status === 429) {
            throw new SDKException(extractMsg() || 'Rate limit exceeded.');
        }

        if (response.status >= 400 && response.status < 500) {
            throw new SDKException(extractMsg() || `Client error ${response.status}`);
        }

        if (response.status >= 500) {
            throw new SDKException(extractMsg() || 'Server encountered an error.');
        }

        // Fallback: throw generic error
        throw new SDKException('Knowledge base operation failed.');
    }
}

/**
 * Knowledge Base client for managing knowledge bases and file operations
 */
export class KnowledgeBase extends APIKeyAuth {
    public kb?: KnowledgeBaseConfig;
    /** Await named construction, or use KnowledgeBase.open() for a ready instance. */
    public readonly ready: Promise<void>;
    private _initError?: SDKException;
    /** The createKb, or the call for another Knowledge Base than the open one, that has not succeeded, for deleteKb(). */
    private _unfinished?: string;
    /** Ids of deleted files: the answers to an update hold them until the server has removed the files. */
    private _deletedFiles = new Set<string>();

    constructor(kbName?: string, options: KnowledgeBaseOptions = {}) {
        super({
            fiApiKey: options.fiApiKey,
            fiSecretKey: options.fiSecretKey,
            fiBaseUrl: options.fiBaseUrl,
            timeout: options.timeout,
            allowInsecureHttp: options.allowInsecureHttp,
            defaultHeaders: options.defaultHeaders,
            userAgent: options.userAgent ?? handwrittenUserAgent(),
        });

        this.kb = undefined;

        this.ready = kbName
            ? this._getKbFromName(kbName).then(
                  foundKb => {
                      this.kb = foundKb;
                  },
                  error => {
                      if (!insecureHttpCause(error)) {
                          this._initError =
                              error instanceof InvalidAuthError
                                  ? error
                                  : new SDKException(
                                        `Knowledge Base with name '${kbName}' not found. Please create it first.`
                                    );
                      }
                      throw error;
                  }
              )
            : Promise.resolve();
        // Observe failures even when legacy callers do not await readiness.
        // Keep the original promise rejected so callers can catch the actual cause.
        void this.ready.catch(() => {});
    }

    /** Resolve an existing name and return a ready-to-use client. */
    static async open(kbName: string, options: KnowledgeBaseOptions = {}): Promise<KnowledgeBase> {
        const instance = new KnowledgeBase(kbName, options);
        try {
            await instance.ready;
            return instance;
        } catch (error) {
            await instance.close();
            throw error;
        }
    }

    /**
     * How far indexing of the current Knowledge Base has come, as the server reports it now (see `StatusType`); also
     * kept in `kb.status`. Files are searchable once it is `Completed`.
     */
    async getStatus(): Promise<string> {
        // After createKb the Knowledge Base is there although the constructor did not find its name.
        if (!this.kb?.id) await this.ready;
        if (!this.kb?.id) {
            throw new SDKException('No Knowledge Base is open; use KnowledgeBase.open(name) or createKb first.');
        }
        const { status } = await this.request({
            method: HttpMethod.POST,
            url: `${this.baseUrl}/${Routes.knowledge_base_files}`,
            json: { kb_id: this.kb.id, page_number: 0, page_size: 1 }
        }, KBResponseHandler) as { status?: string };
        this.kb.status = status || StatusType.UNKNOWN;
        return this.kb.status;
    }

    /**
     * Update name of Knowledge Base and/or add files to it
     */
    async updateKb({
        kbName,
        newName,
        filePaths
    }: {
        kbName: string;
        newName?: string;
        filePaths?: string | string[];
    }): Promise<KnowledgeBase> {
        await this.ready.catch(() => {});
        try {
            const kb = await this._openKbByName(kbName, 'updateKb');
            let paths: string[] = [];
            if (filePaths) {
                try {
                    paths = await this._checkFilePaths(filePaths);
                } catch (error) {
                    if (error instanceof FileNotFoundException || error instanceof UnsupportedFileType) {
                        throw new SDKException(
                            `Knowledge Base update failed due to a file processing issue: ${error.message}`,
                            error
                        );
                    } else if (error instanceof SDKException) {
                        throw new SDKException(
                            `Knowledge Base update failed due to invalid file path arguments: ${error.message}`,
                            error
                        );
                    } else {
                        throw new SDKException(
                            `An unexpected error occurred during file path validation for update: ${error instanceof Error ? error.message : String(error)}`,
                            error as Error
                        );
                    }
                }
            }

            const url = `${this.baseUrl}/${Routes.knowledge_base}`;

            // Prepare form fields
            if (!kb.id) throw new SDKException('Knowledge Base ID is required for an update.');
            const body = await uploadBody({ name: newName ?? kb.name, kb_id: kb.id }, paths);
            const existingFiles = kb.files ?? (paths.length ? await this._getFileIds(kb.id) : undefined);

            const response = await this.request({
                method: HttpMethod.PATCH,
                url,
                ...body,
                timeout: this._timeoutOfAtLeast(300_000) // 5-min timeout similar to Python
            } as RequestConfig, KBResponseHandler) as KnowledgeBaseUpdateResponse;

            // Check if server reported any files that failed to upload
            if (response.not_uploaded && response.not_uploaded.length > 0) {
                throw new SDKException(
                    `Server reported that some files were not uploaded successfully: ${response.not_uploaded.join(', ')}`
                );
            }

            let files = Array.isArray(response.files) ? response.files.filter(id => !this._deletedFiles.has(id)) : response.files;
            if (paths.length) {
                // file_ids acknowledges this upload; files is the complete updated collection.
                if (files !== undefined) {
                    const previous = new Set(existingFiles);
                    const newIds = (ids: unknown) => Array.isArray(ids)
                        ? [...new Set<string>(ids)].filter(id => !previous.has(id))
                        : undefined;
                    if ((newIds(files)?.length ?? 0) > paths.length) {
                        // Another program added files, or deleted some that the answer still holds. The listing leaves those out.
                        try {
                            const current = new Set(await this._getFileIds(kb.id));
                            files = files.filter(id => current.has(id));
                        } catch (error) {
                            console.warn(`[futureagi] The files were added, but kb.files may still have deleted files: ${error instanceof Error ? error.message : String(error)}`);
                        }
                    }
                    const added = newIds(files);
                    if (!added || added.length < paths.length) checkUploadCount(added, paths.length);
                }
                if (response.file_ids !== undefined || files === undefined) {
                    checkUploadCount(response.file_ids, paths.length);
                }
            }
            if (response.id) kb.id = response.id;
            if (response.name) kb.name = response.name;
            if (files) {
                kb.files = files;
                kb.files_uploaded = files.length;
            } else if (response.file_ids && existingFiles) {
                kb.files = [...existingFiles, ...response.file_ids];
                kb.files_uploaded = kb.files.length;
            }

            this._opened(kb);
            return this;

        } catch (error) {
            rethrowRefusal(error);
            if (error instanceof SDKException) {
                throw error;
            }
            throw new SDKException(
                "Failed to update the Knowledge Base due to an unexpected error.",
                error as Error
            );
        }
    }

    /**
     * Delete files from the Knowledge Base
     */
    async deleteFilesFromKb({
        kbName,
        fileNames
    }: {
        kbName: string;
        fileNames: string[];
    }): Promise<KnowledgeBase> {
        await this.ready.catch(() => {});
        try {
            const kb = await this._openKbByName(kbName, 'deleteFilesFromKb');

            if (!fileNames || fileNames.length === 0) {
                throw new SDKException(
                    "Files to be deleted not found or list is empty. Please provide correct File Names."
                );
            }

            const url = `${this.baseUrl}/${Routes.knowledge_base_files}`;
            const data = {
                file_names: fileNames,
                kb_id: kb.id
            };

            await this.request({
                method: HttpMethod.DELETE,
                url,
                json: data,
                headers: { 'Content-Type': 'application/json' }
            } as RequestConfig, KBResponseHandler);

            if (kb.id && kb.files) {
                // The files are deleted at this point, so a list that cannot be read is no failure of this call.
                try {
                    const current = await this._getFileIds(kb.id);
                    for (const id of kb.files) if (!current.includes(id)) this._deletedFiles.add(id);
                    kb.files = current;
                } catch (error) {
                    console.warn(`[futureagi] The files were deleted, but kb.files still has them: ${error instanceof Error ? error.message : String(error)}`);
                }
                kb.files_uploaded = kb.files.length;
            } else {
                delete kb.files_uploaded;
            }
            this._opened(kb);
            return this;

        } catch (error) {
            rethrowRefusal(error);
            if (error instanceof SDKException) {
                throw error;
            }
            throw new SDKException(
                "Failed to delete files from the Knowledge Base due to an unexpected error.",
                error as Error
            );
        }
    }

    /**
     * Delete Knowledge Bases by their exact names or their IDs.
     *
     * Only `deleteKb()`, without an argument, deletes the open Knowledge Base. An argument without a name or an ID,
     * such as `{}`, `{ kbIds: [] }`, or a variable that is `undefined` or `null`, is an error, and nothing is deleted.
     *
     * `updateKb` and `deleteFilesFromKb` open the Knowledge Base that they name, and `createKb` opens the new one.
     * After a `createKb` that failed, also one with the name of the open Knowledge Base, or after one of the other two
     * failed for another Knowledge Base than the open one, `deleteKb()` without an argument is an error until such a
     * call succeeds. For a clean-up, give `kbIds`.
     */
    async deleteKb(target?: {
        kbNames?: string | string[];
        kbIds?: string | string[];
    }): Promise<KnowledgeBase> {
        // deleteKb(undefined) is a call with an argument: a variable without a value must not delete the open one
        const hasArgument = arguments.length > 0;
        const names = deleteTargets(target?.kbNames);
        const ids = deleteIds(target?.kbIds);
        if (hasArgument && !names.length && !ids.length) {
            throw new SDKException(NO_DELETE_TARGET);
        }
        if (hasArgument) {
            await this.ready.catch(() => {});
        } else if (!this.kb?.id) {
            await this.ready;
        }
        try {
            const resolvedIds: string[] = [];

            // Resolve names first
            if (names.length) {
                for (const n of names) {
                    try {
                        const conf = await this._getKbFromName(n);
                        resolvedIds.push(String(conf.id));
                    } catch (error) {
                        // a refused request is not a name that was not found
                        rethrowRefusal(error);
                        if (error instanceof InvalidAuthError) {
                            throw error;
                        }
                        if (!(error instanceof KnowledgeBaseNotFoundError)) {
                            throw error;
                        }
                    }
                }
                if (resolvedIds.length === 0) {
                    throw new SDKException('None of the provided Knowledge Base names could be resolved.');
                }
            }

            // Legacy ids param
            resolvedIds.push(...ids);

            // The open Knowledge Base, only for a call without an argument
            if (!hasArgument && this.kb?.id) {
                if (this._unfinished) {
                    throw new SDKException(
                        `Nothing was deleted: ${this._unfinished} has not succeeded, so it is not clear which Knowledge ` +
                            `Base to delete. '${this.kb.name}' is open. Give the ID or the exact name (kbIds or kbNames), ` +
                            'or open or create the right one first.'
                    );
                }
                resolvedIds.push(this.kb.id);
            }

            if (resolvedIds.length === 0) {
                throw new SDKException('No Knowledge Base specified for deletion.');
            }

            const url = `${this.baseUrl}/${Routes.knowledge_base}`;
            const jsonPayload = { kb_ids: resolvedIds };

            await this.request({
                method: HttpMethod.DELETE,
                url,
                json: jsonPayload,
                headers: { 'Content-Type': 'application/json' }
            } as RequestConfig, KBResponseHandler);

            // Clear current KB if it was deleted
            if (this.kb && this.kb.id && resolvedIds.includes(this.kb.id)) {
                this.kb = undefined;
                this._unfinished = undefined;
            }

            return this;

        } catch (error) {
            rethrowRefusal(error);
            if (error instanceof SDKException) {
                throw error;
            }
            throw new SDKException(
                "Failed to delete Knowledge Base(s) due to an unexpected error.",
                error as Error
            );
        }
    }

    /**
     * Create a Knowledge Base
     */
    async createKb(
        name?: string,
        filePaths: string | string[] = []
    ): Promise<KnowledgeBase> {
        await this.ready.catch(() => {});
        try {

            const finalKbName = name || (this.kb?.name) || "Unnamed KB";
            if (this.kb) this._unfinished = `createKb for '${finalKbName}'`;
            const url = `${this.baseUrl}/${Routes.knowledge_base}`;

            const paths = filePaths.length ? await this._checkFilePaths(filePaths) : [];

            const response = await this.request({
                method: HttpMethod.POST,
                url,
                ...await uploadBody({ name: finalKbName }, paths),
                timeout: this._timeoutOfAtLeast(300_000)
            } as RequestConfig, KBResponseHandler) as KnowledgeBaseCreateResponse;

            // Check if server reported any files that failed to upload during creation
            if (response.not_uploaded && response.not_uploaded.length > 0) {
                throw new SDKException(
                    `Server reported that some files were not uploaded during Knowledge Base creation: ${response.not_uploaded.join(', ')}`
                );
            }

            if (paths.length) checkUploadCount(response.file_ids, paths.length);
            this._opened({
                id: response.kb_id,
                name: response.kb_name,
                files: response.file_ids || []
            });
            this._initError = undefined;

            return this;

        } catch (error) {
            rethrowRefusal(error);
            if (error instanceof SDKException) {
                throw error;
            }
            throw new SDKException(
                "Failed to create the Knowledge Base due to an unexpected error.",
                error as Error
            );
        }
    }

    /**
     * List all knowledge bases
     */
    async listKbs(search?: string): Promise<KnowledgeBaseConfig[]> {
        try {
            const params = search ? { search } : {};
            
            const response = await this.request({
                method: HttpMethod.GET,
                url: `${this.baseUrl}/${Routes.knowledge_base_list}`,
                params
            } as RequestConfig, KBResponseHandler) as KnowledgeBaseListResponse;

            return response.result.table_data.map(item => ({
                id: item.id,
                name: item.name,
                status: item.status,
                files: item.files
            }));

        } catch (error) {
            rethrowRefusal(error);
            if (error instanceof SDKException) {
                throw error;
            }
            throw new SDKException(
                "Failed to list Knowledge Bases due to an unexpected error.",
                error as Error
            );
        }
    }

    /**
     * Get knowledge base by name
     */
    private async _getKbFromName(kbName: string): Promise<KnowledgeBaseConfig> {
        const response = await this.request({
            method: HttpMethod.GET,
            url: `${this.baseUrl}/${Routes.knowledge_base_list}`,
            params: { search: kbName }
        } as RequestConfig, KBResponseHandler) as KnowledgeBaseListResponse;

        const matches = response.result.table_data?.filter(row => row.name === kbName);
        if (!matches?.length) {
            throw new KnowledgeBaseNotFoundError(`Knowledge Base with name '${kbName}' not found.`);
        }
        if (matches.length > 1) {
            throw new SDKException(
                `Multiple Knowledge Bases found with the name '${kbName}'. Nothing was changed. Use the ID (one of ` +
                    `${matches.map(row => row.id).join(', ')}): deleteKb({ kbIds }), or with new Client() ` +
                    'fileKnowledgeBases.update({ kb_id, ... }) and fileKnowledgeBases.files.delete({ kb_id, file_names }).'
            );
        }

        const { id, name, status, files_uploaded, files } = matches[0];
        return { id, name, status, files_uploaded, files };
    }

    /**
     * Opens the Knowledge Base that has this name on the server now: the name of the open one may have passed to another.
     * When it is still the same one, what is known about its files stays. When another one was open, deleteKb() without
     * an argument stops until a call succeeds.
     */
    private async _openKbByName(kbName: string, call: string): Promise<KnowledgeBaseConfig> {
        const before = this.kb;
        const beforeId = before?.id;
        const unfinished = `${call} for '${kbName}'`;
        if (before && before.name !== kbName) this._unfinished = unfinished;
        const found = await this._getKbFromName(kbName);
        if (before && beforeId !== found.id) this._unfinished = unfinished;
        if (this.kb?.id && this.kb.id === found.id) {
            this.kb.name = found.name;
        } else {
            this.kb = found;
        }
        return this.kb;
    }

    /** A call that named or created this Knowledge Base has succeeded. */
    private _opened(kb: KnowledgeBaseConfig): void {
        this.kb = kb;
        this._unfinished = undefined;
    }

    private async _getFileIds(kbId: string): Promise<string[]> {
        const ids = new Set<string>();
        for (let page = 0; ; page++) {
            const { table_data, total_rows } = await this.request({
                method: HttpMethod.POST,
                url: `${this.baseUrl}/${Routes.knowledge_base_files}`,
                json: { kb_id: kbId, page_number: page, page_size: 100 }
            }, KBResponseHandler) as { table_data: { id: string }[]; total_rows: number };

            const previousSize = ids.size;
            for (const row of table_data) ids.add(row.id);
            if (ids.size >= total_rows) return [...ids];
            if (ids.size === previousSize) {
                throw new SDKException('Could not list all file IDs before the Knowledge Base update.');
            }
        }
    }

    /**
     * Validate file paths
     */
    private async _checkFilePaths(filePaths: string | string[]): Promise<string[]> {
        if (typeof filePaths === 'string') {
            try {
                const stats = await fs.promises.stat(filePaths);
                
                if (stats.isDirectory()) {
                    const files = await fs.promises.readdir(filePaths);
                    const allFiles: string[] = [];
                    
                    for (const file of files) {
                        // Hidden files such as .DS_Store are not documents.
                        if (file.startsWith('.')) continue;
                        const fullPath = path.join(filePaths, file);
                        const fileStats = await fs.promises.stat(fullPath);
                        if (fileStats.isFile()) {
                            allFiles.push(fullPath);
                        }
                    }
                    
                    if (allFiles.length === 0) {
                        throw new FileNotFoundException(
                            filePaths,
                            `The directory '${filePaths}' is empty or contains no files.`
                        );
                    }
                    
                    return allFiles;
                } else if (stats.isFile()) {
                    return [filePaths];
                } else {
                    throw new FileNotFoundException(
                        filePaths,
                        `The provided path '${filePaths}' is not a valid file or directory.`
                    );
                }
            } catch (error) {
                if (error instanceof FileNotFoundException) {
                    throw error;
                }
                throw new FileNotFoundException(
                    filePaths,
                    `The provided path '${filePaths}' does not exist or is not accessible.`
                );
            }
        } else if (Array.isArray(filePaths)) {
            if (filePaths.length === 0) {
                throw new FileNotFoundException(
                    filePaths,
                    "The provided list of file paths is empty."
                );
            }

            const validPaths: string[] = [];
            const missingFiles: string[] = [];

            for (const filePath of filePaths) {
                try {
                    const stats = await fs.promises.stat(filePath);
                    if (stats.isFile()) {
                        validPaths.push(filePath);
                    } else {
                        missingFiles.push(filePath);
                    }
                } catch {
                    missingFiles.push(filePath);
                }
            }

            if (missingFiles.length > 0) {
                throw new FileNotFoundException(
                    missingFiles,
                    `Some file paths are invalid, not files, or do not exist: ${missingFiles.join(', ')}`
                );
            }

            if (validPaths.length === 0) {
                throw new FileNotFoundException(
                    filePaths,
                    "No valid files found in the provided list."
                );
            }

            return validPaths;
        } else {
            throw new SDKException(
                `Unsupported type for file_paths: ${typeof filePaths}. Expected string or array.`
            );
        }
    }
}

export default KnowledgeBase;
