import { Client } from "../client";
import {
  DASHBOARD_EXPORT_SCHEMA_VERSION,
  type DashboardExportPayload,
} from "../resources/dashboards";

const EXPORT_PAYLOAD: DashboardExportPayload = {
  schema_version: DASHBOARD_EXPORT_SCHEMA_VERSION,
  exported_at: "2026-12-22T00:00:00Z",
  dashboard: {
    name: "Latency Overview",
    description: "Production traces",
    widgets: [
      {
        name: "Trace Count",
        description: "Daily volume",
        position: 0,
        width: 12,
        height: 4,
        query_config: {},
        chart_config: { chart_type: "line" },
      },
    ],
  },
};

function makeClient(
  responder: (url: URL, method: string, body: unknown) => Response | Promise<Response>,
): Client {
  return new Client({
    apiKey: "test-key",
    secretKey: "test-secret",
    baseUrl: "https://api.futureagi.com",
    fetch: async (input, init) => {
      const parsedBody = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
      return responder(new URL(input), init?.method ?? "GET", parsedBody);
    },
  });
}

describe("client.dashboards export and import helpers", () => {
  test("exports and imports a versioned dashboard JSON payload round-trip", async () => {
    const seen: Array<{ method: string; path: string; body: unknown }> = [];
    const client = makeClient((url, method, body) => {
      seen.push({ method, path: url.pathname, body });
      if (method === "GET" && url.pathname === "/tracer/dashboard/dash-1/export/") {
        return new Response(
          JSON.stringify({ status: true, result: EXPORT_PAYLOAD }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (method === "POST" && url.pathname === "/tracer/dashboard/import/") {
        const b = body as DashboardExportPayload;
        return new Response(
          JSON.stringify({
            status: true,
            result: {
              id: "dash-imported-1",
              name: b.dashboard.name,
              description: b.dashboard.description,
              widgets: b.dashboard.widgets,
            },
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ detail: "Not found" }), { status: 404 });
    });

    const exported = await client.dashboards.exportDashboard("dash-1");
    expect(exported).toEqual(EXPORT_PAYLOAD);

    const imported = await client.dashboards.importDashboard(exported);
    expect(imported.id).toBe("dash-imported-1");
    expect(imported.name).toBe("Latency Overview");

    expect(seen).toEqual([
      { method: "GET", path: "/tracer/dashboard/dash-1/export/", body: undefined },
      { method: "POST", path: "/tracer/dashboard/import/", body: EXPORT_PAYLOAD },
    ]);
  });

  test("URL-encodes dashboardId on export", async () => {
    const paths: string[] = [];
    const client = makeClient((url) => {
      paths.push(url.pathname);
      return new Response(
        JSON.stringify({ status: true, result: EXPORT_PAYLOAD }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    await client.dashboards.exportDashboard("id/with spaces");
    expect(paths).toEqual(["/tracer/dashboard/id%2Fwith%20spaces/export/"]);
  });

  test("rejects invalid dashboardId or import payload before calling fetch", async () => {
    let called = false;
    const client = makeClient(() => {
      called = true;
      return new Response(JSON.stringify({ status: true, result: {} }), { status: 200 });
    });

    await expect(client.dashboards.exportDashboard("   ")).rejects.toThrow("dashboardId is required");
    await expect(
      client.dashboards.importDashboard({ schema_version: 2, dashboard: { name: "X" } }),
    ).rejects.toThrow("Unsupported schema_version");
    await expect(
      client.dashboards.importDashboard({
        schema_version: 1,
        dashboard: null as unknown as DashboardExportPayload["dashboard"],
      }),
    ).rejects.toThrow("payload.dashboard must be an object");
    expect(called).toBe(false);
  });
});
