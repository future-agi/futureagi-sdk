import { Client } from "../client";
import { NotFoundError } from "../errors";
import { Insights } from "../resources/insights";

function makeClient(
  responder: (url: URL, method: string) => Response | Promise<Response>,
): Client {
  return new Client({
    apiKey: "test-key",
    secretKey: "test-secret",
    baseUrl: "https://api.futureagi.com",
    fetch: async (input, init) => {
      const rawUrl = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      return responder(new URL(rawUrl), init?.method ?? "GET");
    },
  });
}

describe("client.insights", () => {
  test("reads configs, runs, and filtered units", async () => {
    const seen: Array<{ method: string; path: string; search: Record<string, string> }> = [];
    const client = makeClient((url, method) => {
      seen.push({ method, path: url.pathname, search: Object.fromEntries(url.searchParams.entries()) });
      if (url.pathname === "/tracer/insights/configs/") {
        return new Response(
          JSON.stringify({ status: true, result: { configs: [{ id: "cfg-1", name: "Support" }] } }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.pathname === "/tracer/insights/configs/cfg-1/") {
        return new Response(
          JSON.stringify({
            status: true,
            result: { id: "cfg-1", name: "Support", runs: [{ id: "run-1", status: "completed" }] },
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.pathname === "/tracer/insights/runs/run-1/") {
        return new Response(
          JSON.stringify({ status: true, result: { id: "run-1", status: "completed", result: {} } }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.pathname === "/tracer/insights/runs/run-1/units/") {
        return new Response(
          JSON.stringify({ status: true, result: { units: [{ unit_id: "u-1" }], total: 1 } }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ detail: "Not found" }), {
        status: 404,
        headers: { "content-type": "application/json" },
      });
    });

    expect(client.insights).toBeInstanceOf(Insights);
    expect(await client.insights.listConfigs("proj-1")).toEqual({
      configs: [{ id: "cfg-1", name: "Support" }],
    });
    expect((await client.insights.getConfig("cfg-1")).id).toBe("cfg-1");
    expect(await client.insights.listRuns("cfg-1")).toEqual([{ id: "run-1", status: "completed" }]);
    expect((await client.insights.getRun("run-1")).status).toBe("completed");
    expect(
      await client.insights.listRunUnits("run-1", {
        categoryId: "cat-1",
        subCategoryId: "sub-2",
        unitIds: ["u-1", "u-2"],
        offset: 5,
        limit: 20,
        includeContent: true,
      }),
    ).toEqual({ units: [{ unit_id: "u-1" }], total: 1 });

    expect(seen).toEqual([
      { method: "GET", path: "/tracer/insights/configs/", search: { project_id: "proj-1" } },
      { method: "GET", path: "/tracer/insights/configs/cfg-1/", search: {} },
      { method: "GET", path: "/tracer/insights/configs/cfg-1/", search: {} },
      { method: "GET", path: "/tracer/insights/runs/run-1/", search: {} },
      {
        method: "GET",
        path: "/tracer/insights/runs/run-1/units/",
        search: {
          category_id: "cat-1",
          sub_category_id: "sub-2",
          unit_ids: "u-1,u-2",
          offset: "5",
          limit: "20",
          include_content: "true",
        },
      },
    ]);
  });

  test("validates required IDs and propagates 404 NotFoundError", async () => {
    const client = makeClient(
      () =>
        new Response(JSON.stringify({ detail: "Report not found" }), {
          status: 404,
          headers: { "content-type": "application/json" },
        }),
    );

    await expect(client.insights.listConfigs("   ")).rejects.toThrow("projectId is required");
    await expect(client.insights.getConfig("")).rejects.toThrow("configId is required");
    await expect(client.insights.getRun("")).rejects.toThrow("runId is required");
    await expect(client.insights.getRun("missing-run")).rejects.toBeInstanceOf(NotFoundError);
  });
});
