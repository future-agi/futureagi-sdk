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
});
