import type { AxiosResponse } from 'axios';
import type { Prompt } from './client';
import { APIKeyAuth, APIKeyAuthConfig } from '../api/auth';
import { handwrittenUserAgent } from '../api/user-agent';
import { HttpMethod, RequestConfig } from '../api/types';
import { Routes } from '../utils/routes';
import { PromptLabelNotFound, SDKException } from '../utils/errors';

/** Upper bound on pages read in one lookup, so a server whose `next` never ends cannot loop forever. */
const MAX_PAGES = 1000;

type RequestFn = (config: RequestConfig) => Promise<any>;

/**
 * Read a paginated list page by page (`page` param, following `next`) and return the first value `pick`
 * returns for a page's rows, or undefined when the pages run out.
 */
async function findInPages<T>(
  request: RequestFn,
  url: string,
  params: Record<string, any>,
  pick: (rows: any[]) => T | undefined,
  timeout?: number,
): Promise<T | undefined> {
  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const res = await request({
      method: HttpMethod.GET,
      url,
      params: { ...params, page },
      // Only set when the caller asks for one; otherwise the client's default applies.
      ...(timeout !== undefined ? { timeout } : {}),
    } as RequestConfig);
    const data = (res?.data ?? res) as any;
    const rows = Array.isArray(data) ? data : data?.results;
    if (!Array.isArray(rows)) return undefined;
    const hit = pick(rows);
    if (hit !== undefined) return hit;
    if (Array.isArray(data) || !data.next) return undefined;
  }
  return undefined;
}

function findLabelByName(request: RequestFn, baseUrl: string, name: string): Promise<Record<string, any> | undefined> {
  return findInPages(request, `${baseUrl}/${Routes.prompt_labels}`, {}, (rows) =>
    rows.find((it: any) => String(it?.name ?? '').toLowerCase() === name.toLowerCase()),
  );
}

async function findTemplateIdByName(request: RequestFn, baseUrl: string, templateName: string): Promise<string> {
  const found = await findInPages(
    request,
    `${baseUrl}/${Routes.get_template_id_by_name}`,
    { search: templateName },
    (rows) => rows.find((it: any) => it?.name === templateName && it?.id),
  );
  if (!found?.id) throw new PromptLabelNotFound('template', templateName, `No template found with name: ${templateName}`);
  return String(found.id);
}

/** Find a version's history row by name; asks the server to filter and still reads every page. */
export function findVersionEntry(
  request: RequestFn,
  baseUrl: string,
  templateId: string,
  version: string,
  timeout?: number,
): Promise<Record<string, any> | undefined> {
  return findInPages(
    request,
    `${baseUrl}/${Routes.get_template_version_history}`,
    { template_id: templateId, template_version: version },
    (rows) => rows.find((e: any) => String(e?.template_version) === version),
    timeout,
  );
}

function entryVersionId(entry: Record<string, any> | undefined): string | undefined {
  if (!entry) return undefined;
  for (const key of ['id', 'version_id', 'execution_id']) {
    if (entry[key]) return String(entry[key]);
  }
  return undefined;
}

export class PromptLabels {
  constructor(private prompt: Prompt) {}

  private get requestFn(): RequestFn {
    return (config) => this.prompt.request(config) as Promise<any>;
  }

  async list(): Promise<Record<string, any>> {
    const res = (await this.prompt.request({
      method: HttpMethod.GET,
      url: `${this.prompt.baseUrl}/${Routes.prompt_labels}`,
    } as RequestConfig)) as AxiosResponse;
    return (res.data ?? res) as any;
  }

  async getByName(name: string): Promise<Record<string, any> | undefined> {
    return findLabelByName(this.requestFn, this.prompt.baseUrl, name);
  }

  async create(name: string): Promise<Record<string, any>> {
    const res = (await this.prompt.request({
      method: HttpMethod.POST,
      url: `${this.prompt.baseUrl}/${Routes.prompt_labels}`,
      json: { name, type: 'custom' },
    } as RequestConfig)) as AxiosResponse;
    return (res.data ?? res) as any;
  }

  async assign(name: string, version?: string): Promise<Record<string, any>> {
    // Prevent assignment to drafts
    if (!version && (await (this.prompt as any)._currentVersionIsDraft?.())) {
      (this.prompt as any)._pendingLabels.add(name);
      return { detail: 'Label will be assigned after commit', queued: true } as any;
    }
    if (version && version === this.prompt.template?.version && (await (this.prompt as any)._currentVersionIsDraft?.())) {
      (this.prompt as any)._pendingLabels.add(name);
      return { detail: 'Label will be assigned after commit', queued: true } as any;
    }

    const labelObj = await this.getByName(name);
    if (!labelObj?.id) {
      throw new PromptLabelNotFound('label', name, `Label '${name}' not found. Create it first, then assign.`);
    }
    const tplId = this.prompt.template?.id;
    const ver = version ?? this.prompt.template?.version;
    if (!tplId || !ver) throw new SDKException('template_id and version are required');
    const res = (await this.prompt.request({
      method: HttpMethod.POST,
      url: `${this.prompt.baseUrl}/${Routes.prompt_label_assign_by_id
        .replace('{template_id}', tplId)
        .replace('{label_id}', String(labelObj.id))}`,
      json: { version: ver },
    } as RequestConfig)) as AxiosResponse;
    return (res.data ?? res) as any;
  }

  async remove(name: string, version?: string): Promise<Record<string, any>> {
    if (!this.prompt.template?.id) throw new SDKException('Template must be loaded');
    const ver = version ?? this.prompt.template?.version;
    if (!ver) throw new SDKException('Version must be specified or available on the client');
    return this.removeFromVersion(name, ver);
  }

  async removeFromCurrentVersion(name: string): Promise<Record<string, any>> {
    if (!this.prompt.template?.id || !this.prompt.template.version) {
      throw new SDKException('Template and current version must be loaded');
    }
    return this.removeFromVersion(name, this.prompt.template.version);
  }

  private async removeFromVersion(name: string, version: string): Promise<Record<string, any>> {
    const versionId = await this._getVersionIdByName(version);
    if (!versionId) {
      throw new PromptLabelNotFound('version', version, `Could not resolve version_id for version '${version}'`);
    }
    const item = await this.getByName(name);
    if (!item?.id) throw new PromptLabelNotFound('label', name, `Label '${name}' not found`);
    const res = (await this.prompt.request({
      method: HttpMethod.POST,
      url: `${this.prompt.baseUrl}/${Routes.prompt_label_remove}`,
      json: { label_id: String(item.id), version_id: versionId },
    } as RequestConfig)) as AxiosResponse;
    return (res.data ?? res) as any;
  }

  private async _getVersionIdByName(versionName: string): Promise<string | undefined> {
    const templateId = this.prompt.template?.id;
    if (!templateId) throw new SDKException('Template must be loaded');
    const entry = await findVersionEntry(this.requestFn, this.prompt.baseUrl, String(templateId), versionName);
    return entryVersionId(entry);
  }
}

export async function setDefaultVersion(
  templateName: string,
  version: string,
  options: APIKeyAuthConfig = {},
): Promise<Record<string, any>> {
  const client = new APIKeyAuth({ ...options, userAgent: options.userAgent ?? handwrittenUserAgent() });
  try {
    const res = (await client.request({
      method: HttpMethod.POST,
      url: `${client.baseUrl}/${Routes.prompt_label_set_default}`,
      json: { template_name: templateName, version },
    } as RequestConfig)) as AxiosResponse;
    return (res.data ?? res) as any;
  } finally {
    await client.close();
  }
}

export async function getTemplateLabels(
  {
    template_name,
    template_id,
    ...options
  }: APIKeyAuthConfig & { template_name?: string; template_id?: string } = {},
): Promise<Record<string, any>> {
  if (!template_name && !template_id) throw new SDKException('template_name or template_id is required');
  const client = new APIKeyAuth({ ...options, userAgent: options.userAgent ?? handwrittenUserAgent() });
  try {
    const params: Record<string, any> = template_name ? { template_name } : { template_id };
    const res = (await client.request({
      method: HttpMethod.GET,
      url: `${client.baseUrl}/${Routes.prompt_label_template_labels}`,
      params,
    } as RequestConfig)) as AxiosResponse;
    return (res.data ?? res) as any;
  } finally {
    await client.close();
  }
}

export async function assignLabelToTemplateVersion(
  templateName: string,
  version: string,
  label: string,
  options: APIKeyAuthConfig = {},
): Promise<Record<string, any>> {
  const client = new APIKeyAuth({ ...options, userAgent: options.userAgent ?? handwrittenUserAgent() });
  try {
    const request: RequestFn = (config) => client.request(config) as Promise<any>;

    // Resolve template_id by exact name, reading every page of the search
    const templateId = await findTemplateIdByName(request, client.baseUrl, templateName);

    // Verify version exists and is not draft
    const entry = await findVersionEntry(request, client.baseUrl, templateId, version);
    if (!entry) {
      throw new PromptLabelNotFound('version', version, `No version '${version}' found for template '${templateName}'`);
    }
    if (entry.is_draft === true) throw new SDKException('Cannot assign label to a draft version. Commit first.');

    // Resolve label id by name across every page
    const labelObj = await findLabelByName(request, client.baseUrl, label);
    if (!labelObj?.id) {
      throw new PromptLabelNotFound('label', label, `Label '${label}' not found. Create it first, then assign.`);
    }

    // Assign
    const res = (await client.request({
      method: HttpMethod.POST,
      url: `${client.baseUrl}/${Routes.prompt_label_assign_by_id
        .replace('{template_id}', templateId)
        .replace('{label_id}', String(labelObj.id))}`,
      json: { version },
    } as RequestConfig)) as AxiosResponse;
    return (res.data ?? res) as any;
  } finally {
    await client.close();
  }
}

export async function removeLabelFromTemplateVersion(
  templateName: string,
  version: string,
  label: string,
  options: APIKeyAuthConfig = {},
): Promise<Record<string, any>> {
  const client = new APIKeyAuth({ ...options, userAgent: options.userAgent ?? handwrittenUserAgent() });
  try {
    const request: RequestFn = (config) => client.request(config) as Promise<any>;

    // Resolve template_id by exact name, reading every page of the search
    const templateId = await findTemplateIdByName(request, client.baseUrl, templateName);

    // Resolve version_id via history
    const versionId = entryVersionId(await findVersionEntry(request, client.baseUrl, templateId, version));
    if (!versionId) {
      throw new PromptLabelNotFound('version', version, `No version '${version}' found for template '${templateName}'`);
    }

    // Resolve label id by name across every page
    const labelObj = await findLabelByName(request, client.baseUrl, label);
    if (!labelObj?.id) throw new PromptLabelNotFound('label', label, `Label '${label}' not found`);

    // Remove
    const res = (await client.request({
      method: HttpMethod.POST,
      url: `${client.baseUrl}/${Routes.prompt_label_remove}`,
      json: { label_id: String(labelObj.id), version_id: versionId },
    } as RequestConfig)) as AxiosResponse;
    return (res.data ?? res) as any;
  } finally {
    await client.close();
  }
}


