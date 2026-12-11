import { Client } from "../platform";

interface RecordedRequest {
  method: string;
  path: string;
  query: Record<string, string>;
  body: unknown;
}

function makeMockClient(routes: Record<string, { status?: number; body: unknown }>) {
  const recorded: RecordedRequest[] = [];
  const mockFetch = async (input: string | URL, init?: RequestInit) => {
    const url = new URL(typeof input === "string" ? input : input.toString());
    const method = (init?.method ?? "GET").toUpperCase();
    const query: Record<string, string> = {};
    url.searchParams.forEach((v, k) => {
      query[k] = v;
    });
    const rawBody = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
    recorded.push({ method, path: url.pathname, query, body: rawBody });
    const key = `${method} ${url.pathname}`;
    const route = routes[key];
    if (!route) {
      throw new Error(`Unexpected request: ${key}`);
    }
    return new Response(JSON.stringify(route.body), {
      status: route.status ?? 200,
      headers: { "content-type": "application/json" },
    });
  };

  const client = new Client({
    apiKey: "test-key",
    secretKey: "test-secret",
    baseUrl: "https://api.example.test",
    fetch: mockFetch as any,
  });
  return { client, recorded };
}

describe("Gateway management CRUD resources", () => {
  test("providers CRUD, rotate, test, and fetchModels", async () => {
    const { client, recorded } = makeMockClient({
      "GET /agentcc/provider-credentials/": {
        body: { status: true, result: [{ id: "cred-1", provider_name: "openrouter" }] },
      },
      "GET /agentcc/provider-credentials/cred-1/": {
        body: { status: true, result: { id: "cred-1", provider_name: "openrouter" } },
      },
      "POST /agentcc/provider-credentials/": {
        status: 201,
        body: { status: true, result: { id: "cred-2", provider_name: "openai" } },
      },
      "PATCH /agentcc/provider-credentials/cred-2/": {
        body: { status: true, result: { id: "cred-2", display_name: "OpenAI Prod" } },
      },
      "PUT /agentcc/provider-credentials/cred-2/": {
        body: { status: true, result: { id: "cred-2", display_name: "OpenAI Replaced" } },
      },
      "POST /agentcc/provider-credentials/cred-2/rotate/": {
        body: { status: true, result: { id: "cred-2", rotated: true } },
      },
      "POST /agentcc/provider-credentials/cred-2/test/": {
        body: { status: true, result: { outcome: "ok", message: "Connected", code: null } },
      },
      "POST /agentcc/provider-credentials/fetch_models/": {
        body: { status: true, result: { models: ["gpt-4o-mini"] } },
      },
      "DELETE /agentcc/provider-credentials/cred-2/": {
        body: { status: true, result: { deleted: true } },
      },
    });

    const list = await client.gateway.providers.list({ providerName: "openrouter" });
    expect(list).toEqual([{ id: "cred-1", provider_name: "openrouter" }]);
    expect(recorded[recorded.length - 1].query).toEqual({ provider_name: "openrouter" });

    expect(await client.gateway.providers.get("cred-1")).toEqual({ id: "cred-1", provider_name: "openrouter" });
    expect(
      await client.gateway.providers.create({
        provider_name: "openai",
        credentials: { api_key: "fake-provider-token" },
        display_name: "OpenAI",
      }),
    ).toEqual({ id: "cred-2", provider_name: "openai" });

    expect(await client.gateway.providers.update("cred-2", { display_name: "OpenAI Prod" })).toEqual({
      id: "cred-2",
      display_name: "OpenAI Prod",
    });
    expect(recorded[recorded.length - 1].method).toBe("PATCH");

    expect(
      await client.gateway.providers.update("cred-2", { display_name: "OpenAI Replaced", replace: true }),
    ).toEqual({ id: "cred-2", display_name: "OpenAI Replaced" });
    expect(recorded[recorded.length - 1].method).toBe("PUT");

    expect(
      await client.gateway.providers.rotate("cred-2", {
        credentials: { api_key: "fake-rotated-token" },
        replace_credentials: true,
      }),
    ).toEqual({ id: "cred-2", rotated: true });

    expect(await client.gateway.providers.test("cred-2")).toEqual({
      outcome: "ok",
      message: "Connected",
      code: null,
    });
    expect(await client.gateway.providers.fetchModels({ provider_name: "openai", saved_models_only: true })).toEqual({
      models: ["gpt-4o-mini"],
    });
    expect(await client.gateway.providers.delete("cred-2")).toEqual({ deleted: true });
    expect(() => client.gateway.providers.get("   ")).toThrow("credentialId is required");
  });

  test("apiKeys CRUD, revoke, and sync", async () => {
    const { client, recorded } = makeMockClient({
      "GET /agentcc/api-keys/": { body: { status: true, result: [{ id: "key-1", name: "ci" }] } },
      "GET /agentcc/api-keys/key-1/": { body: { status: true, result: { id: "key-1", name: "ci" } } },
      "POST /agentcc/api-keys/": { status: 201, body: { status: true, result: { id: "key-2", name: "deploy" } } },
      "PATCH /agentcc/api-keys/key-2/": { body: { status: true, result: { id: "key-2", name: "deploy-v2" } } },
      "POST /agentcc/api-keys/key-2/revoke/": { body: { status: true, result: { id: "key-2", status: "revoked" } } },
      "POST /agentcc/api-keys/sync/": { body: { status: true, result: { synced: 3 } } },
      "DELETE /agentcc/api-keys/key-2/": { body: { status: true, result: { deleted: true } } },
    });

    expect(client.gateway.keys).toBe(client.gateway.apiKeys);
    expect(await client.gateway.apiKeys.list()).toEqual([{ id: "key-1", name: "ci" }]);
    expect(await client.gateway.keys.get("key-1")).toEqual({ id: "key-1", name: "ci" });
    expect(await client.gateway.apiKeys.create({ name: "deploy", allowed_providers: ["openrouter"] })).toEqual({
      id: "key-2",
      name: "deploy",
    });
    expect(recorded[recorded.length - 1].body).toEqual({
      name: "deploy",
      allowed_providers: ["openrouter"],
    });
    expect(await client.gateway.apiKeys.update("key-2", { name: "deploy-v2", expires_at: null })).toEqual({
      id: "key-2",
      name: "deploy-v2",
    });
    expect(recorded[recorded.length - 1].body).toEqual({ name: "deploy-v2", expires_at: null });
    expect(await client.gateway.apiKeys.revoke("key-2")).toEqual({ id: "key-2", status: "revoked" });
    expect(await client.gateway.apiKeys.sync()).toEqual({ synced: 3 });
    expect(await client.gateway.apiKeys.delete("key-2")).toEqual({ deleted: true });
  });

  test("mcp registry, credentials, probe, and connections", async () => {
    const { client, recorded } = makeMockClient({
      "GET /agentcc/mcp-registry/": { body: { count: 1, results: [{ id: 7, name: "acme/docs" }] } },
      "GET /agentcc/mcp-registry/7/": { body: { status: true, result: { id: 7, name: "acme/docs" } } },
      "POST /agentcc/mcp-registry/": { status: 201, body: { status: true, result: { id: 8, name: "acme/tools" } } },
      "PATCH /agentcc/mcp-registry/8/": { body: { status: true, result: { id: 8, review_status: "approved" } } },
      "DELETE /agentcc/mcp-registry/8/": { body: { status: true, result: { deleted: true, id: 8 } } },
      "GET /agentcc/mcp/credentials/": { body: { count: 1, results: [{ id: "mc-1", server_id: "github" }] } },
      "GET /agentcc/mcp/credentials/mc-1/": { body: { status: true, result: { id: "mc-1", server_id: "github" } } },
      "POST /agentcc/mcp/credentials/": { status: 201, body: { status: true, result: { id: "mc-2" } } },
      "POST /agentcc/mcp/credentials/mc-2/rotate/": { body: { status: true, result: { id: "mc-2", rotated: true } } },
      "DELETE /agentcc/mcp/credentials/mc-2/": { body: { status: true, result: { deleted: true } } },
      "POST /agentcc/mcp/credentials/fagi.search/use-managed/": { body: { status: true, result: { managed: true } } },
      "POST /agentcc/mcp/probe/": { body: { status: true, result: { ok: true, tool_count: 2 } } },
      "GET /agentcc/mcp/connect/": { body: { status: true, result: [{ server_id: "github" }] } },
      "DELETE /agentcc/mcp/connect/github/": { body: { status: true, result: { disconnected: true } } },
    });

    expect(client.gateway.mcpRegistry).toBe(client.gateway.mcp);
    expect(await client.gateway.mcp.list({ page: 1, limit: 20 })).toEqual({
      count: 1,
      results: [{ id: 7, name: "acme/docs" }],
    });
    expect(await client.gateway.mcp.get(7)).toEqual({ id: 7, name: "acme/docs" });
    expect(await client.gateway.mcp.create({ name: "acme/tools", version: "1.0.0" })).toEqual({
      id: 8,
      name: "acme/tools",
    });
    expect(await client.gateway.mcp.update(8, { review_status: "approved" })).toEqual({
      id: 8,
      review_status: "approved",
    });
    expect(await client.gateway.mcp.delete(8)).toEqual({ deleted: true, id: 8 });
    expect(await client.gateway.mcp.listCredentials({ server_id: "github" })).toEqual({
      count: 1,
      results: [{ id: "mc-1", server_id: "github" }],
    });
    expect(await client.gateway.mcp.getCredential("mc-1")).toEqual({ id: "mc-1", server_id: "github" });
    expect(
      await client.gateway.mcp.createCredential({
        server_id: "linear",
        kind: "bearer",
        value: "placeholder-token",
        placement: "header",
      }),
    ).toEqual({ id: "mc-2" });
    expect((recorded[recorded.length - 1].body as Record<string, unknown>).in).toBe("header");
    expect(await client.gateway.mcp.rotateCredential("mc-2", { value: "rotated-token" })).toEqual({
      id: "mc-2",
      rotated: true,
    });
    expect(await client.gateway.mcp.deleteCredential("mc-2")).toEqual({ deleted: true });
    expect(await client.gateway.mcp.useManaged("fagi.search")).toEqual({ managed: true });
    expect(await client.gateway.mcp.probe({ url: "https://mcp.example.test" })).toEqual({ ok: true, tool_count: 2 });
    expect(await client.gateway.mcp.listConnections()).toEqual([{ server_id: "github" }]);
    expect(await client.gateway.mcp.disconnect("github")).toEqual({ disconnected: true });
  });

  test("connectors and accountPools CRUD", async () => {
    const { client, recorded } = makeMockClient({
      "GET /agentcc/connectors/catalog/": { body: { count: 1, results: [{ app_id: "github", connected: true }] } },
      "GET /agentcc/connectors/catalog/github/": { body: { status: true, result: { app_id: "github" } } },
      "POST /agentcc/connectors/apps/github/add/": { status: 201, body: { status: true, result: { added: true } } },
      "PUT /agentcc/connectors/apps/github/add/": { body: { status: true, result: { replaced: true } } },
      "PUT /agentcc/connectors/apps/github/part-values/": { body: { status: true, result: { updated: true } } },
      "PATCH /agentcc/connectors/apps/github/connection/": { body: { status: true, result: { scope: "org" } } },
      "DELETE /agentcc/connectors/apps/github/add/": { body: { status: true, result: { removed: true } } },
      "GET /agentcc/connectors/router/": { body: { status: true, result: { routes: [] } } },
      "GET /agentcc/connectors/parity-summary/": { body: { status: true, result: { total: 400 } } },
      "GET /agentcc/connectors/virtual-bundles/": { body: { status: true, result: { bundles: [] } } },
      "POST /agentcc/connectors/virtual-bundles/": { status: 201, body: { status: true, result: { id: "vb-1" } } },
      "GET /agentcc/account-pools/": { body: { accounts: [{ id: "acct_1", provider: "openai" }] } },
      "POST /agentcc/account-pools/": { status: 201, body: { account: { id: "acct_2" } } },
      "PATCH /agentcc/account-pools/acct_2/": { body: { account: { id: "acct_2", enabled: false } } },
      "DELETE /agentcc/account-pools/acct_2/": { body: { deleted: true, id: "acct_2" } },
      "GET /agentcc/account-pools/health/": { body: { healthy: 1 } },
      "GET /agentcc/account-pools/policy/": { body: { strategy: "round_robin" } },
      "POST /agentcc/account-pools/policy/": { body: { strategy: "least_used" } },
      "POST /agentcc/account-pools/test/": { body: { ok: true } },
      "GET /agentcc/account-pools/models/": { body: { models: ["gpt-4o"] } },
      "POST /agentcc/account-pools/models/refresh/": { body: { refreshed: true } },
      "GET /agentcc/account-pools/analytics/": { body: { requests: 12 } },
      "POST /agentcc/account-pools/acct_1/oauth/refresh/": { body: { refreshed: true } },
    });

    expect(await client.gateway.connectors.list({ category: "developer", connected: true })).toEqual({
      count: 1,
      results: [{ app_id: "github", connected: true }],
    });
    expect(recorded[recorded.length - 1].query).toEqual({ category: "developer", connected: "true" });

    expect(await client.gateway.connectors.get("github")).toEqual({ app_id: "github" });
    expect(await client.gateway.connectors.add("github", { credential: { value: "fake-token" } })).toEqual({
      added: true,
    });
    expect(await client.gateway.connectors.replaceCredential("github", { credential: { value: "fake-token-2" } })).toEqual({
      replaced: true,
    });
    expect(await client.gateway.connectors.updatePartValues("github", { org: "acme" })).toEqual({ updated: true });
    expect(await client.gateway.connectors.updateConnectionScope("github", { scope: "org" })).toEqual({ scope: "org" });
    expect(await client.gateway.connectors.remove("github")).toEqual({ removed: true });
    expect(await client.gateway.connectors.router()).toEqual({ routes: [] });
    expect(await client.gateway.connectors.paritySummary()).toEqual({ total: 400 });
    expect(await client.gateway.connectors.listVirtualBundles()).toEqual({ bundles: [] });
    expect(await client.gateway.connectors.createVirtualBundle({ name: "eng" })).toEqual({ id: "vb-1" });

    expect(await client.gateway.accountPools.list({ scope: "org", provider: "openai" })).toEqual({
      accounts: [{ id: "acct_1", provider: "openai" }],
    });
    expect(await client.gateway.accountPools.create({ provider: "anthropic", auth_type: "oauth2" })).toEqual({
      account: { id: "acct_2" },
    });
    expect(await client.gateway.accountPools.update("acct_2", { enabled: false })).toEqual({
      account: { id: "acct_2", enabled: false },
    });
    expect(await client.gateway.accountPools.delete("acct_2")).toEqual({ deleted: true, id: "acct_2" });
    expect(await client.gateway.accountPools.health()).toEqual({ healthy: 1 });
    expect(await client.gateway.accountPools.getPolicy()).toEqual({ strategy: "round_robin" });
    expect(await client.gateway.accountPools.updatePolicy({ strategy: "least_used" })).toEqual({
      strategy: "least_used",
    });
    expect(await client.gateway.accountPools.test({ account_id: "acct_1" })).toEqual({ ok: true });
    expect(await client.gateway.accountPools.models()).toEqual({ models: ["gpt-4o"] });
    expect(await client.gateway.accountPools.refreshModels()).toEqual({ refreshed: true });
    expect(await client.gateway.accountPools.analytics()).toEqual({ requests: 12 });
    expect(await client.gateway.accountPools.refreshOAuth("acct_1")).toEqual({ refreshed: true });
  });
});
