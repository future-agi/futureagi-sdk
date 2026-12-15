// Prompt.deleteTemplateByName() looks the name up by name alone, on the by-name route, and deletes the id that lookup
// returns. The label route answers a name without a label or version with HTTP 400, so it is not used here.
//
// No request leaves the process: HttpClient.prototype.request is replaced by a fake that answers by method and path
// and keeps each request it is given.

/* eslint-disable @typescript-eslint/no-explicit-any */
import { HttpClient } from "../api/auth";
import { Prompt } from "../prompt/client";
import { SDKException } from "../utils/errors";

const BASE_URL = "https://api.example.test";
const LABEL_ROUTE = "/model-hub/prompt-labels/get-by-name/";
const BY_NAME_ROUTE = "/model-hub/prompt-templates/get-template-by-name/";
const NAME = "support-reply";
const TEMPLATE_ID = "5f0c2a6e-3b7d-4c1e-9a2f-000000000001";
const OPTIONS = { fiApiKey: "synthetic-api-key", fiSecretKey: "synthetic-secret-key", fiBaseUrl: BASE_URL };

interface Sent {
  method: string;
  path: string;
  params?: Record<string, unknown>;
}

let sent: Sent[];
let byNameAnswer: Record<string, unknown>;

beforeEach(() => {
  sent = [];
  byNameAnswer = { id: TEMPLATE_ID, name: NAME };
  jest.spyOn(HttpClient.prototype, "request").mockImplementation((async (config: any) => {
    const method = String(config?.method ?? "").toUpperCase();
    const path = new URL(String(config?.url ?? "")).pathname;
    sent.push({ method, path, params: config?.params });
    if (method === "GET" && path === LABEL_ROUTE) {
      // What the label route answers for a name with neither a label nor a version.
      throw new SDKException("Provide either 'version' or 'label'");
    }
    if (method === "GET" && path === BY_NAME_ROUTE) {
      return byNameAnswer;
    }
    if (method === "DELETE") {
      return {};
    }
    throw new Error(`unexpected request: ${method} ${path}`);
  }) as any);
});

afterEach(() => {
  jest.restoreAllMocks();
});

test("deleteTemplateByName looks the name up on the by-name route and deletes the id it returns", async () => {
  await expect(Prompt.deleteTemplateByName(NAME, OPTIONS)).resolves.toBe(true);

  expect(sent.map((request) => `${request.method} ${request.path}`)).toEqual([
    `GET ${BY_NAME_ROUTE}`,
    `DELETE /model-hub/prompt-templates/${TEMPLATE_ID}`,
  ]);
  expect(sent[0].params).toEqual({ name: NAME });
});

test("deleteTemplateByName sends no DELETE when the lookup returns no id", async () => {
  byNameAnswer = { name: NAME };

  const failure = Prompt.deleteTemplateByName(NAME, OPTIONS);
  await expect(failure).rejects.toBeInstanceOf(SDKException);
  await expect(failure).rejects.toThrow("returned no id");

  expect(sent.map((request) => `${request.method} ${request.path}`)).toEqual([`GET ${BY_NAME_ROUTE}`]);
});
