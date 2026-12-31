/**
 * Type definitions for the Annotation module
 */

export interface AnnotationLabel {
  id: string;
  name: string;
  type: string;
  description?: string;
  settings?: Record<string, any>;
}

export interface Project {
  id: string;
  name: string;
  project_type?: string;
  created_at?: string;
}

export interface BulkAnnotationResponse {
  message: string;
  annotations_created: number;
  annotations_updated: number;
  notes_created: number;
  succeeded_count: number;
  errors_count: number;
  warnings_count: number;
  warnings?: Array<Record<string, any>>;
  errors?: Array<Record<string, any>>;
}

export interface AnnotationRecord {
  'context.span_id': string;
  'annotation.notes'?: string;
  [key: string]: string | number | boolean | string[] | undefined;
}

export interface BackendAnnotationRecord {
  observation_span_id: string;
  annotations: Array<{
    annotation_label_id: string;
    value?: string;
    value_float?: number;
    value_bool?: boolean;
    value_str_list?: string[];
  }>;
  notes: Array<{ text: string }>;
}

export interface AnnotationOptions {
  fiApiKey?: string;
  fiSecretKey?: string;
  fiBaseUrl?: string;
  timeout?: number;
  /** Send keyed requests over plain http to hosts that are not loopback (also FI_ALLOW_INSECURE_HTTP=1). */
  allowInsecureHttp?: boolean;
  /** Additional default headers sent on every request. */
  defaultHeaders?: Record<string, string>;
  /** Override the default User-Agent header. */
  userAgent?: string;
}