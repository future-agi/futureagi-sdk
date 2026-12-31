// Calls written against 0.4.0: the place of the request options, and fields that the contract no longer names.

import { Client, type EvalsTasksCreateParams, type RequestOptions, type UsageOverviewParams } from "../index";

function recording(answer: (url: URL) => unknown = () => ({})) {
  const sent: Array<{ url: URL; init: RequestInit }> = [];
  const client = new Client({
    apiKey: "k",
    secretKey: "s",
    baseUrl: "https://api.test",
    maxRetries: 0,
    fetch: async (url, init) => {
      sent.push({ url: new URL(url), init });
      return Response.json({ status: true, result: answer(new URL(url)) });
    },
  });
  return { client, sent };
}

describe("the request options", () => {
  type Call = [name: string, inOldPlace: (c: Client, o: RequestOptions) => Promise<unknown>, inNewPlace: (c: Client, o: RequestOptions) => Promise<unknown>, params: (c: Client) => Promise<unknown>, query: string];
  test.each<Call>([
    ["models.list", (c, o) => c.models.list(o), (c, o) => c.models.list({ page: 2 }, o), (c) => c.models.list({ page: 2 }), "?page=2"],
    ["projects.get", (c, o) => c.projects.get("p", o), (c, o) => c.projects.get("p", { include_has_traces: true }, o), (c) => c.projects.get("p", { include_has_traces: true }), "?include_has_traces=true"],
    ["simulation.environments.get", (c, o) => c.simulation.environments.get("e", o), (c, o) => c.simulation.environments.get("e", { contract_version: 2 }, o), (c) => c.simulation.environments.get("e", { contract_version: 2 }), "?contract_version=2"],
    ["simulation.jobs.get", (c, o) => c.simulation.jobs.get("j", o), (c, o) => c.simulation.jobs.get("j", { events_after: 5 }, o), (c) => c.simulation.jobs.get("j", { events_after: 5 }), "?events_after=5"],
  ])("%s takes them in the place of 0.4.0 and in the present one", async (_name, inOldPlace, inNewPlace, params, query) => {
    const { client, sent } = recording();
    const options = { headers: { "X-Team": "blue" }, extraQuery: { limit: 50 }, timeout: 5000 };
    await inOldPlace(client, options);
    await inNewPlace(client, options);
    await params(client);
    expect(sent.map(({ url }) => url.search)).toEqual(["?limit=50", `${query}&limit=50`, query]);
    expect(sent.map(({ init }) => (init.headers as Record<string, string>)["X-Team"])).toEqual(["blue", "blue", undefined]);
  });

  test("a time limit in the place of 0.4.0 ends the call", async () => {
    const client = new Client({
      apiKey: "k",
      secretKey: "s",
      baseUrl: "https://api.test",
      fetch: (_url, init) => new Promise((_resolve, reject) => init.signal!.addEventListener("abort", () => reject(init.signal!.reason))),
    });
    await expect(client.projects.get("p", { timeout: 20, maxRetries: 0 })).rejects.toThrow();
  });

  test("params and options in one object are both read", async () => {
    const { client, sent } = recording();
    await client.models.list({ limit: 50, headers: { "X-Team": "blue" } });
    expect(sent[0]!.url.search).toBe("?limit=50");
    expect(sent[0]!.init.headers).toMatchObject({ "X-Team": "blue" });
  });
});

test("the usage overview sends a workspace", async () => {
  const { client, sent } = recording();
  const params: UsageOverviewParams = { period: "2026-12", workspace_id: "w1" };
  await client.usage.overview(params);
  await client.usage.overview(params, { extraQuery: { team: "x" } });
  await client.usage.overview({ period: "2026-12", workspace_id: null });
  expect(sent.map(({ url }) => url.search)).toEqual(["?period=2026-12&workspace_id=w1", "?period=2026-12&workspace_id=w1&team=x", "?period=2026-12"]);
});

test("an evaluation task is created with a start and an end, with one warning", async () => {
  const warn = jest.spyOn(console, "warn").mockImplementation(() => undefined);
  try {
    const { client, sent } = recording();
    const params: EvalsTasksCreateParams = { project: "p", name: "n", sampling_rate: 100, run_type: "historical", evals: ["e"] };
    const times = { start_time: "2026-01-01T00:00:00Z", end_time: "2026-02-01T00:00:00Z" };
    await client.evals.tasks.create(params);
    expect(warn).not.toHaveBeenCalled();
    await client.evals.tasks.create({ ...params, ...times });
    await client.evals.tasks.create({ ...params, ...times });
    expect(sent.map(({ init }) => JSON.parse(String(init.body)))).toEqual([params, { ...params, ...times }, { ...params, ...times }]);
    expect(warn).toHaveBeenCalledTimes(1);
    expect(warn).toHaveBeenCalledWith(expect.stringContaining("start_time and end_time"));
  } finally {
    warn.mockRestore();
  }
});

describe("fileKnowledgeBases.list", () => {
  const rows = Array.from({ length: 30 }, (_, i) => ({ id: `k${i}` }));
  const pages = (url: URL) => {
    const [size, page] = [Number(url.searchParams.get("page_size") ?? 10), Number(url.searchParams.get("page_number") ?? 0)];
    return { table_data: rows.slice(page * size, (page + 1) * size), total_rows: rows.length };
  };

  test.each<[Record<string, unknown> | undefined, number, string | undefined]>([
    [{ page_size: 2 }, 2, "k0"],
    [{ page_number: 1 }, 10, "k10"],
    [{ page_number: 0 }, 10, "k0"],
    [{ page_number: 1, page_size: 5 }, 5, "k5"],
    [{ search: "x" }, 30, "k0"],
    [undefined, 30, "k0"],
  ])("extraQuery %j gives %i rows from %s", async (extraQuery, count, first) => {
    const { client, sent } = recording(pages);
    const { table_data, total_rows } = await client.fileKnowledgeBases.list({ extraQuery });
    expect([table_data!.length, table_data![0]!.id, total_rows, sent.length]).toEqual([count, first, 30, 1]);
  });
});
