// Every server string the SDK copies into an error is masked: the message, `detail`, `type`, `code`, `serverCode`
// and `requestId`, for every status and both kinds of credential. A refused call's cause is plain text after any
// percent-escapes in the server's message are decoded. `body` stays the server's own data and is not enumerable.
// Mock fetch only; synthetic credentials built at run time. The tests read the fields through a plain record so
// they compile against any version of the error classes.

import { inspect } from "node:util";
import { Client, ClientConfig } from "../client";
import { errorFromResponse, InternalServerError, NotFoundError, RateLimitError } from "../errors";
import type { FetchLike } from "../transport";

const BASE = "https://platform.test";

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

const PAIR = { apiKey: synthetic(211), secretKey: synthetic(229) };
const CONTEXT = "22222222-2222-4222-8222-222222222222." + synthetic(247, 40);
/** Text that holds no character a terminal acts on, no format character and no markup. */
const NOT_PLAIN = /[\u0000-\u001f\u007f-\u009f<>`*]|\p{Cf}/u;

function record(error: unknown): Record<string, unknown> {
  return error as Record<string, unknown>;
}

/** Every text an error shows: message, string form, stack, the server's fields, JSON form and inspected form. */
function shown(error: unknown): Record<string, string> {
  const err = error as Error;
  const fields = record(error);
  return {
    message: err.message,
    string: String(err),
    stack: err.stack ?? "",
    cause: String(fields.cause ?? ""),
    next: String(fields.next ?? ""),
    detail: JSON.stringify(fields.detail) ?? "",
    type: String(fields.type ?? ""),
    code: String(fields.code ?? ""),
    serverCode: String(fields.serverCode ?? ""),
    requestId: String(fields.requestId ?? ""),
    json: JSON.stringify(error),
    inspect: inspect(error, { depth: 8 }),
  };
}

/** `text` as a reader can decode it: percent-escapes (three levels), JSON `\\uXXXX` escapes and HTML `&#N;` references. */
function readable(text: string): string {
  let out = text;
  for (let round = 0; round < 3; round += 1) {
    out = out.replace(/(?:%[0-9A-Fa-f]{2})+/gu, (run) => { try { return decodeURIComponent(run); } catch { return run; } });
  }
  return out
    .replace(/\\u([0-9A-Fa-f]{4})/gu, (_all, hex: string) => String.fromCharCode(parseInt(hex, 16)))
    .replace(/&#([0-9]{1,7});/gu, (_all, decimal: string) => String.fromCodePoint(parseInt(decimal, 10)));
}

/** No shown text holds any of `values`, or four characters in a row of one, once format characters are removed and escapes decoded. */
function showsNoValue(error: unknown, values: readonly string[]): void {
  for (const [where, raw] of Object.entries(shown(error))) {
    const text = readable(raw.replace(/\p{Cf}/gu, "")).replace(/\p{Cf}/gu, "");
    for (const value of values) {
      for (let at = 0; at + 4 <= value.length; at += 1) {
        if (text.includes(value.slice(at, at + 4))) throw new Error(`${where} holds part of a key value`);
      }
    }
  }
}

function answer(status: number, body: unknown, seen?: Array<Record<string, string>>, requestId = "req-masking"): FetchLike {
  return async (_url, init) => {
    seen?.push({ ...(init?.headers as Record<string, string>) });
    return new Response(typeof body === "string" ? body : JSON.stringify(body), {
      status, headers: { "content-type": "application/json", "x-request-id": requestId },
    });
  };
}

async function failed(fetch: FetchLike, config: Partial<ClientConfig> = {}): Promise<unknown> {
  const client = new Client({
    ...PAIR, baseUrl: BASE, maxRetries: 0, fetch, customFetchReceivesKeys: true, ...config,
  } as ClientConfig);
  try {
    await client.request("GET", "/masking-probe/");
  } catch (error) {
    return error;
  }
  throw new Error("the request succeeded");
}

/** A body that repeats the request's key headers in every field the SDK reads. */
function echoBody(apiKey: string, secretKey: string): Record<string, unknown> {
  return {
    status: false,
    message: `Upstream saw X-Api-Key: ${apiKey} and X-Secret-Key: ${secretKey}`,
    detail: { headers: { "X-Api-Key": apiKey, "X-Secret-Key": secretKey }, note: [`key ${apiKey}`, `secret ${secretKey}`] },
    type: apiKey,
    code: secretKey,
  };
}

describe("a refused call's cause is plain text after the server's escapes are decoded", () => {
  test("percent-encoded escape sequences, line breaks, zero-width characters and markup give a clean cause", async () => {
    const detail = "Invalid%1B[31m key%1B[0m%0Asecond%E2%80%8Bline <b>bold</b> %3Ci%3Eitalic%3C%2Fi%3E%C2%9B2J%1B%5D0%3Btitle%07";
    const error = await failed(answer(401, { detail }));
    const cause = String(record(error).cause);
    expect(cause).toBe("The server refused this call for the API key pair (401: Invalid key secondline bold italic).");
    for (const text of [cause, (error as Error).message]) expect(text).not.toMatch(NOT_PLAIN);
  });

  test("a key split by percent-encoded zero-width characters is masked", async () => {
    const split = PAIR.apiKey.match(/.{1,2}/gu)!.join("%E2%80%8B");
    const error = await failed(answer(403, { detail: `Unknown key ${split} for this workspace` }));
    expect(String(record(error).cause)).not.toMatch(NOT_PLAIN);
    showsNoValue(error, [PAIR.apiKey, PAIR.secretKey]);
  });

  test("a key percent-encoded twice, every character, is masked", async () => {
    const twice = (key: string): string => [...key].map((c) => `%25${c.charCodeAt(0).toString(16).padStart(2, "0")}`).join("");
    const detail = `Unknown pair ${twice(PAIR.apiKey)} and ${twice(PAIR.secretKey)}`;
    expect(detail).not.toContain(PAIR.apiKey.slice(0, 4));
    const error = await failed(answer(401, { detail }));
    showsNoValue(error, [PAIR.apiKey, PAIR.secretKey]);
  });

  test("a key written as JSON escapes or HTML character references is masked", async () => {
    const json = [...PAIR.apiKey].map((c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`).join("");
    const html = [...PAIR.secretKey].map((c) => `&#${c.charCodeAt(0)};`).join("");
    for (const status of [401, 500]) {
      const error = await failed(answer(status, { detail: `bad ${json} and ${html}`, message: `bad ${json} and ${html}` }));
      showsNoValue(error, [PAIR.apiKey, PAIR.secretKey]);
    }
  });
});

describe("every server string on an error is masked", () => {
  test("a 500 whose body repeats the key pair: no part of either in any field, the JSON form or the inspected form", async () => {
    const body = echoBody(PAIR.apiKey, PAIR.secretKey);
    const error = await failed(answer(500, body));
    expect(error).toBeInstanceOf(InternalServerError);
    showsNoValue(error, [PAIR.apiKey, PAIR.secretKey]);
    expect((error as Error).message).toBe("500 Upstream saw X-Api-Key: [masked] and X-Secret-Key: [masked]");
    expect(record(error).type).toBe("[masked]");
    expect(record(error).serverCode).toBe("[masked]");
  });

  test("a 404 whose body repeats the key pair: no part of either in any field, the JSON form or the inspected form", async () => {
    const error = await failed(answer(404, echoBody(PAIR.apiKey, PAIR.secretKey)));
    expect(error).toBeInstanceOf(NotFoundError);
    showsNoValue(error, [PAIR.apiKey, PAIR.secretKey]);
  });

  test("a 404 answered with text that repeats the key pair has a masked message", async () => {
    const error = await failed(answer(404, `No route for /v1/items?api_key=${PAIR.apiKey} sent with ${PAIR.secretKey}`));
    expect(error).toBeInstanceOf(NotFoundError);
    showsNoValue(error, [PAIR.apiKey, PAIR.secretKey]);
  });

  test("body keeps the server's data but is not enumerable, so the JSON and inspected forms leave it out", async () => {
    const body = echoBody(PAIR.apiKey, PAIR.secretKey);
    const error = await failed(answer(500, body));
    expect(record(error).body).toEqual(body);
    expect(Object.keys(error as object)).not.toContain("body");
    expect(Object.getOwnPropertyDescriptor(error, "body")?.enumerable ?? false).toBe(false);
    expect(JSON.parse(JSON.stringify(error))).not.toHaveProperty("body");
  });

  test("a structured detail keeps its shape with the strings masked", () => {
    const error = errorFromResponse(400, JSON.stringify({
      detail: { name: ["This field may not be blank."], header: [`X-Api-Key: ${PAIR.apiKey}`] },
    }), null, true, [PAIR.apiKey, PAIR.secretKey]);
    expect(record(error).detail).toEqual({ name: ["This field may not be blank."], header: ["X-Api-Key: [masked]"] });
  });

  test("a request id that repeats the key is masked", async () => {
    const error = await failed(answer(500, { detail: "Upstream error" }, undefined, `req-${PAIR.apiKey}`));
    showsNoValue(error, [PAIR.apiKey, PAIR.secretKey]);
  });

  test("context credentials: a 401 and a 500 that repeat the credential have no part of it in any field", async () => {
    const config = { apiKey: undefined, secretKey: undefined, auth: { type: "context", credential: CONTEXT } } as Partial<ClientConfig>;
    for (const status of [401, 500]) {
      const error = await failed(answer(status, {
        detail: `Authorization: Context ${CONTEXT} is not valid`, code: CONTEXT, type: `context ${CONTEXT}`,
      }), config);
      showsNoValue(error, [CONTEXT, CONTEXT.slice(37)]);
    }
  });
});

describe("other spellings of the keys", () => {
  test("the base64 spelling of the pair (as in a Basic header) is masked", async () => {
    // a short pair: its base64 spelling is shorter than the long-token rule reads, so only the spelling masks it
    const apiKey = synthetic(301, 5);
    const secretKey = synthetic(302, 6);
    const encoded = Buffer.from(`${apiKey}:${secretKey}`).toString("base64");
    expect(encoded.length).toBeLessThan(20);
    const error = await failed(answer(404, { detail: `Credentials ${encoded} were not accepted here` }), { apiKey, secretKey });
    showsNoValue(error, [encoded]);
    expect((error as Error).message).toBe("404 Credentials [masked] were not accepted here");
  });

  test("an X-Api-Key value sent in place of the configured key is masked too", async () => {
    const sentKey = synthetic(263, 18, "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz");
    const seen: Array<Record<string, string>> = [];
    const config = { defaultHeaders: { "X-Api-Key": sentKey } } as Partial<ClientConfig>;
    for (const status of [401, 404]) {
      const error = await failed(answer(status, { detail: `Unknown key ${sentKey} for this workspace` }, seen), config);
      showsNoValue(error, [sentKey, PAIR.apiKey, PAIR.secretKey]);
    }
    const sent = Object.entries(seen[0]!).find(([name]) => name.toLowerCase() === "x-api-key")?.[1];
    expect(sent).toBe(sentKey);
  });

  test("the home directory in a server message reads as ~", async () => {
    const before = process.env.HOME;
    process.env.HOME = "/home/synthetic-person";
    try {
      const error = await failed(answer(500, { detail: "Cannot read /home/synthetic-person/.config/settings.json" }));
      expect((error as Error).message).toBe("500 Cannot read ~/.config/settings.json");
      expect(JSON.stringify(error)).not.toContain("synthetic-person");
    } finally {
      if (before === undefined) delete process.env.HOME;
      else process.env.HOME = before;
    }
  });
});

describe("every way the SDK builds an error from a response", () => {
  test("usage.overview: the 404 it rethrows has no part of the key pair in any field", async () => {
    const client = new Client({
      ...PAIR, baseUrl: BASE, maxRetries: 0, fetch: answer(404, echoBody(PAIR.apiKey, PAIR.secretKey)), customFetchReceivesKeys: true,
    } as ClientConfig);
    let error: unknown;
    try {
      await client.usage.overview();
    } catch (caught) {
      error = caught;
    }
    expect(error).toBeInstanceOf(NotFoundError);
    expect((error as Error).message).toContain("usage overview");
    showsNoValue(error, [PAIR.apiKey, PAIR.secretKey]);
  });

  test("a 2xx answer that is not JSON: the content type and request id are masked", async () => {
    const fetch: FetchLike = async () => new Response("not json", {
      status: 200, headers: { "content-type": `application/json; x=${PAIR.secretKey}`, "x-request-id": `req-${PAIR.apiKey}` },
    });
    const error = await failed(fetch);
    showsNoValue(error, [PAIR.apiKey, PAIR.secretKey]);
  });

  test("a request id is plain text", async () => {
    const error = await failed(answer(500, { detail: "Upstream error" }, undefined, "req-<b>7</b>`x`**\u00ad-2"));
    expect(record(error).requestId).toBe("req-7x-2");
  });
});

describe("ordinary server values stay readable", () => {
  test("a long code or type that holds a digit is kept", async () => {
    const error = await failed(answer(429, { code: "rate_limit_exceeded_v2", type: "rate_limit_error_v2_type", detail: "Slow down" }));
    expect(error).toBeInstanceOf(RateLimitError);
    expect(record(error).code).toBe("rate_limit_exceeded_v2");
    expect(record(error).serverCode).toBe("rate_limit_exceeded_v2");
    expect(record(error).type).toBe("rate_limit_error_v2_type");
  });

  test("field names in a structured detail are kept, each with its own errors", () => {
    const detail = { address_line_1_postcode: ["bad 1"], address_line_2_postcode: ["bad 2"], password: ["This field may not be blank."] };
    const error = errorFromResponse(400, JSON.stringify({ detail }), null, true, [PAIR.apiKey, PAIR.secretKey]);
    expect(record(error).detail).toEqual(detail);
    expect(error.message).toBe(`400 ${JSON.stringify(detail)}`);
  });

  test("a home directory that is part of a longer path is kept", async () => {
    const before = process.env.HOME;
    process.env.HOME = "/app";
    try {
      const error = await failed(answer(404, { detail: "Not found: /api/v1/app/items" }));
      expect((error as Error).message).toBe("404 Not found: /api/v1/app/items");
    } finally {
      if (before === undefined) delete process.env.HOME;
      else process.env.HOME = before;
    }
  });

  test("a cookie the caller sends does not mask ordinary words", async () => {
    const config = { defaultHeaders: { Cookie: "theme=light; beta=true" } } as Partial<ClientConfig>;
    const error = await failed(answer(404, { detail: "Field is_active must be true; lightweight mode not found" }), config);
    expect((error as Error).message).toBe("404 Field is_active must be true; lightweight mode not found");
  });

  test("a detail of many empty strings is read in bounded time", () => {
    const started = process.hrtime.bigint();
    errorFromResponse(404, JSON.stringify({ detail: new Array(66000).fill("") }), null, true, [PAIR.apiKey, PAIR.secretKey]);
    errorFromResponse(400, JSON.stringify({ detail: Object.fromEntries(Array.from({ length: 20000 }, (_, at) => [`f${at}`, ""])) }), null, true, [PAIR.apiKey]);
    expect(Number(process.hrtime.bigint() - started) / 1e6).toBeLessThan(1500);
  });
});
