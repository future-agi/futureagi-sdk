// What the catalog guarantees about the generated client, and how it is extended (no backend).

import { Client } from "../client";
import { OP_DATASETS_ROWS_ADD } from "../_operations";
import { DatasetsColumnsResource, DatasetsResource } from "../resources/base";
import { Datasets } from "../resources/datasets";
import { resetStabilityWarnings } from "../stability";
import type { FetchLike, Transport } from "../transport";
import { Annotation } from "../../annotations";
import { APIKeyAuth } from "../../api/auth";
import { HttpMethod } from "../../api/types";
import { Dataset } from "../../datasets";
import { KnowledgeBase } from "../../kb";
import { Prompt, PromptTemplate, UserMessage } from "../../prompt";
import { AnnotationQueue } from "../../queues";
import { SDKException } from "../../utils/errors";

const ok: FetchLike = async () => new Response(JSON.stringify({ status: true, result: { ids: ["s1"] } }), { status: 200 });

describe("configuration", () => {
  const env = { ...process.env };
  afterEach(() => {
    process.env = { ...env };
  });

  test("reads keys and the base URL from the environment", async () => {
    process.env.FI_API_KEY = "env-key";
    process.env.FI_SECRET_KEY = "env-secret";
    process.env.FI_BASE_URL = "https://env.test/";
    const calls: Array<[string, RequestInit]> = [];
    const client = new Client({ fetch: async (url, init) => (calls.push([url, init]), ok(url, init)) });
    await client.request("GET", "/x/");
    expect(calls[0][0]).toBe("https://env.test/x/");
    expect(calls[0][1].headers).toMatchObject({ "X-Api-Key": "env-key", "X-Secret-Key": "env-secret" });
  });

  test("an empty FI_BASE_URL is the cloud with one warning, and an address in the code wins", () => {
    const keys = { apiKey: "k", secretKey: "s" };
    const address = (baseUrl?: string) => new Client({ ...keys, fetch: ok, baseUrl }).transport.config.baseUrl;
    const warn = jest.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      delete process.env.FI_BASE_URL;
      expect(address()).toBe("https://api.futureagi.com");
      process.env.FI_BASE_URL = "";
      expect(address("https://own.test")).toBe("https://own.test");
      expect(warn).not.toHaveBeenCalled();
      expect(address()).toBe("https://api.futureagi.com");
      expect(new APIKeyAuth({ fiApiKey: "k", fiSecretKey: "s" }).baseUrl).toBe("https://api.futureagi.com");
      expect(warn.mock.calls).toEqual([
        ["[futureagi] FI_BASE_URL is empty, so requests go to https://api.futureagi.com. Set it to the address of your server, or remove the variable."],
      ]);
    } finally {
      warn.mockRestore();
    }
  });

  describe("only spaces in FI_BASE_URL", () => {
    const NAMES_THE_VARIABLE = /^FI_BASE_URL is empty\. Set it to the address of your server/;
    const keys = { fiApiKey: "k", fiSecretKey: "s" };
    const template = () => new PromptTemplate({ name: "greeting", messages: [new UserMessage("hi {{who}}")] });
    beforeEach(() => {
      process.env.FI_API_KEY = "k";
      process.env.FI_SECRET_KEY = "s";
      process.env.FI_BASE_URL = "  ";
    });

    test("what needs no server works", () => {
      for (const create of [() => new Client(), () => new KnowledgeBase(), () => new AnnotationQueue(), () => new Annotation()]) {
        expect(create).not.toThrow();
      }
      expect(new Prompt(template()).compile({ who: "you" })).toEqual([{ role: "user", content: "hi you" }]);
    });

    // The classes are those of 0.4.0: the TypeError of `new URL`, or the SDKException a client puts around it.
    test.each<[string, () => Promise<unknown>, new (...args: any[]) => Error]>([
      ["client.request", () => new Client().request("GET", "/x/"), TypeError],
      ["client.datasets.list", () => new Client().datasets.list().toArray(), TypeError],
      ["Prompt.getTemplateByName", () => Prompt.getTemplateByName("x"), TypeError],
      ["Dataset.open", () => Dataset.open("x"), TypeError],
      ["AnnotationQueue.list", () => new AnnotationQueue().list(), TypeError],
      ["APIKeyAuth.request with a path", () => new APIKeyAuth(keys).request({ method: HttpMethod.GET, url: "x/" }), TypeError],
      ["KnowledgeBase.createKb", () => new KnowledgeBase().createKb("x"), SDKException],
      ["KnowledgeBase.ready", () => new KnowledgeBase("x").ready, TypeError],
      ["Annotation.getLabels", () => new Annotation().getLabels(), SDKException],
    ])("the request of %s names the variable", async (_name, call, kind) => {
      const error = await call().then(() => undefined, (reason: unknown) => reason) as Error & { code?: string };
      expect(error).toBeInstanceOf(kind);
      expect(error.message).toMatch(NAMES_THE_VARIABLE);
      if (kind === TypeError) expect(error.code).toBe("ERR_INVALID_URL");
    });

    test("an address in the code wins, and a blank one there is not called FI_BASE_URL", async () => {
      expect(new Client({ baseUrl: "https://own.test" }).transport.config.baseUrl).toBe("https://own.test");
      await expect(new Client({ baseUrl: "" }).request("GET", "/x/")).rejects.toThrow("Invalid URL");
    });
  });

  test("fails fast without keys", () => {
    delete process.env.FI_API_KEY;
    delete process.env.FI_SECRET_KEY;
    expect(() => new Client({ fetch: ok })).toThrow(/FI_API_KEY/);
    expect(() => new Client({ apiKey: "k", secretKey: "s", fetch: ok, maxRetries: -1 })).toThrow(/maxRetries/);
  });
});

describe("resources", () => {
  const client = () => new Client({ apiKey: "k", secretKey: "s", baseUrl: "https://unused", fetch: ok });

  test("every top-level resource and nested resource is wired, with camelCase names", () => {
    const c = client();
    expect(c.datasets).toBeInstanceOf(Datasets);
    expect(c.datasets.columns).toBeInstanceOf(DatasetsColumnsResource);
    expect("createFromFile" in c.knowledgeBases).toBe(false); // that one is on datasets
    expect(typeof c.datasets.createFromFile).toBe("function");
    expect(typeof c.annotationQueues.items.importAnnotations).toBe("function");
    expect(typeof c.spans.ingest).toBe("function"); // hand-written in resources/spans.ts
  });

  test("resource classes can be swapped, nested ones too, and new ones added", async () => {
    class Columns extends DatasetsColumnsResource {
      mine(): string {
        return "custom columns";
      }
    }
    class MyDatasets extends Datasets {
      declare columns: Columns;
      constructor(transport: Transport) {
        super(transport);
        this.columns = new Columns(transport);
      }
      mine(): string {
        return "custom datasets";
      }
    }
    const c = new Client({ apiKey: "k", secretKey: "s", baseUrl: "https://unused", fetch: ok, resources: { datasets: MyDatasets } });
    const datasets = c.datasets as MyDatasets;
    expect(datasets.mine()).toBe("custom datasets");
    expect(datasets.columns.mine()).toBe("custom columns");
    expect(typeof datasets.columns.add).toBe("function"); // generated methods still there
    expect(datasets).toBeInstanceOf(DatasetsResource);

    class Billing {
      constructor(readonly transport: Transport) {}
      invoices(): Promise<unknown> {
        return this.transport.raw("GET", "/billing/invoices/");
      }
    }
    class MyClient extends Client {
      readonly billing = new Billing(this.transport);
    }
    expect(await new MyClient({ apiKey: "k", secretKey: "s", baseUrl: "https://unused", fetch: ok }).billing.invoices()).toEqual({ ids: ["s1"] });
  });

  test("beta methods warn once", async () => {
    resetStabilityWarnings();
    const warn = jest.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      expect(OP_DATASETS_ROWS_ADD.id).toBe("datasets.rows.add");
      const c = client();
      await c.datasets.rows.add("d1", { rows: [] });
      await c.datasets.rows.add("d1", { rows: [] });
      expect(warn).toHaveBeenCalledTimes(1);
      expect(warn.mock.calls[0][0]).toContain("datasets.rows.add is in beta");
    } finally {
      warn.mockRestore();
    }
  });
});
