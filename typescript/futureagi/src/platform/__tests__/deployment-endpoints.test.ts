import { Client } from "../client";
import { AuthenticationError, InternalServerError, NotFoundError } from "../errors";
import * as usage from "../resources/usage";
import { Prompt } from "../../prompt/client";
import { ModelConfig, PromptTemplate, UserMessage } from "../../prompt/types";
import { HttpMethod } from "../../api/types";

beforeEach(() => {
  jest.spyOn(globalThis, "fetch").mockImplementation(async () => {
    throw new Error("Offline tests must use their mock transport");
  });
});
afterEach(() => jest.restoreAllMocks());

test("saving a draft sends false without changing its other fields", async () => {
  const template = new PromptTemplate({
    id: "template-1", version: "v7", messages: [new UserMessage("Hello {{name}}")],
    model_configuration: new ModelConfig({ model_name: "test-model", max_tokens: 1000 }),
    variable_names: { name: ["Ada"] }, evaluation_configs: [{ name: "test-eval" }],
  });
  const prompt = new Prompt(template, {
    fiApiKey: "test-key", fiSecretKey: "test-secret", fiBaseUrl: "https://deployment.example.invalid",
  });
  jest.spyOn(prompt as any, "_currentVersionIsDraft").mockResolvedValue(true);
  const { messages, placeholders } = (prompt as any)._prepareMessagesAndPlaceholders();
  const request = jest.spyOn(prompt, "request").mockResolvedValue({});
  try {
    await expect(prompt.saveCurrentDraft()).resolves.toBe(true);
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).toEqual({
      method: HttpMethod.POST,
      url: expect.stringContaining("template-1"),
      timeout: 60000,
      json: {
        is_run: false, is_sdk: true, version: "v7",
        prompt_config: [{
          messages,
          configuration: {
            model: "test-model", temperature: 0.7, max_tokens: 1000,
            top_p: 1, frequency_penalty: 0, presence_penalty: 0,
          },
          placeholders: Object.keys(placeholders),
        }],
        variable_names: template.variable_names,
        evaluation_configs: template.evaluation_configs, placeholders,
      },
    });
    expect(request.mock.calls[0][0].json?.is_run).toBe(false);
  } finally {
    await prompt.close();
  }
});

describe("a 404 of a usage method", () => {
  const LEDGER = { error: { code: "not_found", message: "No such billing resource." } };
  const calls: Array<[string, (client: Client) => Promise<unknown>]> = [
    ["overview", (c) => c.usage.overview()],
    ["timeSeries", (c) => c.usage.timeSeries("traces")],
    ["workspaceBreakdown", (c) => c.usage.workspaceBreakdown("traces")],
    ["billingOverview", (c) => c.usage.billingOverview()],
    ["plansAndAddons", (c) => c.usage.plansAndAddons()],
    ["pricingCatalog", (c) => c.usage.pricingCatalog()],
    ["effectiveLimits", (c) => c.usage.effectiveLimits()],
    ["budgets", (c) => c.usage.budgets()],
    ["invoices", (c) => c.usage.invoices()],
    ["balance", (c) => c.usage.balance()],
    ["ledgerUsage", (c) => c.usage.ledgerUsage()],
    ["ledgerEntries", (c) => c.usage.ledgerEntries()],
    ["ledgerInvoices", (c) => c.usage.ledgerInvoices()],
  ];
  const errorOf = async (call: (client: Client) => Promise<unknown>, text: string) => {
    const fetch = async () => new Response(text, { status: 404, headers: { "x-request-id": "r1" } });
    const client = new Client({ apiKey: "k", secretKey: "s", baseUrl: "https://deployment.example.invalid", fetch, maxRetries: 0 });
    return call(client).then(() => undefined, (error: unknown) => error as NotFoundError);
  };

  test.each(calls)("%s gives the reason of the server", async (_name, call) => {
    for (const [body, reason] of [[{ status: false, detail: "No data for this period" }, "No data for this period"], [LEDGER, "No such billing resource."]] as const) {
      const error = await errorOf(call, JSON.stringify(body));
      expect(error!.constructor).toBe(NotFoundError);
      expect(error!.message).toContain(reason);
      expect(error).toMatchObject({ status: 404, body, requestId: "r1" });
    }
  });

  test.each(calls)("%s names a server that does not have it", async (_name, call) => {
    const pages = ["<!doctype html><title>Not Found</title>", "404 page not found", "", "{}", '{"detail":""}', '{"detail":"Not Found"}', '{"status":false,"message":"Not found.","detail":"Not found."}'];
    for (const page of pages) {
      const error = await errorOf(call, page);
      expect(error).toBeInstanceOf(usage.UsageEndpointUnavailableError);
      expect(error!.message).toContain("This deployment does not provide");
    }
  });
});

test.each([
  [404, NotFoundError], [401, AuthenticationError], [500, InternalServerError],
] as const)("usage overview keeps compatible errors for status %s", async (status, oldType) => {
  const body = { detail: "Not found.", type: "test-type", code: "test-code" };
  const fetch = jest.fn(async (_url: string, _init: RequestInit) => new Response(JSON.stringify(body), {
    status, headers: { "x-request-id": "test-request" },
  }));
  const client = new Client({
    apiKey: "test-key", secretKey: "test-secret", baseUrl: "https://deployment.example.invalid",
    fetch, maxRetries: 0,
  });
  let error: unknown;
  try {
    await client.usage.overview(
      { period: "month", period_end: "2026-01-01" },
      { headers: { "X-Test": "value" } },
    );
  } catch (caught) {
    error = caught;
  }
  expect(error).toBeInstanceOf(oldType);
  const typed = error as NotFoundError;
  expect(typed.status).toBe(status);
  expect(typed.body).toEqual(body);
  expect(typed.requestId).toBe("test-request");
  expect(fetch).toHaveBeenCalledTimes(1);
  const [url, init] = fetch.mock.calls[0];
  expect(new URL(url).pathname).toBe("/usage/v2/usage-overview/");
  expect(Object.fromEntries(new URL(url).searchParams)).toEqual({
    period: "month", period_end: "2026-01-01",
  });
  expect(init.method).toBe("GET");
  expect(new Headers(init.headers).get("X-Test")).toBe("value");
  if (status === 404) {
    expect(typed.name).toBe("UsageOverviewUnavailableError");
    const errorType = (usage as unknown as Record<string, unknown>).UsageOverviewUnavailableError;
    expect(errorType).toBeDefined();
    expect(error).toBeInstanceOf(errorType as typeof NotFoundError);
    expect(typed.message.toLowerCase()).toContain("this deployment does not provide");
    expect(typed.message).toContain("GET /usage/v2/usage-overview/");
  } else {
    expect(typed.constructor).toBe(oldType);
  }
});
