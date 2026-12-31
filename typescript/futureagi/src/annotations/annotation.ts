import { APIKeyAuth, authError } from '../api/auth';
import { handwrittenUserAgent } from '../api/user-agent';
import { HttpMethod, RequestConfig } from '../api/types';
import { Routes } from '../utils/routes';
import { SDKException, InvalidAuthError } from '../utils/errors';
import { isBlankBaseUrlError } from '../utils/blank-base-url';
import { insecureHttpCause } from '../utils/plain-http';
import {
  AnnotationLabel,
  Project,
  BulkAnnotationResponse,
  AnnotationRecord,
  BackendAnnotationRecord,
  AnnotationOptions,
} from './types';

/** The label type on the server for each `annotation.{name}.{type}` column type. */
const LABEL_TYPES: Record<string, string> = {
  text: 'text',
  label: 'categorical',
  score: 'numeric',
  rating: 'star',
  thumbs: 'thumbs_up_down',
};

const THUMBS = new Map([
  ['true', true], ['up', true], ['yes', true], ['1', true],
  ['false', false], ['down', false], ['no', false], ['0', false],
]);

export class Annotation extends APIKeyAuth {
  /**
   * SDK client for logging human annotations using flat DataFrame-style format.
   * 
   */
  constructor(options: AnnotationOptions = {}) {
    super({
        fiApiKey: options.fiApiKey,
        fiSecretKey: options.fiSecretKey,
        fiBaseUrl: options.fiBaseUrl,
        timeout: options.timeout,
        allowInsecureHttp: options.allowInsecureHttp,
        defaultHeaders: options.defaultHeaders,
        userAgent: options.userAgent ?? handwrittenUserAgent(),
    });
  }

  async logAnnotations(
    records: AnnotationRecord[],
    options: {
      projectName?: string;
      timeout?: number;
    } = {}
  ): Promise<BulkAnnotationResponse> {
    /**
     * Log annotations using flat DataFrame-style format.
     * 
     * Expected record format:
     * - context.span_id: Span ID for the annotation
     * - annotation.{name}.text: Text annotations
     * - annotation.{name}.label: Categorical annotations  
     * - annotation.{name}.score: Numeric annotations
     * - annotation.{name}.rating: Star ratings (1-5)
     * - annotation.{name}.thumbs: Thumbs up/down (true/false)
     * - annotation.notes: Optional notes text
     * 
     * @param records Array of annotation records
     * @param options.projectName Project name for label scoping
     * @param options.timeout Request timeout
     * 
     * @example
     * ```typescript
     * const records = [
     *   {
     *     'context.span_id': 'span123',
     *     'annotation.quality.text': 'good response',
     *     'annotation.rating.rating': 4,
     *     'annotation.helpful.thumbs': true,
     *     'annotation.notes': 'Great response!'
     *   }
     * ];
     * 
     * const response = await client.logAnnotations(records, {
     *   projectName: 'My Project'
     * });
     * ```
     */

    if (!Array.isArray(records)) {
      throw new Error('Records must be an array');
    }

    // Convert flat records to nested backend format
    const backendRecords = await this._convertRecordsToBackendFormat(
      records, 
      options.projectName
    );

    console.log(`Sending ${backendRecords.length} annotation records via bulk endpoint`);

    const config: RequestConfig = {
      method: HttpMethod.POST,
      url: `${this.baseUrl}/${Routes.BULK_ANNOTATION}`,
      data: { records: backendRecords },
      timeout: options.timeout,
    };

    try {
      const response = await this.request(config);
      return this._parseBulkAnnotationResponse(response.data);
    } catch (error: any) {
      this._handleRequestError(error, 'Bulk annotation request failed', true);
    }
  }

  async getLabels(options: {
    projectId?: string;
    timeout?: number;
  } = {}): Promise<AnnotationLabel[]> {
    /**
     * Fetch annotation labels available to the user.
     */
    const params: Record<string, string> = {};
    if (options.projectId) {
      params.project_id = options.projectId;
    }

    const config: RequestConfig = {
      method: HttpMethod.GET,
      url: `${this.baseUrl}/${Routes.GET_ANNOTATION_LABELS}`,
      params,
      timeout: options.timeout,
    };

    try {
      const response = await this.request(config);
      const data = response.data;
      
      // Handle wrapped response
      const labelsData = data.result || data;
      return labelsData.map((item: any) => ({
        id: item.id,
        name: item.name,
        type: item.type,
        description: item.description,
        settings: item.settings,
      }));
    } catch (error: any) {
      this._handleRequestError(error, 'Failed to fetch annotation labels');
    }
  }

  async listProjects(options: {
    projectType?: string;
    name?: string;
    pageNumber?: number;
    pageSize?: number;
    timeout?: number;
  } = {}): Promise<Project[]> {
    /**
     * List available projects.
     */
    const params: Record<string, string | number> = {
      page_number: options.pageNumber || 0,
      page_size: options.pageSize || 20,
    };
    
    if (options.projectType) {
      params.project_type = options.projectType;
    }
    if (options.name) {
      params.name = options.name;
    }

    const config: RequestConfig = {
      method: HttpMethod.GET,
      url: `${this.baseUrl}/${Routes.LIST_PROJECTS}`,
      params,
      timeout: options.timeout,
    };

    try {
      const response = await this.request(config);
      const data = response.data;
      
      // Handle wrapped response with metadata
      let projectsData = data.result || data;
      if (projectsData.table) {
        projectsData = projectsData.table;
      }
      
      return projectsData.map((item: any) => ({
        id: item.id,
        name: item.name,
        project_type: item.project_type,
        created_at: item.created_at,
      }));
    } catch (error: any) {
      this._handleRequestError(error, 'Failed to list projects');
    }
  }

  private async _convertRecordsToBackendFormat(
    records: AnnotationRecord[],
    projectName?: string
  ): Promise<BackendAnnotationRecord[]> {
    const backendRecords: BackendAnnotationRecord[] = [];
    const withoutSpan: number[] = [];
    const ignoredColumns = new Set<string>();
    let labels: AnnotationLabel[] | undefined;

    for (const [index, record] of records.entries()) {
      const spanId = record['context.span_id'];
      if (!spanId) {
        withoutSpan.push(index + 1);
        continue;
      }

      const backendRecord: BackendAnnotationRecord = {
        observation_span_id: spanId,
        annotations: [],
        notes: [] as Array<{ text: string }>,
      };

      // Process annotation columns
      for (const [key, value] of Object.entries(record)) {
        if (key.startsWith('annotation.') && key !== 'annotation.notes' && value != null) {
          labels ??= await this.getLabels({
            projectId: projectName ? await this._getProjectId(projectName) : undefined,
          });
          const label = this._findLabel(key, labels, projectName);
          if (!label) {
            ignoredColumns.add(key);
            continue;
          }
          const annotation = this._annotationValue(key, label.valueType, value);
          if (annotation) {
            backendRecord.annotations.push({ annotation_label_id: label.id, ...annotation });
          }
        }
      }

      // Process notes
      if (record['annotation.notes']) {
        backendRecord.notes.push({ text: String(record['annotation.notes']) });
      }

      if (backendRecord.annotations.length > 0 || backendRecord.notes.length > 0) {
        backendRecords.push(backendRecord);
      }
    }

    if (withoutSpan.length > 0) {
      console.warn(
        `${withoutSpan.length} of ${records.length} annotation records have no 'context.span_id' and are not sent (first: record ${withoutSpan[0]}).`
      );
    }
    if (ignoredColumns.size > 0) {
      console.warn(`These columns name no annotation label and are not sent: ${[...ignoredColumns].join(', ')}.`);
    }
    return backendRecords;
  }

  /** The label a column names, or undefined when a column that is not in the form `annotation.{name}.{type}` names none. */
  private _findLabel(
    column: string,
    labels: AnnotationLabel[],
    projectName?: string
  ): { id: string; valueType: string } | undefined {
    const [, name, valueType] = /^annotation\.(.+)\.([^.]+)$/.exec(column) ?? [];
    const labelType = LABEL_TYPES[valueType];
    const label = labels.find(l => l.name === name && l.type.toLowerCase() === labelType);
    if (label) {
      return { id: label.id, valueType };
    }
    // The name of a label may hold dots, but such a column may also be the caller's own.
    if (column.split('.').length !== 3) {
      return undefined;
    }
    throw new SDKException(
      labelType
        ? `No annotation label found for name '${name}' and type '${valueType}' in project '${projectName}'`
        : `'${column}' is not annotation.{name}.{type} with a type of ${Object.keys(LABEL_TYPES).join(', ')}.`
    );
  }

  /** A value in the field for its column type, or undefined for a blank cell. */
  private _annotationValue(
    column: string,
    valueType: string,
    value: NonNullable<AnnotationRecord[string]>
  ): Omit<BackendAnnotationRecord['annotations'][number], 'annotation_label_id'> | undefined {
    if (valueType === 'text') {
      return { value: String(value) };
    }
    if (valueType === 'label') {
      return { value_str_list: Array.isArray(value) ? value.map(String) : [String(value)] };
    }
    const text = String(value).trim();
    if (!text) {
      return undefined;
    }
    if (valueType === 'thumbs') {
      const thumbs = typeof value === 'string' ? THUMBS.get(text.toLowerCase()) : Boolean(value);
      if (thumbs === undefined) {
        throw new SDKException(`'${column}' must be true or false, got '${value}'.`);
      }
      return { value_bool: thumbs };
    }
    // score and rating
    if (!Number.isFinite(Number(value))) {
      throw new SDKException(`'${column}' must be a number, got '${value}'.`);
    }
    return { value_float: Number(value) };
  }

  /**
   * The project with this name, else the only one with it in another case, else the only one whose name contains it:
   * the server returns all of these.
   */
  private async _getProjectId(projectName: string): Promise<string> {
    const found = await this.listProjects({ name: projectName, pageSize: 100 });
    const exact = found.filter(p => p.name === projectName);
    const anyCase = found.filter(p => p.name.toLowerCase() === projectName.toLowerCase());
    const projects = [exact, anyCase, found].find(matches => matches.length > 0) ?? [];
    if (projects.length === 0) {
      throw new SDKException(`Project '${projectName}' not found`);
    }
    if (projects.length > 1) {
      const projectList = projects.map(p => `${p.name} (id: ${p.id})`).join(', ');
      throw new SDKException(`Multiple projects found for '${projectName}': ${projectList}`);
    }
    if (anyCase.length === 0) {
      console.warn(`No project is named '${projectName}'; the labels of '${projects[0].name}' are used.`);
    }
    return projects[0].id;
  }

  private _handleRequestError(
    error: any,
    fallbackMessage: string,
    useResponseMessage = false
  ): never {
    if (isBlankBaseUrlError(error)) {
      throw new SDKException(error.message, error);
    }
    const refusal = insecureHttpCause(error); // keeps its code
    if (refusal) {
      throw refusal;
    }
    if (error instanceof InvalidAuthError) {
      throw error;
    }
    const status = error?.response?.status;
    if (status === 401 || status === 403) {
      throw authError(error.response);
    }
    if (error instanceof SDKException) {
      throw new SDKException(`${fallbackMessage}: ${error.message}`, error);
    }
    throw new SDKException(
      (useResponseMessage ? error?.response?.data?.message : undefined) || fallbackMessage,
      error instanceof Error ? error : undefined
    );
  }

  private _parseBulkAnnotationResponse(data: any): BulkAnnotationResponse {
    // Handle wrapped response
    if (data.result) {
      data = data.result;
    }

    return {
      message: data.message || 'Bulk annotation completed',
      annotations_created: data.annotations_created || 0,
      annotations_updated: data.annotations_updated || 0,
      notes_created: data.notes_created || 0,
      succeeded_count: data.succeeded_count || 0,
      errors_count: data.errors_count || 0,
      warnings_count: data.warnings_count || 0,
      warnings: data.warnings,
      errors: data.errors,
    };
  }
}
