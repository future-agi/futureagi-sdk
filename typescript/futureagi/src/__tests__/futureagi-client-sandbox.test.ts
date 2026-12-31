import http from "node:http";
import { inspect } from "node:util";
import {
  FutureAGIClient,
  Sandbox,
  SandboxError,
  SandboxConnectionError,
  CommandIncompleteError,
  CommandFailedError,
} from "../index";
import { FutureAGIClient as SubFutureAGIClient, Sandbox as SubSandbox } from "../sandbox";

describe("FutureAGIClient and Sandbox exports", () => {
  test("exports FutureAGIClient and Sandbox from root and ./sandbox subpath", () => {
    expect(FutureAGIClient).toBe(SubFutureAGIClient);
    expect(Sandbox).toBe(SubSandbox);
    expect(new SandboxConnectionError("conn")).toBeInstanceOf(SandboxError);
    expect(new CommandIncompleteError("inc")).toBeInstanceOf(SandboxError);
    expect(new CommandFailedError("fail")).toBeInstanceOf(SandboxError);
  });

  test("hosted FutureAGIClient creates a sandbox, runs commands.run, and deletes", async () => {
    const calls: Array<{ url: string; method: string; body?: string; headers: Record<string, string> }> = [];
    const mockFetch = async (input: string | URL, init?: RequestInit): Promise<Response> => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const headers = (init?.headers ?? {}) as Record<string, string>;
      const body = typeof init?.body === "string" ? init.body : undefined;
      calls.push({ url, method, body, headers });

      if (method === "POST" && url.endsWith("/workspace/sandboxes")) {
        return new Response(JSON.stringify({ sandbox: { id: "sbx_ts_1", name: "hello" } }), {
          status: 201,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (method === "POST" && url.endsWith("/workspace/sandboxes/sbx_ts_1/exec")) {
        return new Response(JSON.stringify({ stdout: "hello ts\n", stderr: "", exitCode: 0 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (method === "DELETE" && url.endsWith("/workspace/sandboxes/sbx_ts_1")) {
        return new Response(JSON.stringify({ id: "sbx_ts_1", deleted: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ detail: "not found" }), { status: 404 });
    };

    const client = new FutureAGIClient({
      apiKey: "test-key",
      secretKey: "test-secret",
      platformBaseUrl: "http://127.0.0.1:8787/omega/api",
      fetch: mockFetch,
    });

    const sbx = await client.sandboxes.create({ body: { name: "hello" } });
    expect(sbx).toBeInstanceOf(Sandbox);
    expect(sbx.id).toBe("sbx_ts_1");

    const res = await sbx.commands.run("echo hello ts");
    expect(res.stdout).toBe("hello ts\n");
    expect(res.exitCode).toBe(0);

    await sbx.close();
    expect(calls).toHaveLength(3);
    expect(JSON.parse(calls[0].body ?? "{}")).toEqual({ name: "hello" });
    expect(calls[2].method).toBe("DELETE");
  });

  test("self-hosted FutureAGIClient enforces allowCustomBaseUrl and sends Bearer token", async () => {
    expect(
      () =>
        new FutureAGIClient({
          platformBaseUrl: "https://ee.example.internal:8787",
          platformToken: "tok_selfhost_ts",
        }),
    ).toThrow(/allowCustomBaseUrl/);

    let capturedHeaders: Record<string, string> = {};
    const mockFetch = async (_input: string | URL, init?: RequestInit): Promise<Response> => {
      capturedHeaders = (init?.headers ?? {}) as Record<string, string>;
      return new Response(JSON.stringify({ sandbox: { id: "sbx_ts_sh_1", status: "running" } }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    };

    const client = new FutureAGIClient({
      platformBaseUrl: "https://ee.example.internal:8787",
      platformToken: "tok_selfhost_ts",
      workspaceId: "ws_ts",
      organizationId: "org_ts",
      allowCustomBaseUrl: true,
      fetch: mockFetch,
    });

    const sbx = await client.sandboxes.connect("sbx_ts_sh_1");
    expect(sbx.id).toBe("sbx_ts_sh_1");
    expect(capturedHeaders.Authorization).toBe("Bearer tok_selfhost_ts");
    expect(capturedHeaders["x-omega-workspace"]).toBe("ws_ts");
    expect(capturedHeaders["x-omega-org"]).toBe("org_ts");
  });

  describe("where a platformToken goes", () => {
    const servers: http.Server[] = [];
    const listen = async (handler: http.RequestListener): Promise<string> => {
      const server = http.createServer(handler);
      servers.push(server);
      await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
      return `http://127.0.0.1:${(server.address() as { port: number }).port}`;
    };
    afterEach(() => {
      for (const server of servers.splice(0)) {
        server.closeAllConnections();
        server.close();
      }
    });

    test("plain http to another machine needs allowInsecureHttp", async () => {
      const fetched: string[] = [];
      const config = {
        platformBaseUrl: "http://ee.example.internal:8787",
        platformToken: "tok",
        allowCustomBaseUrl: true,
        fetch: async (input: string | URL) => {
          fetched.push(String(input));
          return new Response(JSON.stringify({ sandboxes: [] }), { status: 200 });
        },
      };
      const refused = new FutureAGIClient(config).sandboxes;
      await expect(refused.list()).rejects.toMatchObject({ code: "insecure_http_origin" });
      await expect(refused.connect("sb")).rejects.toMatchObject({ code: "insecure_http_origin" });
      expect(fetched).toEqual([]);

      await new FutureAGIClient({ ...config, allowInsecureHttp: true }).sandboxes.list();
      expect(fetched).toHaveLength(1);
    });

    test("a redirect within the server is followed for a read, not for a write, and not for ever", async () => {
      const seen: string[] = [];
      const base = await listen((req, res) => {
        seen.push(`${req.method} ${req.url} ${req.headers.authorization}`);
        if (req.url!.includes("/loop") || !req.url!.endsWith("/")) {
          res.writeHead(308, { location: `${req.url}${req.url!.includes("/loop") ? "" : "/"}` }).end();
        } else {
          res.end(JSON.stringify({ sandboxes: [] }));
        }
      });
      const { sandboxes } = new FutureAGIClient({ platformBaseUrl: base, platformToken: " tok\n" });
      expect(await sandboxes.list()).toEqual({ sandboxes: [] });
      expect(seen).toEqual(["GET /workspace/sandboxes Bearer tok", "GET /workspace/sandboxes/ Bearer tok"]);

      seen.length = 0;
      await expect(sandboxes.create({})).rejects.toThrow("redirect, which is not followed");
      expect(seen).toHaveLength(1);

      seen.length = 0;
      const looping = new FutureAGIClient({ platformBaseUrl: `${base}/loop`, platformToken: "tok" });
      await expect(looping.sandboxes.list()).rejects.toThrow("redirect, which is not followed");
      expect(seen).toHaveLength(6);
    });

    test("a header value that cannot be sent is refused before the request, and only the header is named", async () => {
      const fetch = jest.fn();
      for (const [name, config] of [
        ["Authorization", { platformToken: "sekret\nvalue" }],
        ["X-Gateway-Token", { platformToken: "tok", extraHeaders: { "X-Gateway-Token": "sekret\nvalue" } }],
        ["X-Gateway-Token", { platformToken: "tok", extraHeaders: { "X-Gateway-Token": "sekret \u2713" } }],
      ] as const) {
        const client = new FutureAGIClient({ platformBaseUrl: "http://127.0.0.1:9", fetch, ...config });
        const error = await client.sandboxes.list().catch((e) => e);
        expect(error).toBeInstanceOf(SandboxError);
        expect(error.message).toContain(`header '${name}'`);
        expect(inspect(error, { depth: null })).not.toContain("sekret");
      }
      expect(fetch).not.toHaveBeenCalled();
    });

    test("a printed client shows no credentials", async () => {
      const base = await listen((req, res) => res.end(JSON.stringify({ seen: `${req.headers.authorization} ${req.headers["x-gateway-token"]}` })));
      const client = new FutureAGIClient({ platformBaseUrl: base, platformToken: "sekret-1", extraHeaders: { "X-Gateway-Token": "sekret-2" } });
      expect(await client.sandboxes.list()).toEqual({ seen: "Bearer sekret-1 sekret-2" });
      expect(inspect(client, { depth: null })).not.toContain("sekret");
      expect(JSON.stringify(client)).not.toContain("sekret");
    });

    test.each([Infinity, 2 ** 31, 0, 1500.5])("a timeout of %p does not end a call at once", async (timeout) => {
      const base = await listen((_req, res) => void setTimeout(() => res.end(JSON.stringify({ sandboxes: [] })), 50));
      const client = new FutureAGIClient({ platformBaseUrl: base, platformToken: "tok", timeout });
      expect(await client.sandboxes.list()).toEqual({ sandboxes: [] });
    });

    test.each([301, 302, 307, 308])("a %i to another origin is not followed", async (status) => {
      let reached = 0;
      const other = await listen((_req, res) => {
        reached++;
        res.end("{}");
      });
      const base = await listen((_req, res) => {
        res.writeHead(status, { location: `${other}/x` });
        res.end();
      });
      const client = new FutureAGIClient({
        platformBaseUrl: base,
        platformToken: "tok",
        extraHeaders: { "X-Gateway-Token": "gw" },
      });
      await expect(client.sandboxes.list()).rejects.toThrow("redirect, which is not followed");
      expect(reached).toBe(0);
    });

    test("the client's timeout ends a call, and it is a SandboxConnectionError", async () => {
      const base = await listen(() => undefined);
      const client = new FutureAGIClient({ platformBaseUrl: base, platformToken: "tok", timeout: 100 });
      await expect(client.sandboxes.list()).rejects.toBeInstanceOf(SandboxConnectionError);
    });
  });

  test("a server that cannot be reached is a SandboxConnectionError", async () => {
    const client = new FutureAGIClient({ apiKey: "k", secretKey: "s", baseUrl: "http://127.0.0.1:1", maxRetries: 0 });
    await expect(client.sandboxes.connect("sb")).rejects.toBeInstanceOf(SandboxConnectionError);
  });
});
