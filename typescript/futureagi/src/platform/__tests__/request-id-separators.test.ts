// A request id the server sends is read like the other server strings: a known key split by a soft hyphen or a C1
// control character, which plain-text reading removes, leaves no part of the key in `requestId`. Mock fetch and
// synthetic credentials only.

import { Client, ClientConfig } from "../client";
import { errorFromResponse } from "../errors";
import type { FetchLike } from "../transport";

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

const PAIR = { apiKey: synthetic(411), secretKey: synthetic(433) };
const SEPARATORS = { "soft hyphen": "\u00ad", "next line (C1)": "\u0085", "CSI (C1)": "\u009b" };

/** `key` with `separator` after every two characters. */
function split(key: string, separator: string): string {
  return key.match(/.{1,2}/gu)!.join(separator);
}

/** Fails when `text`, with the separators and format characters removed, holds `key` or eight of its characters in a row. */
function holdsNoKeyPart(text: string, key: string): void {
  const bare = text.replace(/[\u0080-\u009f]|\p{Cf}/gu, "");
  expect(bare).not.toContain(key);
  for (let at = 0; at + 8 <= key.length; at += 1) {
    if (bare.includes(key.slice(at, at + 8))) throw new Error(`requestId ${JSON.stringify(bare)} holds part of the key`);
  }
}

describe("a request id with a key split by a character plain-text reading removes", () => {
  for (const [name, separator] of Object.entries(SEPARATORS)) {
    test(`split by ${name}: built from a response, no part of the key is in requestId`, () => {
      for (const key of [PAIR.apiKey, PAIR.secretKey]) {
        const error = errorFromResponse(500, JSON.stringify({ detail: "Upstream error" }), `req-${split(key, separator)}`, true, [
          PAIR.apiKey, PAIR.secretKey,
        ]);
        expect(typeof error.requestId).toBe("string");
        holdsNoKeyPart(error.requestId!, key);
      }
    });

    test(`split by ${name}: sent in the x-request-id header, no part of the key is in requestId`, async () => {
      const fetch: FetchLike = async () => new Response(JSON.stringify({ detail: "Upstream error" }), {
        status: 500, headers: { "content-type": "application/json", "x-request-id": `req-${split(PAIR.apiKey, separator)}` },
      });
      const client = new Client({ ...PAIR, baseUrl: "https://platform.test", maxRetries: 0, fetch, customFetchReceivesKeys: true } as ClientConfig);
      let error: unknown;
      try {
        await client.request("GET", "/request-id-probe/");
      } catch (caught) {
        error = caught;
      }
      const requestId = (error as { requestId?: unknown }).requestId;
      expect(typeof requestId).toBe("string");
      holdsNoKeyPart(requestId as string, PAIR.apiKey);
      holdsNoKeyPart(JSON.stringify(error), PAIR.apiKey);
    });
  }

  test("an ordinary request id that shares no four characters with a key is kept as sent", () => {
    const keys = ["test-key", "test-secret", "0123456789abcdef0123456789abcdef"];
    for (const id of ["usage-request", "req-tes-1", "9876543210fedcba-0123", "2f1c9a7e-5b3d-4c8e-9f60-0123fe4567ab"]) {
      expect(errorFromResponse(500, JSON.stringify({ detail: "Upstream error" }), id, true, keys).requestId).toBe(id);
    }
  });

  test("a request id that shares four or more characters with a key is masked whole", () => {
    const keys = ["test-key", "test-secret", "0123456789abcdef0123456789abcdef"];
    for (const id of ["test-request", "req-test-1", "req-0123456789abcdef0123456789abcdef", "req-01234567x", "012345678-9abcdef0"]) {
      expect(errorFromResponse(500, "{}", id, true, keys).requestId).toBe("[masked]");
    }
  });

  test("an ordinary request id is kept as sent", () => {
    for (const id of ["req-masking", "r1", "2f1c9a7e-5b3d-4c8e-9f60-1a2b3c4d5e6f"]) {
      const error = errorFromResponse(500, JSON.stringify({ detail: "Upstream error" }), id, true, [PAIR.apiKey, PAIR.secretKey]);
      expect(error.requestId).toBe(id);
    }
  });
});
