import { AxiosResponse } from 'axios';
import {
  APIKeyAuth,
  APIKeyAuthConfig,
  ResponseHandler,
  authError,
  responseReason,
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
import { asList } from '../utils/lists';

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

/** Serialize the configuration consistently for every prompt persistence endpoint. */
function serializeModelConfig(config?: ModelConfig) {
  return {
    model: config?.model_name ?? 'gpt-4o-mini',
    temperature: config?.temperature,
    max_tokens: config?.max_tokens,
    top_p: config?.top_p,
    frequency_penalty: config?.frequency_penalty,
    presence_penalty: config?.presence_penalty,
    ...(config?.response_format !== undefined ? { response_format: config.response_format } : {}),
    ...(config?.tool_choice !== undefined ? { tool_choice: config.tool_choice } : {}),
    ...(config?.tools !== undefined ? { tools: config.tools } : {}),
  };
}

/**
 * Simple JSON handler – returns parsed JSON on success, handles common auth/not-found errors.
 */
class SimpleJsonResponseHandler extends ResponseHandler<Record<string, any>, Record<string, any>> {
  public static _parseSuccess(response: AxiosResponse): Record<string, any> {
    return response.data;
  }

  public static _handleError(response: AxiosResponse): never {
    if (response.status === 401 || response.status === 403) {
      throw authError(response);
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
      tools: cfgSrc.tools,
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

    const template = new PromptTemplate({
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
    if (data.is_draft === true) draftTemplates.add(template);
    return template;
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
      const template = this._toPromptTemplate(body);
      // 0.4.0 gave the whole answer: its fields can still be read, and are not listed.
      const answer: Record<string, any> = !wrapped ? {} : template.status ? { result: body } : { result: body, status: data.status };
      for (const [name, value] of Object.entries(answer)) {
        Object.defineProperty(template, name, { value, enumerable: false, configurable: true, writable: true });
      }
      return template;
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
      throw authError(response);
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

      throw new SDKException(
        responseReason(response, ['result', 'message', 'error']) || 'Bad request – please verify request body.',
      );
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

/**
 * A single candidate selector in a prompt lookup or fallback chain.
 *
 * Precedence within a selector:
 * 1. `default: true` fetches the server's default version endpoint (`get_template_by_name`).
 * 2. Otherwise `version` and `label` (or `environment` mapped to `label` when `label` is omitted)
 *    are queried on `prompt_label_get_by_name` (`version` > `label` > `environment`).
 */
export interface PromptFallbackSelector {
  /** Specific version to fetch (highest precedence within a selector). */
  version?: string;
  /** Label to fetch (takes precedence over `environment`). */
  label?: string;
  /** Environment selector (mapped to `label` when `label` is not set). */
  environment?: string;
  /** Fetch the server's default version endpoint (`get_template_by_name`). */
  default?: boolean;
}

/** Options accepted by `Prompt.open()` and `Prompt.getTemplateByName()` for lookup & fallback chains. */
export interface PromptOpenOptions {
  /** Primary label of the version to fetch. */
  label?: string;
  /** Primary version to fetch. */
  version?: string;
  /** Primary environment selector (mapped to `label` when `label` is not set). */
  environment?: string;
  /** Single fallback selector to try if the primary selector is missing or unauthorized. */
  fallbackSelector?: PromptFallbackSelector;
  /** Ordered fallback chain evaluated strictly in order after the primary selector fails. */
  fallbackChain?: ReadonlyArray<PromptFallbackSelector>;
  /** With neither a version nor a label (or at the end of a chain): let the server choose a version when prior
   * candidates are missing, with a warning, instead of raising `TemplateNotFound`. Default: true, but false with a
   * `fallbackSelector` or a `fallbackChain`. */
  allowDefaultFallback?: boolean;
}

/** Templates that the server answered with from an uncommitted version. */
const draftTemplates = new WeakSet<PromptTemplate>();
const defaultVersionWarned = new Set<string>();

/**
 * Whether a lookup that names no version or label may use the server's choice when none is labelled 'production'. The
 * caller's own word counts. Without one it may, unless the caller gave a chain, which says what to try.
 */
function mayUseDefaultVersion(allowDefaultFallback: boolean | undefined, hasChain: boolean): boolean {
  return allowDefaultFallback ?? !hasChain;
}

/** Takes the version the server chose for a caller who named none, with one warning per prompt name. */
function acceptDefaultVersion(name: string, template: PromptTemplate): PromptTemplate {
  if (!defaultVersionWarned.has(name)) {
    defaultVersionWarned.add(name);
    // eslint-disable-next-line no-console
    console.warn(
      `[futureagi] No version of prompt '${name}' is labelled '${PRODUCTION_LABEL}', so version '${template.version}' is used.` +
        (draftTemplates.has(template)
          ? ' This is an uncommitted draft and can change at any time; commit it before you label it.'
          : '') +
        ` To choose one, label it with Prompt.assignLabelToTemplateVersion(name, version, '${PRODUCTION_LABEL}'), or ask for one ` +
        'with the version or label option.',
    );
  }
  return template;
}

/** The options of a lookup by name. */
type TemplateLookupOptions = PromptOpenOptions;

interface NormalizedSelector {
  version?: string;
  label?: string;
  useDefault: boolean;
  describe: string;
  key: string;
}

function normalizeSelector(selector: PromptFallbackSelector): NormalizedSelector {
  const version = selector.version?.trim() || undefined;
  const label = selector.label?.trim() || selector.environment?.trim() || undefined;
  const useDefault = Boolean(selector.default);
  if (useDefault) {
    return { useDefault: true, describe: 'default', key: 'default' };
  }
  if (!version && !label) {
    throw new SDKException(
      'Each prompt fallback selector must specify at least one of version, label, environment, or default: true.',
    );
  }
  const parts: string[] = [];
  if (version) parts.push(`version=${version}`);
  if (label) parts.push(`label=${label}`);
  return {
    version,
    label,
    useDefault: false,
    describe: parts.join(','),
    key: `v:${version ?? ''}|l:${label ?? ''}`,
  };
}

function buildSelectorChain(options: TemplateLookupOptions): {
  selectors: NormalizedSelector[];
  hasCustomChain: boolean;
} {
  const fallbackChain = asList(options.fallbackChain || []);
  const hasExplicitChain = Boolean(options.fallbackSelector) || fallbackChain.length > 0;
  const primaryLabel = options.label?.trim() || options.environment?.trim() || undefined;
  const primaryVersion = options.version?.trim() || undefined;

  const rawList: PromptFallbackSelector[] = [];
  if (primaryVersion || primaryLabel) {
    rawList.push({ version: primaryVersion, label: primaryLabel });
  } else {
    rawList.push({ label: PRODUCTION_LABEL });
  }
  if (options.fallbackSelector) {
    rawList.push(options.fallbackSelector);
  }
  rawList.push(...fallbackChain);
  if (options.allowDefaultFallback) {
    rawList.push({ default: true });
  }

  const deduped: NormalizedSelector[] = [];
  const seen = new Set<string>();
  for (const item of rawList) {
    const norm = normalizeSelector(item);
    if (!seen.has(norm.key)) {
      seen.add(norm.key);
      deduped.push(norm);
    }
  }
  return { selectors: deduped, hasCustomChain: hasExplicitChain };
}

/**
 * The lookup of `getTemplateByName` and `Prompt.open`, sent with `client` (its keys, base URL and options).
 *
 * Precedence:
 * 1. Explicit primary selector (`version` > `label` > `environment`), or `label: 'production'` when none is set.
 * 2. Caller-provided `fallbackSelector` and ordered `fallbackChain` candidates.
 * 3. Server default endpoint (`get_template_by_name`) when `mayUseDefaultVersion` says so.
 *
 * Without a custom chain, the server's error for a version or label that the caller named and that is missing, and any
 * auth denial or server error, is raised immediately. With a custom chain, missing or unauthorized candidates advance
 * to the next selector and fail with an actionable error summarizing the exhausted chain if none succeed.
 */
async function lookupTemplateByName(
  client: APIKeyAuth,
  name: string,
  options: TemplateLookupOptions = {},
): Promise<PromptTemplate> {
  const { label, version, environment } = options;
  const get = async (route: string, params: Record<string, any>): Promise<PromptTemplate> =>
    (await client.request(
      {
        method: HttpMethod.GET,
        url: `${client.baseUrl}/${route}`,
        params,
      } as RequestConfig,
      PromptResponseHandler,
    )) as PromptTemplate;

  const { selectors, hasCustomChain } = buildSelectorChain(options);

  // Fast backward-compatible path when no custom fallback selector/chain was supplied.
  if (!hasCustomChain) {
    const resolvedLabel = label?.trim() || environment?.trim() || undefined;
    const resolvedVersion = version?.trim() || undefined;
    if (resolvedVersion || resolvedLabel) {
      const params: Record<string, any> = { name };
      if (resolvedVersion) params.version = resolvedVersion;
      if (resolvedLabel) params.label = resolvedLabel;
      return get(Routes.prompt_label_get_by_name, params);
    }

    try {
      return await get(Routes.prompt_label_get_by_name, { name, label: PRODUCTION_LABEL });
    } catch (err) {
      if (!templateMissing(err)) {
        throw err;
      }
      if (!mayUseDefaultVersion(options.allowDefaultFallback, hasCustomChain)) {
        throw new TemplateNotFound(
          name,
          `Prompt template '${name}' has no version with the '${PRODUCTION_LABEL}' label, or does not exist. Pass a ` +
            `version or a label, a fallbackChain, a fallback template, or allowDefaultFallback: true to use its default version.`,
          err instanceof Error ? err : undefined,
        );
      }
    }

    try {
      return acceptDefaultVersion(name, await get(Routes.get_template_by_name, { name }));
    } catch (err) {
      // The server's answer does not name the template.
      throw err instanceof TemplateNotFound ? new TemplateNotFound(name, undefined, err) : err;
    }
  }

  const attempts: string[] = [];
  let sawAuthError: InvalidAuthError | undefined;
  let lastError: unknown;

  for (let idx = 0; idx < selectors.length; idx += 1) {
    const candidate = selectors[idx]!;
    try {
      const result = candidate.useDefault
        ? await get(Routes.get_template_by_name, { name })
        : await get(Routes.prompt_label_get_by_name, {
            name,
            ...(candidate.version ? { version: candidate.version } : {}),
            ...(candidate.label ? { label: candidate.label } : {}),
          });
      if (idx > 0) {
        // eslint-disable-next-line no-console
        console.warn(
          `[futureagi] Prompt template '${name}' resolved via fallback selector '${candidate.describe}' ` +
            `after prior candidates failed (${attempts.join('; ')}).`,
        );
      }
      return result;
    } catch (err) {
      if (err instanceof InvalidAuthError) {
        sawAuthError = err;
        lastError = err;
        attempts.push(`${candidate.describe}: unauthorized`);
        continue;
      }
      if (templateMissing(err)) {
        lastError = err;
        attempts.push(`${candidate.describe}: not found`);
        continue;
      }
      throw err;
    }
  }

  const summary = `Tried selectors [${attempts.join('; ')}] for prompt template '${name}'.`;
  if (sawAuthError) {
    throw new InvalidAuthError(
      `Unauthorized while resolving prompt template '${name}' across configured fallback chain. ${summary} ` +
        `The last refusal was: ${sawAuthError.message.replace(/[.\s]+$/, '')}. ` +
        'Verify API credentials/permissions or adjust fallbackChain selectors.',
      sawAuthError,
    );
  }
  throw new TemplateNotFound(
    name,
    `Prompt template '${name}' could not be resolved across configured fallback chain. ${summary} ` +
      'Pass a valid version/label/environment, extend fallbackChain, or supply a fallback PromptTemplate.',
    lastError instanceof Error ? lastError : undefined,
  );
}

/**
 * Main Prompt client – allows programmatic CRUD and execution of prompt templates.
 */
export class Prompt extends APIKeyAuth {
  public template?: PromptTemplate;
  private _pendingLabels = new Set<string>();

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
   * With a version or a label, that version is fetched, and an `SDKException` is raised when it does not exist. With
   * neither, the version with the 'production' label is fetched. When no version has that label, the server chooses: the
   * default version, else the newest committed one, else the newest draft. One warning per prompt name then says which
   * version is used, and whether it is an uncommitted draft. `allowDefaultFallback: false` raises `TemplateNotFound`
   * instead. With `fallbackSelector` or `fallbackChain` the server chooses only with `allowDefaultFallback: true`.
   *
   * `fallback` is a template to use when the server answers that the template, or the version or label asked for, does
   * not exist, and has no version to choose either. It is then returned as given,
   * with a warning, and nothing is fetched for it. Any other failure (a denial, another bad request, a server error, no
   * answer) is raised as it is, with or without these options.
   */
  public static async getTemplateByName(
    name: string,
    {
      label,
      version,
      environment,
      fallbackSelector,
      fallbackChain,
      fallback,
      allowDefaultFallback,
      ...options
    }: APIKeyAuthConfig &
      PromptOpenOptions & {
        fallback?: PromptTemplate;
      } = {},
  ): Promise<PromptTemplate> {
    const client = new APIKeyAuth({ ...options, userAgent: options.userAgent ?? handwrittenUserAgent() });
    try {
      return await lookupTemplateByName(client, name, {
        label,
        version,
        environment,
        fallbackSelector,
        fallbackChain,
        allowDefaultFallback,
      });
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
  async open(options: PromptOpenOptions = {}): Promise<Prompt> {
    if (!this.template) {
      throw new SDKException('template must be set');
    }

    // If template already has an ID it's already created – just return the client.
    if (this.template.id) {
      return this;
    }
    if (options.fallbackChain) {
      options = { ...options, fallbackChain: asList(options.fallbackChain) };
    }

    // Look the name up first. Only a definite "not found" lets the create go ahead. A name the server holds more than
    // once is reported as already existing. Any other answer to the lookup (a denial, a refused plain-http request, a
    // transport failure, a server error) is raised as it is and nothing is created.
    const name = this.template.name;
    if (name) {
      try {
        // Sent with this instance, so its options (allowInsecureHttp, timeout, ...) apply to the lookup. A template
        // without a 'production' label is adopted at the version the server chooses.
        const remote = await lookupTemplateByName(this, name, options);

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
          configuration: serializeModelConfig(this.template.model_configuration),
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

    const modelConfig = serializeModelConfig(this.template.model_configuration);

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
    const modelCfg = serializeModelConfig(this.template.model_configuration);

    const body = {
      is_run: false,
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

    // Assign the labels queued during the draft, and the one given here, now that there is a committed version
    const labelsToAssign = new Set(this._pendingLabels);
    if (label) labelsToAssign.add(label);
    this._pendingLabels.clear();
    const failures: Array<{ label: string; cause: Error }> = [];
    for (const labelToAssign of labelsToAssign) {
      try {
        await this.labels().assign(labelToAssign);
      } catch (err: any) {
        // eslint-disable-next-line no-console
        console.error(`Failed to assign label '${labelToAssign}' after commit: ${err.message}`);
        failures.push({ label: labelToAssign, cause: err });
      }
    }

    // The commit went through; do not report plain success while a label is missing.
    if (failures.length > 0) {
      const [first, ...others] = failures;
      throw new PromptLabelAssignmentFailed(
        first.label,
        this.template.version,
        first.cause,
        false,
        undefined,
        others.map((failure) => failure.label),
      );
    }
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
        labelFailure.labels.slice(1),
      );
    }
    if (labelFailure) {
      throw new PromptLabelAssignmentFailed(
        labelFailure.label,
        labelFailure.version,
        labelFailure.cause,
        true,
        undefined,
        labelFailure.labels.slice(1),
      );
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
   * Replaces {{var}} occurrences in string contents; preserves structured contents. A prompt read from the platform has
   * a system message, which can be empty, and holds text as `[{ type: 'text', text }]`. With `plainText: true` an empty
   * system message is left out, and a message of text parts only has one string as its content.
   */
  public compile(
    variables: Variables = {},
    { plainText = false }: { plainText?: boolean } = {},
  ): Array<{ role: string; content: string | any[] }> {
    if (!this.template || !this.template.messages) {
      throw new SDKException('Template must be loaded before compilation.');
    }

    const substitute = (text: string): string =>
      text.replace(/\{\{([^{}]+)\}\}/g, (written, inner: string) => {
        const name = inner.trim();
        if (Object.prototype.hasOwnProperty.call(variables, name)) return String((variables as any)[name]);
        // The name of a variable without a value has no blanks around it, so that a later step finds `{{name}}`.
        return /^\w+$/.test(name) ? `{{${name}}}` : written;
      });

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
        if (plainText && content.every(isPlainTextBlock)) {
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

    const isLeftOut = (role: string, content: string | any[]): boolean =>
      plainText && role === 'system' && typeof content === 'string' && content.trim() === '';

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
            if (isLeftOut(r, normalized)) continue;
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
      if (isLeftOut(role, normalized)) {
        continue;
      }
      compiled.push({ role, content: normalized });
    }
    return compiled;
  }
}

export default { Prompt };
