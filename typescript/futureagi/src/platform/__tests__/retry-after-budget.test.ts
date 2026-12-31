import { Client, RateLimitError } from "../index";
import { type RequestOptions, withIdempotencyKey } from "../transport";

/** A client whose server answers `status` with `retryAfter` for `failures` times, then 200; `sent` holds the time of each request. */
function busyServer(status: number, retryAfter: string, failures: number) {
  const sent: number[] = [];
  const client = new Client({
    apiKey: "synthetic-key",
    secretKey: "synthetic-secret",
    baseUrl: "https://api.futureagi.test",
    fetch: async () => {
      sent.push(Date.now());
      return sent.length > failures
        ? Response.json({ status: true, result: { ok: true } })
        : Response.json({ detail: "slow down" }, { status, headers: { "Retry-After": retryAfter } });
    },
  });
  return { client, sent };
}

describe("a Retry-After of the server", () => {
  beforeEach(() => jest.useFakeTimers());
  afterEach(() => jest.useRealTimers());

  const scanKey = () => withIdempotencyKey(undefined, "scan-key");
  test.each<[string, number, string, number, RequestOptions | undefined]>([
    ["GET", 429, "0", 0, undefined],
    ["GET", 429, "31", 31, undefined],
    ["GET", 503, "60", 60, undefined],
    ["PUT", 429, "45", 45, undefined],
    ["GET", 429, "3600", 60, undefined],
    ["POST", 429, "120", 60, scanKey()],
  ])("%s after %i with %s s is sent again after %i s", async (method, status, retryAfter, seconds, options) => {
    const { client, sent } = busyServer(status, retryAfter, 1);
    const answer = client.request(method, "/simulate/agents/scan/", {}, options);
    await jest.advanceTimersByTimeAsync(seconds * 1000);
    expect(await answer).toEqual({ ok: true });
    expect(sent[1]! - sent[0]!).toBe(seconds * 1000);
  });

  test("the error of the server comes after the last try", async () => {
    const { client, sent } = busyServer(429, "45", 9);
    const failure = client.request("GET", "/x/").catch((error: unknown) => error);
    await jest.advanceTimersByTimeAsync(90_000);
    expect(await failure).toBeInstanceOf(RateLimitError);
    expect(sent).toHaveLength(3);
  });

  test("a create without a key that the server knows is sent once", async () => {
    const { client, sent } = busyServer(429, "45", 1);
    await expect(client.request("POST", "/x/", { body: {} })).rejects.toBeInstanceOf(RateLimitError);
    expect(sent).toHaveLength(1);
  });
});
