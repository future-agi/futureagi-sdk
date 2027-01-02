import { inspect } from "node:util";
import { AxiosError, AxiosHeaders } from "axios";
import { APIKeyAuth, sanitizeAxiosError } from "../api/auth";
import { Client } from "../platform/client";
import { DEFAULT_TIMEOUT } from "../utils/constants";
import { KnowledgeBase } from "../kb/client";

describe("Pre-launch security & reliability regressions", () => {
  test("DEFAULT_TIMEOUT is 60_000 ms (not 200 ms)", () => {
    expect(DEFAULT_TIMEOUT).toBeGreaterThanOrEqual(30_000);
    expect(DEFAULT_TIMEOUT).toBe(60_000);
  });

  test("sanitizeAxiosError redacts credential headers and hides request", () => {
    const apiCanary = "fi_ak_CANARY_SECRET_111111";
    const secretCanary = "fi_sk_CANARY_SECRET_222222";
    const headers = new AxiosHeaders({
      "X-Api-Key": apiCanary,
      "X-Secret-Key": secretCanary,
      Authorization: `Bearer ${secretCanary}`,
      "Content-Type": "application/json",
    });
    const err = new AxiosError(
      "timeout",
      "ECONNABORTED",
      { headers, url: "https://api.futureagi.com/test" } as any,
      { socket: { secret: secretCanary } },
    );
    sanitizeAxiosError(err);

    const json = JSON.stringify(err);
    const inspected = inspect(err, { depth: 5 });
    expect(json).not.toContain(apiCanary);
    expect(json).not.toContain(secretCanary);
    expect(inspected).not.toContain(apiCanary);
    expect(inspected).not.toContain(secretCanary);
    expect(err.code).toBe("ECONNABORTED");
  });

  test("APIKeyAuth and Platform Client hide keys in inspect and JSON.stringify", () => {
    const apiCanary = "fi_ak_CLIENT_CANARY_333333";
    const secretCanary = "fi_sk_CLIENT_CANARY_444444";

    const legacy = new APIKeyAuth({ fiApiKey: apiCanary, fiSecretKey: secretCanary });
    expect(JSON.stringify(legacy)).not.toContain(apiCanary);
    expect(JSON.stringify(legacy)).not.toContain(secretCanary);
    expect(inspect(legacy)).not.toContain(apiCanary);
    expect(inspect(legacy)).not.toContain(secretCanary);

    const platform = new Client({
      apiKey: apiCanary,
      secretKey: secretCanary,
      baseUrl: "https://api.futureagi.com",
    });
    expect(JSON.stringify(platform)).not.toContain(apiCanary);
    expect(JSON.stringify(platform)).not.toContain(secretCanary);
    expect(inspect(platform)).not.toContain(apiCanary);
    expect(inspect(platform)).not.toContain(secretCanary);
  });

  test("APIKeyAuth and Platform Client show their other settings in inspect and JSON.stringify", () => {
    const legacy = new APIKeyAuth({ fiApiKey: "ak", fiSecretKey: "sk", fiBaseUrl: "https://unused", timeout: 12_345, retryAttempts: 4, retryDelay: 77 });
    expect(inspect(legacy)).toBe(
      'APIKeyAuth(baseUrl="https://unused", apiKey=[REDACTED], secretKey=[REDACTED], timeout=12345, retryAttempts=4, retryDelay=77)',
    );
    expect(JSON.parse(JSON.stringify(legacy))).toEqual({
      baseUrl: "https://unused", hasApiKey: true, hasSecretKey: true, timeout: 12_345, retryAttempts: 4, retryDelay: 77,
    });

    const platform = new Client({
      apiKey: "ak",
      secretKey: "sk",
      baseUrl: "https://me:url-canary@unused",
      workspaceId: "ws-1",
      timeout: 12_345,
      maxRetries: 4,
      defaultHeaders: { "X-Team": "header-canary" },
    });
    expect(inspect(platform)).toBe('Client(baseUrl="https://[REDACTED]@unused", workspaceId="ws-1", timeout=12345, maxRetries=4)');
    expect(JSON.parse(JSON.stringify(platform))).toMatchObject({
      apiKey: "[REDACTED]", secretKey: "[REDACTED]", baseUrl: "https://[REDACTED]@unused", workspaceId: "ws-1", timeout: 12_345, maxRetries: 4,
      defaultHeaders: { "X-Team": "[REDACTED]" },
    });
  });

  test("Platform Client rejects '.' and '..' path segments", async () => {
    const client = new Client({
      apiKey: "ak",
      secretKey: "sk",
      baseUrl: "https://api.futureagi.com",
      fetch: (async () => new Response("{}")) as any,
    });
    await expect(
      client.request("GET", "/v1/items/{id}", { path: { id: ".." } }),
    ).rejects.toThrow(/must not be/);
    await expect(
      client.request("GET", "/v1/items/{id}", { path: { id: "." } }),
    ).rejects.toThrow(/must not be/);
  });

  test("new KnowledgeBase(name) does not trigger unhandledRejection when lookup fails", async () => {
    let unhandled = false;
    const listener = () => {
      unhandled = true;
    };
    process.on("unhandledRejection", listener);
    try {
      const kb = new KnowledgeBase("nonexistent-kb", {
        fiApiKey: "ak",
        fiSecretKey: "sk",
        fiBaseUrl: "http://127.0.0.1:1",
        allowInsecureHttp: true,
        timeout: 100,
      });
      await new Promise((r) => setTimeout(r, 250));
      expect(kb.kb).toBeUndefined();
      expect(unhandled).toBe(false);
      await kb.close();
    } finally {
      process.off("unhandledRejection", listener);
    }
  });
});
