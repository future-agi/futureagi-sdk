// Name-based prompt label operations must read every page of the lists they search.
//
// The server is a stand-in for HttpClient.prototype.request: paginated 10 rows per page with a `next` link, and it
// ignores the `template_version` filter on purpose so the tests hold for an unfiltered history too.

/* eslint-disable @typescript-eslint/no-explicit-any */
import { HttpClient } from "../api/auth";
import { Prompt } from "../prompt/client";
import { assignLabelToTemplateVersion, removeLabelFromTemplateVersion } from "../prompt/labels";
import { PromptTemplate } from "../prompt/types";
import { PromptLabelAssignmentFailed, PromptLabelNotFound, SDKException } from "../utils/errors";

const BASE = "https://api.example.invalid";
const PAGE_SIZE = 10;
const TEMPLATE_ID = "tpl-target";
const AUTH = { fiApiKey: "key-a", fiSecretKey: "key-b", fiBaseUrl: BASE } as any;

interface Call {
  method: string;
  path: string;
  params: Record<string, any>;
  json: any;
  timeout?: number;
}

let calls: Call[];
let labels: any[];
let templates: any[];
let versions: any[];

function page(rows: any[], params: Record<string, any>) {
  const n = Number(params.page ?? 1);
  return {
    data: {
      results: rows.slice((n - 1) * PAGE_SIZE, n * PAGE_SIZE),
      next: n * PAGE_SIZE < rows.length ? `${BASE}/next?page=${n + 1}` : null,
    },
  };
}

function seed(opts: { labelNames?: string[]; decoyTemplates?: number; versionNames?: string[] }) {
  labels = (opts.labelNames ?? ["Production"]).map((name, i) => ({ id: `label-${i}`, name }));
  templates = Array.from({ length: opts.decoyTemplates ?? 0 }, (_, i) => ({ id: `decoy-${i}`, name: `Target ${i}` }));
  templates.push({ id: TEMPLATE_ID, name: "Target" });
  versions = (opts.versionNames ?? []).map((name) => ({ id: `ver-${name}`, template_version: name, is_draft: false }));
}

const twelveVersions = () => Array.from({ length: 12 }, (_, i) => `v${12 - i}`); // v1 is last, on page 2
const labelsWithTargetOnPageTwo = () => [...Array.from({ length: 12 }, (_, i) => `Label ${i}`), "Production"];

const posts = () => calls.filter((c) => c.method === "POST");

beforeEach(() => {
  calls = [];
  jest.spyOn(HttpClient.prototype, "request").mockImplementation((async (config: any) => {
    const method = String(config.method).toUpperCase();
    const path = String(config.url).slice(BASE.length + 1);
    const params = config.params ?? {};
    calls.push({ method, path, params, json: config.json, timeout: config.timeout });
    if (method === "POST") {
      // A commit turns the named draft into a committed version.
      if (path.endsWith("/commit/")) {
        for (const v of versions) if (v.template_version === config.json?.version_name) v.is_draft = false;
      }
      return { data: { ok: true } };
    }
    if (path === "model-hub/prompt-labels/") return page(labels, params);
    if (path === "model-hub/prompt-templates/") return page(templates, params);
    if (path === "model-hub/prompt-history-executions/") return page(versions, params);
    throw new Error(`unexpected request ${path}`);
  }) as any);
});

afterEach(() => {
  jest.restoreAllMocks();
});

describe("assignLabelToTemplateVersion", () => {
  it("finds the template, version and label on later pages and sends the version name", async () => {
    seed({ labelNames: labelsWithTargetOnPageTwo(), decoyTemplates: 12, versionNames: twelveVersions() });

    await assignLabelToTemplateVersion("Target", "v1", "Production", AUTH);

    expect(posts()).toHaveLength(1);
    expect(posts()[0].path).toBe(`model-hub/prompt-labels/${TEMPLATE_ID}/label-12/assign-label-by-id/`);
    expect(posts()[0].json).toEqual({ version: "v1" });
  });
});

describe("removeLabelFromTemplateVersion", () => {
  it("finds the target on later pages and sends the version id", async () => {
    seed({ labelNames: labelsWithTargetOnPageTwo(), decoyTemplates: 12, versionNames: twelveVersions() });

    await removeLabelFromTemplateVersion("Target", "v1", "Production", AUTH);

    expect(posts()).toHaveLength(1);
    expect(posts()[0].path).toBe("model-hub/prompt-labels/remove/");
    expect(posts()[0].json).toEqual({ label_id: "label-12", version_id: "ver-v1" });
  });
});

describe("a missing target", () => {
  const cases: Array<[string, string, string, string]> = [
    ["template", "Missing", "v1", "Production"],
    ["version", "Target", "v99", "Production"],
    ["label", "Target", "v1", "Nope"],
  ];

  for (const [kind, template, version, label] of cases) {
    for (const [name, operation] of [
      ["assign", assignLabelToTemplateVersion],
      ["remove", removeLabelFromTemplateVersion],
    ] as const) {
      it(`${name} raises PromptLabelNotFound for a missing ${kind} and sends no label change`, async () => {
        seed({ labelNames: labelsWithTargetOnPageTwo(), decoyTemplates: 12, versionNames: twelveVersions() });

        const error: any = await operation(template, version, label, AUTH).catch((e: unknown) => e);

        expect(error).toBeInstanceOf(PromptLabelNotFound);
        expect(error).toBeInstanceOf(SDKException);
        expect(error.kind).toBe(kind);
        expect(posts()).toHaveLength(0);
      });
    }
  }
});

function loadedPrompt(version: string): Prompt {
  const template = new PromptTemplate({ id: TEMPLATE_ID, name: "Target", version, messages: [] } as any);
  const prompt = new Prompt(template, AUTH);
  (prompt as any).template.id = TEMPLATE_ID;
  (prompt as any).template.version = version;
  return prompt;
}

describe("Prompt instance", () => {
  it("labels.remove finds the version on page two and sends its id", async () => {
    seed({ labelNames: labelsWithTargetOnPageTwo(), versionNames: twelveVersions() });
    const prompt = loadedPrompt("v12");

    await prompt.labels().remove("Production", "v1");

    expect(posts()).toHaveLength(1);
    expect(posts()[0].json).toEqual({ label_id: "label-12", version_id: "ver-v1" });
  });

  it("commitCurrentVersion with an unresolvable label rejects after committing and assigns nothing", async () => {
    seed({ labelNames: ["Production"], versionNames: ["v1"] });
    const prompt = loadedPrompt("v1");
    jest.spyOn(console, "error").mockImplementation(() => undefined);

    const error: any = await prompt.commitCurrentVersion("msg", false, "Missing label").catch((e: unknown) => e);

    expect(error).toBeInstanceOf(PromptLabelAssignmentFailed);
    expect(error.committed).toBe(true);
    expect(error.label).toBe("Missing label");
    expect(error.cause).toBeInstanceOf(PromptLabelNotFound);
    expect(posts().map((c) => c.path)).toEqual([`model-hub/prompt-templates/${TEMPLATE_ID}/commit/`]);
  });

  it("commitCurrentVersion assigns every label queued on the draft, and the one it is given", async () => {
    seed({ labelNames: ["Production", "Staging", "Canary"], versionNames: ["v1"] });
    versions[0].is_draft = true;
    const prompt = loadedPrompt("v1");
    await prompt.labels().assign("Production");
    await prompt.labels().assign("Staging");
    expect(posts()).toHaveLength(0);

    versions[0].is_draft = false; // what the commit does on the server
    await prompt.commitCurrentVersion("msg", false, "Canary");
    expect(posts().filter((c) => c.path.includes("assign-label-by-id"))).toHaveLength(3);

    await prompt.commitCurrentVersion("again");
    expect(posts().filter((c) => c.path.includes("assign-label-by-id"))).toHaveLength(3);
  });

  it("names every label that could not be assigned", async () => {
    seed({ labelNames: ["Production"], versionNames: ["v1"] });
    versions[0].is_draft = true;
    const prompt = loadedPrompt("v1");
    for (const label of ["Missing A", "Production", "Missing B"]) (prompt as any)._pendingLabels.add(label);
    jest.spyOn(console, "error").mockImplementation(() => undefined);

    (prompt as any)._createNewDraft = async () => undefined;
    const error: any = await prompt.createNewVersion().catch((e: unknown) => e);

    expect(error.label).toBe("Missing A");
    expect(error.labels).toEqual(["Missing A", "Missing B"]);
    expect(error.message).toContain("not assigned either: 'Missing B'");
    expect(posts().filter((c) => c.path.includes("assign-label-by-id"))).toHaveLength(1);
  });

  it("createNewVersion opens the next draft even when the queued label fails, then rejects", async () => {
    seed({ labelNames: ["Production"], versionNames: ["v1"] });
    versions[0].is_draft = true;
    const prompt = loadedPrompt("v1");
    (prompt as any)._pendingLabels.add("Missing label");
    jest.spyOn(console, "error").mockImplementation(() => undefined);
    const drafts: string[] = [];
    // Stands in for the add-draft request: the next version is a new draft.
    (prompt as any)._createNewDraft = async () => {
      const next = `v${versions.length + 1}`;
      versions.push({ id: `ver-${next}`, template_version: next, is_draft: true });
      (prompt as any).template.version = next;
      drafts.push(next);
    };

    const error: any = await prompt.createNewVersion().catch((e: unknown) => e);

    // The commit went through and the next draft is open before the error is raised.
    expect(error).toBeInstanceOf(PromptLabelAssignmentFailed);
    expect(drafts).toEqual(["v2"]);
    expect(prompt.template?.version).toBe("v2");
    expect(error.label).toBe("Missing label");
    expect(error.version).toBe("v1");
    expect(error.committed).toBe(true);
    expect(error.newDraftOpen).toBe(true);
    expect(error.message).toContain("new draft is open");
    expect(error.message).toContain("labels().assign('Missing label', 'v1')");
    expect(posts().map((c) => c.path)).toEqual([`model-hub/prompt-templates/${TEMPLATE_ID}/commit/`]);

    // A second call behaves normally: it commits the open draft and opens the next one.
    await expect(prompt.createNewVersion()).resolves.toBe(prompt);
    expect(drafts).toEqual(["v2", "v3"]);
    expect(posts()).toHaveLength(2);
  });

  it("listTemplateVersions returns every page of the history", async () => {
    seed({ versionNames: twelveVersions() });
    const prompt = loadedPrompt("v12");

    const all = await prompt.listTemplateVersions();

    // All 12 versions come back, including v1, which is only on page 2.
    expect(all.map((v: any) => v.template_version)).toEqual(twelveVersions());
    const pages = calls.filter((c) => c.path === "model-hub/prompt-history-executions/").map((c) => c.params.page);
    expect(pages).toEqual([1, 2]);

    // An operation that needs the page-2 version finds it.
    await prompt.labels().remove("Production", "v1");
    expect(posts()[posts().length - 1].json.version_id).toBe("ver-v1");
  });

  it("the draft check sends one filtered history request and does not walk the history", async () => {
    seed({ versionNames: twelveVersions() });
    const prompt = loadedPrompt("v12");

    await expect((prompt as any)._currentVersionIsDraft()).resolves.toBe(false);

    const history = calls.filter((c) => c.path === "model-hub/prompt-history-executions/");
    expect(history).toHaveLength(1);
    expect(history[0].params.template_version).toBe("v12");
    expect(history[0].params.page).toBe(1);
    // The request keeps the 60 s timeout the history read had; the client default would be far shorter.
    expect(history[0].timeout).toBe(60000);
  });

  it("the draft check's history GET reaches the axios request config with timeout 60000 (milliseconds)", async () => {
    // Drop the HttpClient.request stand-in so the real request code builds the axios config, and capture the
    // config at the transport boundary: the axios instance of this client.
    jest.restoreAllMocks();
    const prompt = loadedPrompt("v12");
    const axiosRequest = jest.spyOn((prompt as any)._axiosInstance, "request").mockResolvedValue({
      status: 200,
      data: { results: [{ id: "ver-v12", template_version: "v12", is_draft: false }], next: null },
      headers: {},
      config: {},
    } as any);

    await expect((prompt as any)._currentVersionIsDraft()).resolves.toBe(false);

    expect(axiosRequest).toHaveBeenCalledTimes(1);
    const axiosConfig = axiosRequest.mock.calls[0][0] as any;
    expect(axiosConfig.url).toBe(`${BASE}/model-hub/prompt-history-executions/`);
    expect(axiosConfig.params).toEqual({ template_id: TEMPLATE_ID, template_version: "v12", page: 1 });
    // axios reads `timeout` in milliseconds: 60000 is 60 s, where the client default would be a few hundred ms.
    expect(axiosConfig.timeout).toBe(60000);
  });

  it("createNewVersion keeps the label failure visible when opening the next draft fails", async () => {
    seed({ labelNames: ["Production"], versionNames: ["v1"] });
    versions[0].is_draft = true;
    const prompt = loadedPrompt("v1");
    (prompt as any)._pendingLabels.add("Missing label");
    jest.spyOn(console, "error").mockImplementation(() => undefined);
    const boom = new Error("draft refused");
    (prompt as any)._createNewDraft = async () => {
      throw boom;
    };

    const error: any = await prompt.createNewVersion().catch((e: unknown) => e);

    // The label failure is raised (not the draft error alone) and carries the draft error.
    expect(error).toBeInstanceOf(PromptLabelAssignmentFailed);
    expect(error.newDraftOpen).toBe(false);
    expect(error.draftError).toBe(boom);
    // The label's own failure is kept as the cause.
    expect(error.cause).toBeInstanceOf(PromptLabelNotFound);
    expect(error.label).toBe("Missing label");
    expect(error.version).toBe("v1");
    expect(error.committed).toBe(true);
    expect(error.message).toContain("draft refused");
    expect(error.message).toContain("labels().assign('Missing label', 'v1')");
  });

  it("commitCurrentVersion resolves a label that is on page two", async () => {
    seed({ labelNames: labelsWithTargetOnPageTwo(), versionNames: ["v1"] });
    const prompt = loadedPrompt("v1");

    await expect(prompt.commitCurrentVersion("msg", false, "Production")).resolves.toBe(true);

    const last = posts()[posts().length - 1];
    expect(last.path).toBe(`model-hub/prompt-labels/${TEMPLATE_ID}/label-12/assign-label-by-id/`);
  });
});
