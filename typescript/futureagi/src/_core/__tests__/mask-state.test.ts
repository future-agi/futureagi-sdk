// No key list, and no key header value a request sent, is kept in the masking module once a string is masked or an
// error is built from a response. Mock fetch and synthetic credentials only.

import { maskedPlainText, maskingStateHeld, maskKnownKeys, maskSecrets } from "../mask";
import { Client, ClientConfig } from "../../platform/client";
import { errorFromResponse } from "../../platform/errors";
import type { FetchLike } from "../../platform/transport";

/** A deterministic random-looking value: no real credential, and no literal for a scanner to read as one. */
function synthetic(seed: number, length = 28, chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"): string {
  let state = seed;
  let out = "";
  for (let i = 0; i < length; i += 1) {
    state = (state * 1103515245 + 12345) % 2147483648;
    out += chars[Math.floor(state / 65536) % chars.length];
  }
  return out;
}

const PAIR = { apiKey: synthetic(511), secretKey: synthetic(533) };

describe("the masking module keeps no key after use", () => {
  test("each masking call leaves no key list behind, and masks the same way when called again", () => {
    const text = `key ${PAIR.apiKey} secret ${PAIR.secretKey}`;
    expect(maskedPlainText(text, [PAIR.apiKey, PAIR.secretKey])).toBe("key [masked] secret [masked]");
    expect(maskingStateHeld()).toBe(false);
    expect(maskSecrets(text, [PAIR.apiKey, PAIR.secretKey])).toBe("key [masked] secret [masked]");
    expect(maskingStateHeld()).toBe(false);
    expect(maskKnownKeys(text, [PAIR.apiKey, PAIR.secretKey])).toBe("key [masked] secret [masked]");
    expect(maskingStateHeld()).toBe(false);
    expect(maskKnownKeys(text, [PAIR.apiKey])).toBe(`key [masked] secret ${PAIR.secretKey}`);
    expect(maskingStateHeld()).toBe(false);
  });

  test("building an error from a response leaves no key list behind", () => {
    const body = JSON.stringify({ detail: { note: [`key ${PAIR.apiKey}`], name: ["blank"] }, code: PAIR.secretKey, type: "invalid" });
    const error = errorFromResponse(400, body, `req-${PAIR.apiKey}`, true, [PAIR.apiKey, PAIR.secretKey]);
    expect(error.detail).toEqual({ note: ["key [masked]"], name: ["blank"] });
    expect(error.code).toBe("[masked]");
    expect(maskingStateHeld()).toBe(false);
  });

  test("a failed call leaves no key list or sent key header value behind", async () => {
    const sentKey = synthetic(547, 18, "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz");
    for (const status of [401, 404, 500]) {
      const fetch: FetchLike = async () => new Response(JSON.stringify({ detail: `Unknown key ${sentKey}` }), {
        status, headers: { "content-type": "application/json", "x-request-id": `req-${PAIR.apiKey}` },
      });
      const client = new Client({
        ...PAIR, baseUrl: "https://platform.test", maxRetries: 0, fetch, customFetchReceivesKeys: true,
        defaultHeaders: { "X-Api-Key": sentKey },
      } as ClientConfig);
      let error: unknown;
      try {
        await client.request("GET", "/mask-state-probe/");
      } catch (caught) {
        error = caught;
      }
      expect(error).toBeInstanceOf(Error);
      expect(JSON.stringify(error)).not.toContain(sentKey);
      expect(maskingStateHeld()).toBe(false);
    }
  });
});
