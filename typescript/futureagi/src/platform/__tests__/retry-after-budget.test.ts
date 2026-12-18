import { Client, RateLimitError } from "../index";
import { withIdempotencyKey } from "../transport";

const KEYS = {
  apiKey: "synthetic-key",
  secretKey: "synthetic-secret",
  baseUrl: "https://api.futureagi.test",
};

describe("Platform transport Retry-After wait budget", () => {
  test("surfaces 429 immediately when Retry-After exceeds wait budget instead of retrying early", async () => {
    const calls: string[] = [];
    const fetch = async (url: string) => {
      calls.push(url);
      return new Response(JSON.stringify({ detail: "cooldown" }), {
        status: 429,
        headers: { "content-type": "application/json", "Retry-After": "120" },
      });
    };

    const client = new Client({ ...KEYS, maxRetries: 2, fetch });
    const started = Date.now();
    await expect(
      client.request(
        "POST",
        "/simulate/agents/scan/",
        { body: { kind: "github", repository: "example/agent" } },
        withIdempotencyKey(undefined, "scan-key"),
      ),
    ).rejects.toBeInstanceOf(RateLimitError);

    expect(calls).toHaveLength(1);
    expect(Date.now() - started).toBeLessThan(2000);
  });

  test("retries 429 when Retry-After is within wait budget", async () => {
    const calls: string[] = [];
    const fetch = async (url: string) => {
      calls.push(url);
      if (calls.length === 1) {
        return new Response(JSON.stringify({ detail: "short" }), {
          status: 429,
          headers: { "content-type": "application/json", "Retry-After": "0" },
        });
      }
      return new Response(JSON.stringify({ status: true, result: { ok: true } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    };

    const client = new Client({ ...KEYS, maxRetries: 2, fetch });
    const res = await client.request(
      "POST",
      "/simulate/agents/scan/",
      { body: { kind: "github", repository: "example/agent" } },
      withIdempotencyKey(undefined, "scan-key"),
    );
    expect(res).toEqual({ ok: true });
    expect(calls).toHaveLength(2);
  });
});
