// A request id that shares a run of four or more characters with a known key is shown as "[masked]", whole. That holds
// when the key is cut into pieces shorter than eight characters (by a soft hyphen or by a kept separator), and when a
// hex key is echoed in hex chunks. UUIDs, other hex ids and ordinary ids that share no four-character run with a key
// stay readable. Mock fetch and synthetic credentials only, built at run time.

import { inspect } from "node:util";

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

const HEX = "0123456789abcdef";
const PAIR = { apiKey: synthetic(611), secretKey: synthetic(633) };
const HEX_KEY = synthetic(655, 32, HEX);
const BODY = JSON.stringify({ detail: "Upstream error" });

/** `text` cut into pieces of `size` characters. */
function chunks(text: string, size: number): string[] {
  return text.match(new RegExp(`.{1,${size}}`, "gu"))!;
}

/** Whether `text` holds `size` characters of `key` in a row, compared in lower case with the separators kept and removed. */
function holdsRun(text: string, key: string, size: number): boolean {
  const forms = (value: string): string[] => [value.toLowerCase(), value.toLowerCase().replace(/[^a-z0-9]/gu, "")];
  for (const read of forms(text.replace(/[\u0080-\u009f]|\p{Cf}/gu, ""))) {
    for (const known of forms(key)) {
      for (let at = 0; at + size <= known.length; at += 1) {
        if (read.includes(known.slice(at, at + size))) return true;
      }
    }
  }
  return false;
}

/** Every place an error shows its request id. */
function surfaces(error: Error & { requestId: string | null }): string[] {
  return [error.requestId ?? "", String(error), JSON.stringify(error), inspect(error, { depth: 5 })];
}

function expectNoKeyRun(error: Error & { requestId: string | null }, keys: string[]): void {
  for (const text of surfaces(error)) {
    for (const key of keys) expect(holdsRun(text, key, 4)).toBe(false);
  }
}

function build(requestId: string, keys: string[] = [PAIR.apiKey, PAIR.secretKey]) {
  return errorFromResponse(500, BODY, requestId, true, keys);
}

describe("a request id with a key cut into pieces shorter than eight characters", () => {
  test("the test keys share no four-character run with the ordinary ids", () => {
    for (const key of [PAIR.apiKey, PAIR.secretKey]) {
      expect(holdsRun("test-request", key, 4)).toBe(false);
      expect(holdsRun("req-masking", key, 4)).toBe(false);
    }
  });

  test("seven characters, a soft hyphen, and the rest of the key", () => {
    for (const key of [PAIR.apiKey, PAIR.secretKey]) {
      const error = build(`${key.slice(0, 7)}\u00ad${key.slice(7)}`);
      expect(error.requestId).toBe("[masked]");
      expectNoKeyRun(error, [key]);
    }
  });

  for (const separator of [".", "-", "_"]) {
    test(`seven-character chunks joined by "${separator}"`, () => {
      for (const key of [PAIR.apiKey, PAIR.secretKey]) {
        const error = build(`req-${chunks(key, 7).join(separator)}`);
        expect(error.requestId).toBe("[masked]");
        expectNoKeyRun(error, [key]);
      }
    });
  }

  test("seven-character chunks joined by a soft hyphen and a separator", () => {
    const error = build(chunks(PAIR.apiKey, 7).join(".\u00ad"));
    expect(error.requestId).toBe("[masked]");
    expectNoKeyRun(error, [PAIR.apiKey]);
  });

  test("a hex key echoed in seven-character hex chunks", () => {
    const error = build(chunks(HEX_KEY, 7).join("-"), [HEX_KEY]);
    expect(error.requestId).toBe("[masked]");
    expectNoKeyRun(error, [HEX_KEY]);
  });

  test("a four-character run of a key in an otherwise ordinary id", () => {
    const error = build(`req-${PAIR.apiKey.slice(10, 14)}-1`);
    expect(error.requestId).toBe("[masked]");
    expectNoKeyRun(error, [PAIR.apiKey]);
  });

  test("a key taken from FI_API_KEY in the environment counts as known", () => {
    const saved = process.env.FI_API_KEY;
    process.env.FI_API_KEY = PAIR.apiKey;
    try {
      const error = build(`${PAIR.apiKey.slice(0, 7)}\u00ad${PAIR.apiKey.slice(7)}`, []);
      expect(error.requestId).toBe("[masked]");
      expectNoKeyRun(error, [PAIR.apiKey]);
    } finally {
      if (saved === undefined) delete process.env.FI_API_KEY;
      else process.env.FI_API_KEY = saved;
    }
  });

  test("sent in the x-request-id header, the id is masked whole", async () => {
    const fetch: FetchLike = async () => new Response(BODY, {
      status: 500, headers: { "content-type": "application/json", "x-request-id": chunks(PAIR.apiKey, 7).join(".") },
    });
    const client = new Client({ ...PAIR, baseUrl: "https://platform.test", maxRetries: 0, fetch, customFetchReceivesKeys: true } as ClientConfig);
    let error: unknown;
    try {
      await client.request("GET", "/request-id-probe/");
    } catch (caught) {
      error = caught;
    }
    expect((error as { requestId?: unknown }).requestId).toBe("[masked]");
    expectNoKeyRun(error as Error & { requestId: string | null }, [PAIR.apiKey]);
  });
});

describe("a request id that shares no four-character run with a key", () => {
  test("a UUID stays readable", () => {
    for (const id of ["2f1c9a7e-5b3d-4c8e-9f60-1a2b3c4d5e6f", "2F1C9A7E-5B3D-4C8E-9F60-1A2B3C4D5E6F"]) {
      const error = build(id);
      expect(error.requestId).toBe(id);
      expect(JSON.stringify(error)).toContain(id);
    }
  });

  test("a UUID or hex id with a short run in common with a hex key stays readable", () => {
    const keys = ["0123456789abcdef0123456789abcdef"];
    for (const id of ["9876543210fedcba-0123", "2f1c9a7e-5b3d-4c8e-9f60-0123fe4567ab", "0123456-f9876543"]) {
      expect(build(id, keys).requestId).toBe(id);
    }
  });

  test("a hex id that holds eight characters of a hex key is masked whole", () => {
    const error = build(`2f1c9a7e-${HEX_KEY.slice(5, 13)}-4c8e`, [HEX_KEY]);
    expect(error.requestId).toBe("[masked]");
  });

  test("an ordinary id stays readable", () => {
    for (const id of ["test-request", "req-masking", "r1", "request_id.42"]) {
      const error = build(id);
      expect(error.requestId).toBe(id);
      expect(String(JSON.stringify(error))).toContain(id);
    }
  });
});
