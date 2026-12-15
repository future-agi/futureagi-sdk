import { AxiosResponse } from 'axios';
import {
  APIKeyAuth,
  APIKeyAuthConfig,
  ResponseHandler,
} from '../api/auth';
import { handwrittenUserAgent } from '../api/user-agent';
import { HttpMethod, RequestConfig } from '../api/types';
import { Routes } from '../utils/routes';
import { ModelConfig, PromptTemplate, MessageBase, Variables } from './types';
import { PromptLabels, findVersionEntry, setDefaultVersion as labelsSetDefaultVersion, getTemplateLabels as labelsGetTemplateLabels, assignLabelToTemplateVersion as labelsAssign, removeLabelFromTemplateVersion as labelsRemove } from './labels';
import {
  InvalidAuthError,
  PromptLabelAssignmentFailed,
  SDKException,
  TemplateAlreadyExists,
  TemplateNotFound,
} from '../utils/errors';
import { insecureHttpCause } from '../utils/plain-http';

/** The error code of the server's refusal to create a template under a name it already has. */
const TEMPLATE_EXISTS_CODE = 'TEMPLATE_ALREADY_EXIST';

/** The server's message for the same refusal when it sends no code. */
const TEMPLATE_EXISTS_TEXT = 'A template with this name already exists.';

/** The server's answer for a template name it does not have. */
const TEMPLATE_NOT_FOUND_TEXT = 'No PromptTemplate matches the given query';

/** The by-name route's answer when more than one template has the name ("... get() returned more than one
 * PromptTemplate -- it returned 2!"). */
const DUPLICATE_NAMES_TEXT = 'returned more than one PromptTemplate';

/** The label route's answer for a label that no version of the template has ("No version found for label ..."). */
const LABEL_NOT_FOUND_TEXT = 'No version found for label';

/** The label route's answer for a version the template does not have ("No version 'v2' found for this template", and
 * "... for template 'x'"). */
const VERSION_NOT_FOUND = /No version '[^']*' found for (?:this template|template ')/;

/** The label a lookup by name asks for when it is given neither a version nor a label. */
const PRODUCTION_LABEL = 'production';

/**
 * Simple JSON handler – returns parsed JSON on success, handles common auth/not-found errors.
 */
class SimpleJsonResponseHandler extends ResponseHandler<Record<string, any>, Record<string, any>> {
  public static _parseSuccess(response: AxiosResponse): Record<string, any> {
    return response.data;
  }

  public static _handleError(response: AxiosResponse): never {
    if (response.status === 401 || response.status === 403) {
      throw new InvalidAuthError();
    }
    if (response.status === 404) {
      throw new TemplateNotFound('unknown');
    }
    // Fallback – use generic logic from base class
    return super._handleError(response);
  }
}

/**
 * Response handler for prompt-template related endpoints. Converts backend payloads into
 * strongly-typed `PromptTemplate` instances where appropriate.
 */
class PromptResponseHandler extends ResponseHandler<
  Record<string, any>,
  PromptTemplate | string | Record<string, any>
> {
  private static _buildModelConfig(cfgSrc: Record<string, any> | undefined): ModelConfig {
    if (!cfgSrc) return new ModelConfig();

    return new ModelConfig({
      model_name: cfgSrc.model_name ?? cfgSrc.model,
      temperature: cfgSrc.temperature ?? 0,
      frequency_penalty: cfgSrc.frequency_penalty ?? 0,
      presence_penalty: cfgSrc.presence_penalty ?? 0,
      max_tokens: cfgSrc.max_tokens,
      top_p: cfgSrc.top_p ?? 0,
      response_format: cfgSrc.response_format,
      tool_choice: cfgSrc.tool_choice,
      tools: cfgSrc.tools ?? null,
    });
  }

  private static _toPromptTemplate(data: Record<string, any>): PromptTemplate {
    const promptConfigRaw = data.prompt_config;
    let modelConfiguration: ModelConfig | undefined;
    let messages: MessageBase[] = [];

    if (promptConfigRaw && Array.isArray(promptConfigRaw) && promptConfigRaw.length > 0) {
      const pc = promptConfigRaw[0];
      modelConfiguration = this._buildModelConfig(pc.configuration || {});
      messages = pc.messages || [];
    }

    return new PromptTemplate({
      id: data.id,
      name: data.name,
      description: data.description ?? '',
      messages,
      model_configuration: modelConfiguration,
      variable_names: data.variable_names ?? {},
      version: data.version,
      is_default: data.is_default ?? true,
      evaluation_configs: data.evaluation_configs ?? [],
      status: data.status,
      error_message: data.error_message,
      // include labels metadata if provided by get-by-name endpoint
      ...(Array.isArray(data.labels) ? { labels: data.labels } : {}),
      placeholders: data.placeholders ?? {},
    });
  }

  public static _parseSuccess(response: AxiosResponse): any {
    const { data } = response;
    const url = response.config.url ?? '';
    const method = response.config.method?.toUpperCase() ?? 'GET';

    // Search endpoint: /prompt-templates/?search=<name>
    if (url.includes('search=')) {
      const results = data.results ?? [];
      const name = url.split('search=')[1];
      const found = results.find((it: any) => it.name === name);
      if (found) return found.id;
      throw new SDKException(`No template found with the given name: ${name}`);
    }

    // A GET returns the template, which the backend may wrap as { status, result: {...} }; a flat payload is used as
    // is (as in the Python SDK). This also holds after a redirect, where the URL carries the query.
    const wrapped = data?.result && typeof data.result === 'object' && !Array.isArray(data.result);
    const body = wrapped ? data.result : data;

    // GET template by ID endpoint
    if (method === HttpMethod.GET && !url.endsWith('/')) {
      // Heuristic: treat as single-template retrieval by ID
      return this._toPromptTemplate(body);
    }

    // GET template by name, or by name and version/label – keep parity with Python SDK behaviour.
    if (
      method === HttpMethod.GET &&
      (url.includes(Routes.get_template_by_name) || url.includes(Routes.prompt_label_get_by_name))
    ) {
      return this._toPromptTemplate(body);
    }

    // POST create template endpoint returns { result: {...} }
    if (method === HttpMethod.POST && url.endsWith(Routes.create_template)) {
      return data.result ?? data;
    }

    // Fallback to raw payload
    return data;
  }

  public static _handleError(response: AxiosResponse): never {
    // Optional debug output
    if (process.env.FI_SDK_DEBUG === '1' || process.env.FI_SDK_DEBUG === 'true') {
      /* eslint-disable no-console */
      console.error('[PromptResponseHandler] HTTP', response.status, 'payload:', response.data);
      /* eslint-enable no-console */
    }

    if (response.status === 401 || response.status === 403) {
      throw new InvalidAuthError();
    }
    if (response.status === 404) {
      // Attempt to parse the template name from query string if present
      const url = response.config.url ?? '';
      const match = url.match(/name=([^&]+)/);
      const name = match ? decodeURIComponent(match[1]) : 'unknown';
      throw new TemplateNotFound(name);
    }
    if (response.status === 400) {
      const detail = response.data ?? {};
      if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
        // The server's error envelope puts the code at the top level ("code"), and keeps a dict "result" with
        // "error_code" and "name" when the view gives one; older servers send "error_code" at the top.
        const result =
          detail.result && typeof detail.result === 'object' && !Array.isArray(detail.result) ? detail.result : {};
        if ([detail.code, detail.error_code, result.error_code].includes(TEMPLATE_EXISTS_CODE)) {
          throw new TemplateAlreadyExists(detail.name || result.name || '<unknown>');
        }

        // The server reports a name it does not have as HTTP 400 with these words rather than 404. The
        // "Failed to retrieve template" prefix alone is not a not-found: that route puts it on every error it catches.
        const text = [detail.result, detail.message, detail.detail]
          .filter((value): value is string => typeof value === 'string')
          .join(' ');
        if (text.includes(TEMPLATE_NOT_FOUND_TEXT)) {
          throw new TemplateNotFound('unknown');
        }
      }

      const msg =
        detail.result ||
        detail.message ||
        detail.error ||
        (() => {
          try {
            return JSON.stringify(detail);
          } catch {
            return undefined;
          }
        })() ||
        'Bad request – please verify request body.';
      throw new SDKException(msg);
    }

    return super._handleError(response);
  }
}

/**
 * The server answered that the template, or the version or label asked for, does not exist: a `TemplateNotFound`, or
 * a bad request (a plain `SDKException`) with the label route's words for a missing label or version.
 */
function templateMissing(err: unknown): boolean {
  if (err instanceof TemplateNotFound) {
    return true;
  }
  if (!(err instanceof SDKException) || err.constructor !== SDKException) {
    return false;
  }
  return err.message.includes(LABEL_NOT_FOUND_TEXT) || VERSION_NOT_FOUND.test(err.message);
}

/** The options of a lookup by name. */
interface TemplateLookupOptions {
  /** The label of the version to fetch. */
  label?: string;
  /** The version to fetch. */
  version?: string;
  /** With neither a version nor a label: fetch the server's default version when no version has the 'production'
   * label (or the label route answers that the template does not exist), with a warning, instead of raising
   * `TemplateNotFound`. */
  allowDefaultFallback?: boolean;
}

/**
 * The lookup of `getTemplateByName` and `Prompt.open`, sent with `client` (its keys, base URL and options).
 *
 * With a version or a label, that version is fetched. With neither, the version labelled 'production' is fetched.
 * When the server answers that no version has that label, or that the template does not exist, `TemplateNotFound` is
 * raised; with `allowDefaultFallback` the server's default version is fetched instead and a warning is written. Any
 * other failure (a denial, another bad request, a server error, no answer) is raised as it is.
 */
async function lookupTemplateByName(
  client: APIKeyAuth,
  name: string,
  { label, version, allowDefaultFallback = false }: TemplateLookupOptions = {},
): Promise<PromptTemplate> {
  const get = async (route: string, params: Record<string, any>): Promise<PromptTemplate> =>
    (await client.request(
      {
        method: HttpMethod.GET,
        url: `${client.baseUrl}/${route}`,
        params,
      } as RequestConfig,
      PromptResponseHandler,
    )) as PromptTemplate;

  // If a specific version or label is provided, use the direct endpoint. No fallback.
  if (version || label) {
    const params: Record<string, any> = { name };
    if (version) params.version = version;
    if (label) params.label = label;
    return get(Routes.prompt_label_get_by_name, params);
  }

  try {
    return await get(Routes.prompt_label_get_by_name, { name, label: PRODUCTION_LABEL });
  } catch (err) {
    // Only an answer that the label or the template does not exist is a "not found"; anything else is raised as it is.
    if (!templateMissing(err)) {
      throw err;
    }
    if (!allowDefaultFallback) {
      throw new TemplateNotFound(
        name,
        `Prompt template '${name}' has no version with the '${PRODUCTION_LABEL}' label, or does not exist. Pass a ` +
          `version or a label, a fallback template, or allowDefaultFallback: true to use its default version.`,
        err instanceof Error ? err : undefined,
      );
    }
  }

  // The caller allowed the server's default version in place of the missing label.
  const template = await get(Routes.get_template_by_name, { name });
  // eslint-disable-next-line no-console
  console.warn(
    `[futureagi] No version of prompt template '${name}' has the '${PRODUCTION_LABEL}' label; using its default version.`,
  );
  return template;
}

/**
 * Main Prompt client – allows programmatic CRUD and execution of prompt templates.
 */
export class Prompt extends APIKeyAuth {
  public template?: PromptTemplate;
  private _pendingLabel?: string;

  // ---------- Static helpers ----------

  /**
   * List all prompt templates (raw JSON payload).
   */
  public static async listTemplates(options: APIKeyAuthConfig = {}): Promise<Record<string, any>> {
    const client = new APIKeyAuth({ ...options, userAgent: options.userAgent ?? handwrittenUserAgent() });
    try {
      const res = (await client.request({
        method: HttpMethod.GET,
        url: `${client.baseUrl}/${Routes.list_templates}`,
      } as RequestConfig)) as AxiosResponse;
      return (res as any).data ?? res;
    } finally {
      await client.close();
    }
  }

  /**
   * Fetch a template by its exact name.
   *
   * With a version or a label, that version is fetched. With neither, the version with the 'production' label is
   * fetched. When no version has that label, `TemplateNotFound` is raised, unless `allowDefaultFallback: true` is
   * passed: then the server's default version is fetched instead and a warning is written.
   *
   * `fallback` is a template to use when the server answers that the template, or the version or label asked for, does
   * not exist (with `allowDefaultFallback`, when the default version is not found either). It is then returned as given,
   * with a warning, and nothing is fetched for it. Any other failure (a denial, another bad request, a server error, no
   * answer) is raised as it is, with or without these options.
   */
  public static async getTemplateByName(
    name: string,
    {
      label,
      version,
      fallback,
      allowDefaultFallback,
      ...options
    }: APIKeyAuthConfig & {
      label?: string;
      version?: string;
      fallback?: PromptTemplate;
      allowDefaultFallback?: boolean;
    } = {},
  ): Promise<PromptTemplate> {
    const client = new APIKeyAuth({ ...options, userAgent: options.userAgent ?? handwrittenUserAgent() });
    try {
      return await lookupTemplateByName(client, name, { label, version, allowDefaultFallback });
    } catch (err) {
      if (fallback && templateMissing(err)) {
        // eslint-disable-next-line no-console
        console.warn(
          `[futureagi] Prompt template '${name}' was not found (${err instanceof Error ? err.message : String(err)}); ` +
            'using the fallback template passed by the caller.',
        );
        return fallback;
      }
      throw err;
    } finally {
      await client.close();
    }
  }


  /**
   * Delete template by name (helper).
   */
  public static async deleteTemplateByName(name: string, options: APIKeyAuthConfig = {}): Promise<boolean> {
    const client = new APIKeyAuth({ ...options, userAgent: options.userAgent ?? handwrittenUserAgent() });
    try {
      // The lookup by name alone: the label route answers a name without a label or version with HTTP 400.
      const tmpl = (await client.request(
        {
          method: HttpMethod.GET,
          url: `${client.baseUrl}/${Routes.get_template_by_name}`,
          params: { name },
        } as RequestConfig,
        PromptResponseHandler,
      )) as PromptTemplate;
      if (!tmpl?.id) {
        throw new SDKException(`The server returned no id for template '${name}'; nothing was deleted.`);
      }

      await client.request(
        {
          method: HttpMethod.DELETE,
          url: `${client.baseUrl}/${Routes.delete_template.replace('{template_id}', tmpl.id ?? '')}`,
        } as RequestConfig,
      );
      return true;
    } finally {
      await client.close();
    }
  }

  /** Set default version for a template by name (class helper). */
  public static async setDefaultVersion(
    templateName: string,
    version: string,
    options: APIKeyAuthConfig = {},
  ): Promise<Record<string, any>> {
    return labelsSetDefaultVersion(templateName, version, options);
  }

  /** List versions and labels for a template by name or id. */
  public static async getTemplateLabels(
    args: APIKeyAuthConfig & { template_name?: string; template_id?: string } = {},
  ): Promise<Record<string, any>> {
    return labelsGetTemplateLabels(args);
  }

  /** Assign label to template/version using only names. */
  public static async assignLabelToTemplateVersion(
    templateName: string,
    version: string,
    label: string,
    options: APIKeyAuthConfig = {},
  ): Promise<Record<string, any>> {
    return labelsAssign(templateName, version, label, options);
  }

  /** Remove label by name from template/version using only names. */
  public static async removeLabelFromTemplateVersion(
    templateName: string,
    version: string,
    label: string,
    options: APIKeyAuthConfig = {},
  ): Promise<Record<string, any>> {
    return labelsRemove(templateName, version, label, options);
  }

  // ---------- Instance ----------

  constructor(
    template?: PromptTemplate,
    options: APIKeyAuthConfig = {},
  ) {
    super({ ...options, userAgent: options.userAgent ?? handwrittenUserAgent() });

    if (template) {
      this.template = template;
    }
  }

  /**
   * Create a new draft prompt template.
   */
  async open(): Promise<Prompt> {
    if (!this.template) {
      throw new SDKException('template must be set');
    }

    // If template already has an ID it's already created – just return the client.
    if (this.template.id) {
      return this;
    }

    // Look the name up first. Only a definite "not found" lets the create go ahead. A name the server holds more than
    // once is reported as already existing. Any other answer to the lookup (a denial, a refused plain-http request, a
    // transport failure, a server error) is raised as it is and nothing is created.
    const name = this.template.name;
    if (name) {
      try {
        // Sent with this instance, so its options (allowInsecureHttp, timeout, ...) apply to the lookup. A template
        // that exists without a 'production' version is adopted at its default version (with a warning) rather than
        // read as "not found": creating it would only be refused as a duplicate name.
        const remote = await lookupTemplateByName(this, name, { allowDefaultFallback: true });

        // Found existing template – adopt it and return immediately
        this.template = remote;
        return this;
      } catch (err) {
        // A request refused for a plain-http host is not a "not found": it is passed on with its code.
        const refusal = insecureHttpCause(err);
        if (refusal) {
          throw refusal;
        }
        if (!(err instanceof TemplateNotFound)) {
          if (err instanceof SDKException && err.constructor === SDKException && err.message.includes(DUPLICATE_NAMES_TEXT)) {
            throw new TemplateAlreadyExists(name, undefined, err);
          }
          throw err;
        }
        // The server does not have the name: create it below.
      }
    }

    // Transform messages into backend-friendly format
    const { messages, placeholders } = this._prepareMessagesAndPlaceholders();

    const jsonPayload = {
      name: this.template.name,
      prompt_config: [
        {
          messages,
          configuration: {
            model: this.template.model_configuration?.model_name ?? 'gpt-4o-mini',
            temperature: this.template.model_configuration?.temperature,
            max_tokens: this.template.model_configuration?.max_tokens,
            top_p: this.template.model_configuration?.top_p,
            frequency_penalty: this.template.model_configuration?.frequency_penalty,
            presence_penalty: this.template.model_configuration?.presence_penalty,
          },
          placeholders: Object.keys(placeholders),
        },
      ],
      variable_names: this.template.variable_names,
      evaluation_configs: this.template.evaluation_configs ?? [],
      placeholders: placeholders,
    };

    let response: any;
    try {
      response = await this.request(
        {
          method: HttpMethod.POST,
          url: `${this.baseUrl}/${Routes.create_template}`,
          json: jsonPayload,
          timeout: 60000, // 60 second timeout for create operations
        } as RequestConfig,
        PromptResponseHandler,
      );
    } catch (error) {
      if (error instanceof TemplateAlreadyExists) {
        if (error.templateName === '<unknown>' && this.template.name) {
          throw new TemplateAlreadyExists(this.template.name, undefined, error);
        }
        throw error;
      }
      // A server that refuses a duplicate name with only the message text (no code) means the same thing.
      if (
        error instanceof SDKException &&
        error.constructor === SDKException &&
        error.message === TEMPLATE_EXISTS_TEXT &&
        this.template.name
      ) {
        throw new TemplateAlreadyExists(this.template.name, undefined, error);
      }
      throw error;
    }

    // Update template with returned info
    this.template.id = response.id;
    this.template.name = response.name;
    this.template.version = response.template_version ?? response.created_version ?? 'v1';

    return this;
  }

  private async _createNewDraft(): Promise<void> {
    if (!this.template || !this.template.id) {
      throw new SDKException('Template must be created before creating a new version.');
    }

    const { messages, placeholders } = this._prepareMessagesAndPlaceholders();

    const modelConfig = {
      model: this.template.model_configuration?.model_name ?? 'gpt-4o-mini',
      temperature: this.template.model_configuration?.temperature,
      max_tokens: this.template.model_configuration?.max_tokens,
      top_p: this.template.model_configuration?.top_p,
      frequency_penalty: this.template.model_configuration?.frequency_penalty,
      presence_penalty: this.template.model_configuration?.presence_penalty,
    };

    const body = {
      new_prompts: [
        {
          prompt_config: [
            {
              messages,
              configuration: modelConfig,
              placeholders: Object.keys(placeholders),
            },
          ],
          variable_names: this.template.variable_names,
          evaluation_configs: this.template.evaluation_configs ?? [],
          placeholders: placeholders,
        },
      ],
    };

    const url = `${this.baseUrl}/${Routes.add_new_draft.replace('{template_id}', this.template.id)}`;

    const resp: any = await this.request(
      {
        method: HttpMethod.POST,
        url,
        json: body,
        timeout: 60000, // 60 second timeout for create operations
      } as RequestConfig,
      PromptResponseHandler,
    );

    // The backend typically returns { result: [ { templateVersion: 'vX', ... } ] }
    if (resp && typeof resp === 'object' && resp.result && Array.isArray(resp.result) && resp.result.length > 0) {
      const newVersion = resp.result[0]?.template_version;
      if (newVersion && this.template) {
        this.template.version = newVersion;
      }
    }
  }

  /* ------------------------------------------------------------------
   * Version-history helpers (parity with Python SDK)
   * ------------------------------------------------------------------ */

  /** Fetch raw version history (array of objects) */
  private async _fetchTemplateVersionHistory(): Promise<any[]> {
    if (!this.template || !this.template.id) {
      throw new SDKException('Template must be created before fetching history.');
    }
    // The history is paginated; read every page so no version is missed.
    const all: any[] = [];
    for (let page = 1; page <= 1000; page += 1) {
      const res = (await this.request(
        {
          method: HttpMethod.GET,
          url: `${this.baseUrl}/${Routes.get_template_version_history}`,
          params: { template_id: this.template.id, page },
          timeout: 60000, // 60 second timeout for history operations
        } as RequestConfig,
      )) as AxiosResponse;
      const data = (res.data ?? res) as any;
      all.push(...(data.results ?? []));
      if (!data.next) break;
    }
    return all;
  }

  /** Public: list full version history */
  public async listTemplateVersions(): Promise<any[]> {
    return this._fetchTemplateVersionHistory();
  }

  /** Internal draft-status helper */
  private async _currentVersionIsDraft(): Promise<boolean> {
    if (!this.template?.id || !this.template.version) {
      throw new SDKException('Template must be created before fetching history.');
    }
    // One filtered lookup (server-side `template_version`), not a walk of the whole history.
    const entry = await findVersionEntry(
      (config) => this.request(config) as Promise<any>,
      this.baseUrl,
      String(this.template.id),
      String(this.template.version),
      60000, // same 60 second timeout the history read always had; the client default is far shorter
    );
    return entry?.is_draft === true;
  }

  /** Apply selected fields from another PromptTemplate to current */
  private _applyTemplateUpdates(tpl: PromptTemplate): void {
    if (!this.template) return;
    const mutable: (keyof PromptTemplate)[] = [
      'messages',
      'description',
      'variable_names',
      'model_configuration',
      'evaluation_configs',
      'placeholders',
    ];
    for (const field of mutable) {
      const val = (tpl as any)[field];
      if (val !== undefined) (this.template as any)[field] = val;
    }
  }

  /** Save current draft state to backend */
  public async saveCurrentDraft(): Promise<boolean> {
    if (!this.template || !this.template.id) {
      throw new SDKException('Template must be created before it can be updated.');
    }
    if (!(await this._currentVersionIsDraft())) {
      throw new SDKException('Current version is already committed; create a new draft version first.');
    }

    const { messages, placeholders } = this._prepareMessagesAndPlaceholders();
    const modelCfg = {
      model: this.template.model_configuration?.model_name ?? 'gpt-4o-mini',
      temperature: this.template.model_configuration?.temperature,
      max_tokens: this.template.model_configuration?.max_tokens,
      top_p: this.template.model_configuration?.top_p,
      frequency_penalty: this.template.model_configuration?.frequency_penalty,
      presence_penalty: this.template.model_configuration?.presence_penalty,
    };

    const body = {
      is_run: 'draft',
      is_sdk: true,
      version: this.template.version,
      prompt_config: [
        {
          messages,
          configuration: modelCfg,
          placeholders: Object.keys(placeholders),
        },
      ],
      variable_names: this.template.variable_names,
      evaluation_configs: this.template.evaluation_configs ?? [],
      placeholders: placeholders,
    };

    await this.request(
      {
        method: HttpMethod.POST,
        url: `${this.baseUrl}/${Routes.run_template.replace('{template_id}', this.template.id)}`,
        json: body,
        timeout: 60000, // 60 second timeout for save operations
      } as RequestConfig,
      SimpleJsonResponseHandler,
    );

    return true;
  }

  /** Commit current draft version */
  public async commitCurrentVersion(message = '', set_default = false, label: string | undefined = undefined): Promise<boolean> {
    if (!this.template || !this.template.id || !this.template.version) {
      throw new SDKException('Template and version must be set before commit.');
    }

    const body = {
      version_name: this.template.version,
      message,
      set_default,
      is_draft: false,
    };

    await this.request(
      {
        method: HttpMethod.POST,
        url: `${this.baseUrl}/${Routes.commit_template.replace('{template_id}', this.template.id)}`,
        json: body,
        timeout: 60000, // 60 second timeout for commit operations
      } as RequestConfig,
      SimpleJsonResponseHandler,
    );

    // If a label was queued during draft, assign it now post-commit
    const labelToAssign = label || this._pendingLabel;
    let labelFailure: PromptLabelAssignmentFailed | undefined;
    if (labelToAssign && this.template?.id && this.template.version) {
      try {
        await this.labels().assign(labelToAssign);
      } catch (err: any) {
        // eslint-disable-next-line no-console
        console.error(`Failed to assign label '${labelToAssign}' after commit: ${err.message}`);
        labelFailure = new PromptLabelAssignmentFailed(labelToAssign, this.template.version, err);
      } finally {
        this._pendingLabel = undefined;
      }
    }

    // The commit went through; do not report plain success while the label is missing.
    if (labelFailure) throw labelFailure;
    return true;
  }

  /** Commit current draft if needed then open a new draft version */
  public async createNewVersion({
    template,
    commit_message = 'Auto-commit via SDK',
    set_default = false,
  }: {
    template?: PromptTemplate;
    commit_message?: string;
    set_default?: boolean;
  } = {}): Promise<Prompt> {
    if (!this.template) throw new SDKException('Client.template must be set');

    if (template) this._applyTemplateUpdates(template);

    let labelFailure: PromptLabelAssignmentFailed | undefined;
    if (await this._currentVersionIsDraft()) {
      try {
        await this.commitCurrentVersion(commit_message, set_default);
      } catch (err) {
        // The commit went through; keep going so the next draft is still opened.
        if (!(err instanceof PromptLabelAssignmentFailed)) throw err;
        labelFailure = err;
      }
    }

    try {
      await this._createNewDraft();
    } catch (draftError) {
      if (!labelFailure) throw draftError;
      // Keep the label failure visible: raise it with the draft error attached.
      throw new PromptLabelAssignmentFailed(
        labelFailure.label,
        labelFailure.version,
        labelFailure.cause,
        false,
        draftError as Error,
      );
    }
    if (labelFailure) {
      throw new PromptLabelAssignmentFailed(labelFailure.label, labelFailure.version, labelFailure.cause, true);
    }
    return this;
  }

  /** Accessor: label service for instance operations */
  public labels(): PromptLabels {
    return new PromptLabels(this as any);
  }

  /* ------------------------------------------------------------------
   * Deprecated execution method
   * ------------------------------------------------------------------ */

  /**
   * Execution support removed – this SDK variant focuses solely on template management.
   */
  // eslint-disable-next-line @typescript-eslint/no-unused-vars


  /**
   * Delete the current template.
   */
  async delete(): Promise<boolean> {
    if (!this.template || !this.template.id) {
      throw new SDKException('Template ID missing; cannot delete.');
    }

    await this.request(
      {
        method: HttpMethod.DELETE,
        url: `${this.baseUrl}/${Routes.delete_template.replace('{template_id}', this.template.id)}`,
        timeout: 60000, // 60 second timeout for delete operations
      } as RequestConfig,
    );

    // Clear local ref
    this.template = undefined;
    return true;
  }

  // Helper to transform messages into backend format (adds variable_names if missing for user role)
  private _prepareMessages(): any[] {
    if (!this.template) return [];
    const varNames = Object.keys(this.template.variable_names ?? {});

    const messages: any[] = [];
    
    // Check if there's a system message in the template messages
    const hasSystemMessage = (this.template.messages || []).some(
      (msg: any) => msg.role === 'system'
    );
    
    // Add a default empty system prompt if none exists
    if (!hasSystemMessage) {
      messages.push({
        role: 'system',
        content: [{ type: 'text', text: '' }]
      });
    }

    // Process existing messages
    const processedMessages = this.template.messages.map((msg) => {
      const obj: any = { ...msg };
      if (typeof obj.content === 'string') {
        obj.content = [{ type: 'text', text: obj.content }];
      }
      if (obj.role === 'user') {
        // Ensure variable_names field exists for user messages
        if (!obj.variable_names || obj.variable_names.length === 0) {
          obj.variable_names = varNames;
        }
      }
      return obj;
    });
    
    return [...messages, ...processedMessages];
  }

  private _prepareMessagesAndPlaceholders(): { messages: any[]; placeholders: Record<string, any[]> } {
    if (!this.template) return { messages: [], placeholders: {} };
    const varNames = Object.keys(this.template.variable_names ?? {});
    const messages: any[] = [];
    const placeholders: Record<string, any[]> = {};

    // Ensure a system message exists
    const hasSystemMessage = (this.template.messages || []).some((m: any) => m.role === 'system');
    if (!hasSystemMessage) {
      messages.push({ role: 'system', content: [{ type: 'text', text: '' }] });
    }

    for (const msg of this.template.messages) {
      const obj: any = { ...msg };

      // Placeholder entries get moved to placeholders map
      if (obj.type === 'placeholder') {
        const name = obj.name;
        if (name) placeholders[name] = placeholders[name] ?? [];
        continue;
      }

      if (typeof obj.content === 'string') {
        obj.content = [{ type: 'text', text: obj.content }];
      }
      if (obj.role === 'user') {
        if (!obj.variable_names || obj.variable_names.length === 0) {
          obj.variable_names = varNames;
        }
      }
      messages.push(obj);
    }

    return { messages, placeholders };
  }

  /** Compile the template messages with provided variables.
   * Replaces {{var}} occurrences in string contents; preserves structured contents.
   */
  public compile(variables: Variables = {}): Array<{ role: string; content: string | any[] }> {
    if (!this.template || !this.template.messages) {
      throw new SDKException('Template must be loaded before compilation.');
    }

    const substitute = (text: string): string =>
      text.replace(/\{\{\s*(\w+)\s*\}\}/g, (_m, name: string) =>
        Object.prototype.hasOwnProperty.call(variables, name) ? String((variables as any)[name]) : `{{${name}}}`,
      );

    const isPlainTextBlock = (part: any): boolean => {
      if (!part || typeof part !== 'object' || Array.isArray(part)) return false;
      if (part.type !== 'text' || typeof part.text !== 'string') return false;
      return Object.keys(part).every((k) => k === 'type' || k === 'text');
    };

    const normalizeContent = (content: any): string | any[] => {
      if (content === null || content === undefined) {
        return '';
      }
      if (typeof content === 'string') {
        return substitute(content);
      }
      if (Array.isArray(content)) {
        if (content.length === 0) {
          return '';
        }
        if (content.every(isPlainTextBlock)) {
          return content.map((part: any) => substitute(part.text)).join('');
        }
        return content.map((part: any) => {
          if (part && typeof part === 'object' && !Array.isArray(part) && typeof part.text === 'string') {
            return { ...part, text: substitute(part.text) };
          }
          if (typeof part === 'string') {
            return substitute(part);
          }
          return part;
        });
      }
      return substitute(String(content));
    };

    const isEmptySystemMessage = (role: string, content: string | any[]): boolean => {
      if (role !== 'system') return false;
      if (typeof content === 'string') return content.trim() === '';
      if (Array.isArray(content)) {
        return content.length === 0 || (content.every(isPlainTextBlock) && content.every((part: any) => part.text.trim() === ''));
      }
      return false;
    };

    const compiled: Array<{ role: string; content: string | any[] }> = [];
    for (const msg of this.template.messages) {
      // Placeholder message support: { type: 'placeholder', name: 'messagesVar' }
      if ((msg as any).type === 'placeholder') {
        const ph = msg as any;
        const arr = (variables as any)?.[ph.name];
        if (Array.isArray(arr)) {
          for (const it of arr) {
            const r = it.role;
            const normalized = normalizeContent(it.content);
            if (isEmptySystemMessage(r, normalized)) continue;
            compiled.push({ role: r, content: normalized });
          }
          continue;
        }
        // if not provided, keep placeholder as-is
        compiled.push({ role: 'placeholder', content: [{ type: 'text', text: ph.name }] });
        continue;
      }

      const role: string = (msg as any).role;
      const normalized = normalizeContent((msg as any).content);
      if (isEmptySystemMessage(role, normalized)) {
        continue;
      }
      compiled.push({ role, content: normalized });
    }
    return compiled;
  }
}

export default { Prompt };
