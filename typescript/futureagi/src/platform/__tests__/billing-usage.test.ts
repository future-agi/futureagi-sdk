import { Client } from "../client";
import { NotFoundError, PermissionDeniedError } from "../errors";
import { UsageEndpointUnavailableError, UsageOverviewUnavailableError } from "../resources/usage";

function makeClient(
  responder: (url: URL, method: string) => Response | Promise<Response>,
): Client {
  return new Client({
    apiKey: "test-key",
    secretKey: "test-secret",
    baseUrl: "https://api.futureagi.com",
    fetch: async (input, init) => {
      return responder(new URL(input), init?.method ?? "GET");
    },
  });
}

describe("client.usage billing and ledger reads", () => {
  test("reads v2 analytics/billing and ledger v1 endpoints (JSON and CSV)", async () => {
    const seen: Array<{ method: string; path: string; search: Record<string, string> }> = [];
    const client = makeClient((url, method) => {
      seen.push({ method, path: url.pathname, search: Object.fromEntries(url.searchParams.entries()) });
      if (url.pathname === "/usage/v2/usage-time-series/") {
        return new Response(JSON.stringify({ status: true, result: { dimension: "ai_credits", points: [] } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/v2/usage-workspace-breakdown/") {
        return new Response(JSON.stringify({ status: true, result: { dimension: "storage", workspaces: [] } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/v2/billing-overview/") {
        return new Response(JSON.stringify({ status: true, result: { total_with_platform: 42.5 } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/v2/plans-and-addons/") {
        return new Response(JSON.stringify({ status: true, result: { plans: [{ id: "pro" }] } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/v2/pricing-catalog/") {
        return new Response(JSON.stringify({ status: true, result: { plans: [] } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/v2/effective-limits/") {
        return new Response(JSON.stringify({ status: true, result: { plan: "pro", limits: {} } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/v2/budgets/") {
        return new Response(JSON.stringify({ status: true, result: { budgets: [{ id: 1 }] } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/v2/invoices/") {
        return new Response(JSON.stringify({ status: true, result: { invoices: [{ id: "inv-1" }] } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/v2/invoices/in_abc%2F1/") {
        return new Response(JSON.stringify({ status: true, result: { invoice: { id: "in_abc/1" } } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/ledger/v1/balance/") {
        return new Response(
          JSON.stringify({ org_id: "org-1", currency: "usd", balance_micros: 5_000_000, debt_micros: 0 }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (url.pathname === "/usage/ledger/v1/usage/") {
        if (url.searchParams.get("format") === "csv") {
          return new Response("product,amount_micros\ngateway,1000\n", {
            status: 200,
            headers: { "content-type": "text/csv" },
          });
        }
        return new Response(JSON.stringify({ period: "2026-06", rows: [{ product: "gateway" }] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/ledger/v1/entries/") {
        return new Response(JSON.stringify({ items: [{ id: "ent-1" }], next_cursor: "cur-2" }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/ledger/v1/invoices/") {
        return new Response(JSON.stringify({ items: [{ id: "li-1" }], next_cursor: null }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/ledger/v1/workspaces/ws%2F1/usage/") {
        return new Response(JSON.stringify({ period: "2026-06", rows: [] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      if (url.pathname === "/usage/ledger/v1/workspaces/ws-1/entries/") {
        return new Response("id,kind\nent-1,spend\n", {
          status: 200,
          headers: { "content-type": "text/csv" },
        });
      }
      return new Response(JSON.stringify({ detail: "Not found" }), {
        status: 404,
        headers: { "content-type": "application/json" },
      });
    });

    expect(await client.usage.timeSeries("ai_credits", { period: "2026-05", periodEnd: "2026-06" })).toEqual({
      dimension: "ai_credits",
      points: [],
    });
    expect(await client.usage.workspaceBreakdown("storage", { period: "2026-06" })).toEqual({
      dimension: "storage",
      workspaces: [],
    });
    expect(await client.usage.billingOverview()).toEqual({ total_with_platform: 42.5 });
    expect(await client.usage.plansAndAddons()).toEqual({ plans: [{ id: "pro" }] });
    expect(await client.usage.pricingCatalog()).toEqual({ plans: [] });
    expect(await client.usage.effectiveLimits()).toEqual({ plan: "pro", limits: {} });
    expect(await client.usage.budgets()).toEqual({ budgets: [{ id: 1 }] });
    expect(await client.usage.invoices()).toEqual({ invoices: [{ id: "inv-1" }] });
    expect(await client.usage.getInvoice("in_abc/1")).toEqual({ invoice: { id: "in_abc/1" } });
    expect((await client.usage.balance()).balance_micros).toBe(5_000_000);
    expect(await client.usage.ledgerUsage({ period: "2026-06", groupBy: ["product", "dimension"], product: "gateway" })).toEqual({
      period: "2026-06",
      rows: [{ product: "gateway" }],
    });
    expect(await client.usage.ledgerUsage({ period: "2026-06", format: "csv" })).toBe(
      "product,amount_micros\ngateway,1000\n",
    );
    expect(
      await client.usage.ledgerEntries({
        from: "2026-06-01T00:00:00Z",
        to: "2026-06-30T00:00:00Z",
        kind: ["spend", "refund"],
        product: "gateway",
        funding: "purchased",
        cursor: "cur-1",
        limit: 50,
      }),
    ).toEqual({ items: [{ id: "ent-1" }], next_cursor: "cur-2" });
    expect(await client.usage.ledgerInvoices({ cursor: "c1", limit: 25, kind: ["usage", "topup"] })).toEqual({
      items: [{ id: "li-1" }],
      next_cursor: null,
    });
    expect(await client.usage.workspaceUsage("ws/1", { period: "2026-06", groupBy: "product" })).toEqual({
      period: "2026-06",
      rows: [],
    });
    expect(await client.usage.workspaceEntries("ws-1", { format: "csv" })).toBe("id,kind\nent-1,spend\n");

    expect(seen.every((req) => req.method === "GET")).toBe(true);
    expect(seen).toEqual([
      {
        method: "GET",
        path: "/usage/v2/usage-time-series/",
        search: { dimension: "ai_credits", period: "2026-05", period_end: "2026-06" },
      },
      {
        method: "GET",
        path: "/usage/v2/usage-workspace-breakdown/",
        search: { dimension: "storage", period: "2026-06" },
      },
      { method: "GET", path: "/usage/v2/billing-overview/", search: {} },
      { method: "GET", path: "/usage/v2/plans-and-addons/", search: {} },
      { method: "GET", path: "/usage/v2/pricing-catalog/", search: {} },
      { method: "GET", path: "/usage/v2/effective-limits/", search: {} },
      { method: "GET", path: "/usage/v2/budgets/", search: {} },
      { method: "GET", path: "/usage/v2/invoices/", search: {} },
      { method: "GET", path: "/usage/v2/invoices/in_abc%2F1/", search: {} },
      { method: "GET", path: "/usage/ledger/v1/balance/", search: {} },
      {
        method: "GET",
        path: "/usage/ledger/v1/usage/",
        search: { period: "2026-06", group_by: "product,dimension", product: "gateway" },
      },
      { method: "GET", path: "/usage/ledger/v1/usage/", search: { period: "2026-06", format: "csv" } },
      {
        method: "GET",
        path: "/usage/ledger/v1/entries/",
        search: {
          from: "2026-06-01T00:00:00Z",
          to: "2026-06-30T00:00:00Z",
          kind: "spend,refund",
          product: "gateway",
          funding: "purchased",
          cursor: "cur-1",
          limit: "50",
        },
      },
      {
        method: "GET",
        path: "/usage/ledger/v1/invoices/",
        search: { cursor: "c1", limit: "25", kind: "usage,topup" },
      },
      {
        method: "GET",
        path: "/usage/ledger/v1/workspaces/ws%2F1/usage/",
        search: { period: "2026-06", group_by: "product" },
      },
      { method: "GET", path: "/usage/ledger/v1/workspaces/ws-1/entries/", search: { format: "csv" } },
    ]);
  });

  test("validates inputs and maps 403/404 errors cleanly", async () => {
    const client = makeClient((url) => {
      if (url.pathname === "/usage/ledger/v1/entries/") {
        return new Response(JSON.stringify({ error: { code: "forbidden", message: "Admin required" } }), {
          status: 403,
          headers: { "content-type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ detail: "Not found" }), {
        status: 404,
        headers: { "content-type": "application/json" },
      });
    });

    await expect(client.usage.timeSeries("  ")).rejects.toThrow("dimension is required");
    await expect(client.usage.workspaceBreakdown("")).rejects.toThrow("dimension is required");
    await expect(client.usage.getInvoice("")).rejects.toThrow("invoiceId is required");
    await expect(client.usage.workspaceUsage(" ")).rejects.toThrow("workspaceId is required");
    await expect(client.usage.workspaceEntries("")).rejects.toThrow("workspaceId is required");
    for (const badSeg of [".", "..", "%2e", "%2e%2e", ".%2e", "%2E."]) {
      await expect(client.usage.workspaceUsage(badSeg)).rejects.toThrow("dot path segment");
      await expect(client.usage.workspaceEntries(badSeg)).rejects.toThrow("dot path segment");
      await expect(client.usage.getInvoice(badSeg)).rejects.toThrow("dot path segment");
    }
    await expect(client.usage.ledgerEntries({ limit: 0 })).rejects.toThrow("limit must be a positive integer");
    await expect(client.usage.ledgerUsage({ format: "xml" as "json" })).rejects.toThrow(
      "format must be 'json' or 'csv'",
    );

    await expect(client.usage.balance()).rejects.toBeInstanceOf(UsageEndpointUnavailableError);
    await expect(client.usage.overview()).rejects.toBeInstanceOf(UsageOverviewUnavailableError);
    await expect(client.usage.ledgerEntries()).rejects.toBeInstanceOf(PermissionDeniedError);

    let wsErr: unknown;
    try {
      await client.usage.workspaceUsage("foreign-ws");
    } catch (error) {
      wsErr = error;
    }
    expect(wsErr).toBeInstanceOf(NotFoundError);
    expect(wsErr).not.toBeInstanceOf(UsageEndpointUnavailableError);
  });
});
