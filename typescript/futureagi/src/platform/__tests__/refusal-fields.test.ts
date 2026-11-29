// The missing-keys and rejected-keys refusals carry kind, code, cause, next and retryable; the message is
// `cause + " Next: " + next`. Mock fetch only; synthetic credentials built at run time; no field may hold any
// part of a key or header value. The tests read the fields through a plain record so they compile against any
// version of the error classes.

import { MissingAuthError } from "../../utils/errors";
import { Client, ClientConfig } from "../client";
import {
  APIError, AuthenticationError, InternalServerError, PermissionDeniedError, WrongRegionError, errorFromResponse,
} from "../errors";
import type { FetchLike } from "../transport";

const KEYS_MISSING = "SDK_AUTH_KEYS_MISSING";
const KEYS_REJECTED = "SDK_AUTH_KEYS_REJECTED";
const MISSING_NEXT = "Set FI_API_KEY and FI_SECRET_KEY, or pass apiKey and secretKey to the platform Client.";
const REJECTED_NEXT = "Check FI_API_KEY and FI_SECRET_KEY, or the apiKey and secretKey options of the platform Client.";
const FIELDS = ["kind", "code", "cause", "next", "retryable"] as const;
// the house list of words kept out of user-facing text, stored rot13-encoded
const AVOIDED = ["arire", "whfg", "abj", "nyjnlf", "svkrq", "svk", "yrnx", "cerivbhfyl", "hapunatrq", "ab ybatre"].map(rot13);

const BASE = "https://platform.test";
/** A deterministic random-looking value: no real credential, and no literal for a scanner to read as one. */
function synthetic(seed: number, length = 28): string {
  const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789";
  let state = seed;
  let out = "";
  for (let i = 0; i < length; i += 1) {
    state = (state * 1103515245 + 12345) % 2147483648;
    out += chars[Math.floor(state / 65536) % chars.length];
  }
  return out;
}
const PAIR = { apiKey: synthetic(11), secretKey: synthetic(29) };
const TOKEN = "11111111-1111-4111-8111-111111111111." + synthetic(47, 40);
const VALUES = [PAIR.apiKey, PAIR.secretKey, TOKEN];

function rot13(text: string): string {
  return text.replace(/[a-z]/g, (c) => String.fromCharCode(((c.charCodeAt(0) - 97 + 13) % 26) + 97));
}

function record(error: unknown): Record<string, unknown> {
  return error as Record<string, unknown>;
}

function words(text: string): number {
  return text.split(/\s+/).filter(Boolean).length;
}

/** No field, message, string form or stack holds a key value, or any four characters in a row of one. */
function holdsNoValue(error: unknown): void {
  const err = error as Error;
  const fields = record(error);
  const texts = [err.message, String(err), err.stack ?? "", String(fields.cause ?? ""), String(fields.next ?? ""),
    JSON.stringify(FIELDS.map((name) => fields[name]))];
  for (const text of texts) {
    for (const value of VALUES) {
      expect(text).not.toContain(value);
      for (let at = 0; at + 4 <= value.length; at += 1) expect(text).not.toContain(value.slice(at, at + 4));
    }
  }
}

function hasShape(error: unknown, code: string): Record<string, unknown> {
  const fields = record(error);
  expect(fields.kind).toBe("auth");
  expect(fields.code).toBe(code);
  expect(fields.retryable).toBe(false);
  expect((error as Error).message).toBe(`${fields.cause} Next: ${fields.next}`);
  for (const name of ["cause", "next"]) {
    const text = fields[name];
    expect(typeof text).toBe("string");
    const sentence = text as string;
    expect(sentence).toBe(sentence.trim());
    expect(sentence.length).toBeGreaterThan(0);
    expect(words(sentence)).toBeLessThanOrEqual(40);
    expect(sentence).not.toMatch(/[\u0000-\u001f\u007f-\u009f<>`*]/);
    expect(sentence).toMatch(/[.!?]$/);
    expect(sentence.slice(0, -1)).not.toMatch(/[.!?] /);
    const lower = ` ${sentence.toLowerCase().replace(/[^a-z_']+/g, " ")} `;
    for (const word of AVOIDED) expect(lower).not.toContain(` ${word} `);
  }
  holdsNoValue(error);
  return fields;
}

function isReadOnly(error: unknown): void {
  const fields = record(error);
  for (const name of FIELDS) {
    const before = fields[name];
    expect(() => { fields[name] = "changed"; }).toThrow(TypeError);
    expect(fields[name]).toBe(before);
  }
}

function hasNoRefusalFields(error: unknown): void {
  const fields = record(error);
  expect(fields.code).not.toBe(KEYS_MISSING);
  expect(fields.code).not.toBe(KEYS_REJECTED);
  for (const name of ["kind", "next", "retryable"]) expect(name in fields).toBe(false);
  expect(fields.cause).toBeUndefined();
}

/** The cause of a keyed 401 whose body is `{detail}`, built without a network call. */
function causeOf(detail: unknown, keys: readonly string[] = [PAIR.apiKey, PAIR.secretKey], status = 401): string {
  const error = errorFromResponse(status, JSON.stringify({ detail }), null, true, keys as string[]);
  hasShape(error, KEYS_REJECTED);
  return String(record(error).cause);
}

const ok: FetchLike = async () => new Response(JSON.stringify({ status: true, result: {} }), { status: 200 });

function answer(status: number, body: unknown, seen?: Array<Record<string, string>>): FetchLike {
  return async (_url, init) => {
    seen?.push({ ...(init?.headers as Record<string, string>) });
    return new Response(typeof body === "string" ? body : JSON.stringify(body), {
      status, headers: { "content-type": "application/json", "x-request-id": "req-refusal" },
    });
  };
}

function construct(config: ClientConfig): unknown {
  try {
    new Client(config);
  } catch (error) {
    return error;
  }
  throw new Error("the client was constructed");
}

async function refused(fetch: FetchLike, config: Partial<ClientConfig> = {}): Promise<unknown> {
  const client = new Client({
    ...PAIR, baseUrl: BASE, maxRetries: 0, fetch, customFetchReceivesKeys: true, ...config,
  } as ClientConfig);
  try {
    await client.request("GET", "/refusal-probe/");
  } catch (error) {
    return error;
  }
  throw new Error("the request succeeded");
}

describe("missing keys: SDK_AUTH_KEYS_MISSING", () => {
  const env = { ...process.env };
  beforeEach(() => {
    delete process.env.FI_API_KEY;
    delete process.env.FI_SECRET_KEY;
  });
  afterEach(() => {
    process.env = { ...env };
  });

  test("no key: the fields name both variables and both options, and the class keeps its fields", () => {
    const error = construct({ fetch: ok, customFetchReceivesKeys: true });
    expect(error).toBeInstanceOf(MissingAuthError);
    expect(error).toBeInstanceOf(Error);
    const fields = hasShape(error, KEYS_MISSING);
    expect(fields.cause).toBe(
      "The platform Client was not created because FI_API_KEY (apiKey) and FI_SECRET_KEY (secretKey) are not set.");
    expect(fields.next).toBe(MISSING_NEXT);
    const err = error as MissingAuthError;
    expect(err.name).toBe("MissingAuthError");
    expect([err.missingApiKey, err.missingSecretKey]).toEqual([true, true]);
    expect(err.getErrorCode()).toBe("MISSING_FI_CLIENT_AUTHENTICATION");
    expect(err.getMessage()).toBe(err.message);
    expect(String(err)).toContain(err.message);
    isReadOnly(error);
  });

  test("secret only: the cause names FI_API_KEY alone; the next step is the same", () => {
    const error = construct({ secretKey: PAIR.secretKey, fetch: ok, customFetchReceivesKeys: true });
    expect(error).toBeInstanceOf(MissingAuthError);
    const fields = hasShape(error, KEYS_MISSING);
    expect(fields.cause).toBe("The platform Client was not created because FI_API_KEY (apiKey) is not set.");
    expect(fields.next).toBe(MISSING_NEXT);
    expect([(error as MissingAuthError).missingApiKey, (error as MissingAuthError).missingSecretKey]).toEqual([true, false]);
  });

  test("API key only, from the environment: the cause names FI_SECRET_KEY alone", () => {
    process.env.FI_API_KEY = PAIR.apiKey;
    const error = construct({ fetch: ok, customFetchReceivesKeys: true });
    const fields = hasShape(error, KEYS_MISSING);
    expect(fields.cause).toBe("The platform Client was not created because FI_SECRET_KEY (secretKey) is not set.");
    expect(fields.next).toBe(MISSING_NEXT);
  });

  test("the fields are enumerable, so a structured log of the error carries them", () => {
    const error = construct({ fetch: ok, customFetchReceivesKeys: true });
    const logged = JSON.parse(JSON.stringify(error)) as Record<string, unknown>;
    for (const name of FIELDS) expect(logged[name]).toEqual(record(error)[name]);
  });
});

describe("rejected keys: SDK_AUTH_KEYS_REJECTED", () => {
  test("401: AuthenticationError with the server's message in cause and the settings to check in next", async () => {
    const body = { status: false, type: "authentication_error", code: "not_authenticated", detail: "Invalid API key or secret key" };
    const error = await refused(answer(401, body));
    expect(error).toBeInstanceOf(AuthenticationError);
    expect(error).toBeInstanceOf(APIError);
    const fields = hasShape(error, KEYS_REJECTED);
    expect(fields.cause).toBe("The server refused this call for the API key pair (401: Invalid API key or secret key).");
    expect(fields.next).toBe(REJECTED_NEXT);
    const err = error as AuthenticationError;
    expect([err.status, err.body, err.requestId, err.type]).toEqual([401, body, "req-refusal", "authentication_error"]);
    expect(fields.serverCode).toBe("not_authenticated");
    isReadOnly(error);
  });

  test("403: PermissionDeniedError with the same code and next step", async () => {
    const error = await refused(answer(403, { status: false, message: "You do not have permission." }));
    expect(error).toBeInstanceOf(PermissionDeniedError);
    expect(error).not.toBeInstanceOf(WrongRegionError);
    const fields = hasShape(error, KEYS_REJECTED);
    expect(fields.cause).toBe("The server refused this call for the API key pair (403: You do not have permission).");
    expect(fields.next).toBe(REJECTED_NEXT);
    expect((error as APIError).status).toBe(403);
    isReadOnly(error);
  });

  test("401 without a JSON body: the cause names the status alone", async () => {
    const error = await refused(answer(401, "unauthorized"));
    expect(error).toBeInstanceOf(AuthenticationError);
    const fields = hasShape(error, KEYS_REJECTED);
    expect(fields.cause).toBe("The server refused this call for the API key pair (401).");
    expect(fields.next).toBe(REJECTED_NEXT);
    expect((error as APIError).body).toBe("unauthorized");
  });

  test("explicit api_key auth is a keyed call too", async () => {
    const error = await refused(answer(401, { detail: "Invalid API key or secret key" }), {
      apiKey: undefined, secretKey: undefined, auth: { type: "api_key", ...PAIR },
    } as Partial<ClientConfig>);
    hasShape(error, KEYS_REJECTED);
  });

  test("every 401 and 403 gets the same code and next step, whatever the server says", async () => {
    const answers: Array<[number, unknown]> = [
      [401, { detail: "No such API key" }], [401, { detail: "Secret key does not match" }], [401, { detail: "Key revoked" }],
      [403, { detail: "Key expired" }], [403, { message: "Organization suspended" }], [401, ""], [403, { error: "other" }],
    ];
    const seen = new Set<string>();
    for (const [status, body] of answers) {
      const fields = hasShape(await refused(answer(status, body)), KEYS_REJECTED);
      seen.add(`${fields.code} ${fields.next} ${fields.retryable} ${fields.kind}`);
    }
    expect([...seen]).toEqual([`${KEYS_REJECTED} ${REJECTED_NEXT} false auth`]);
  });

  test("a long server message is cut so the cause stays within 40 words", async () => {
    const error = await refused(answer(401, { detail: Array.from({ length: 80 }, (_, i) => `word${i}`).join(" ") }));
    const fields = hasShape(error, KEYS_REJECTED);
    expect(fields.cause).toMatch(/^The server refused this call for the API key pair \(401: word0 word1 .*\.\.\.\)\.$/);
  });
});

describe("the server's message is masked and plain", () => {
  test("a 401 body that repeats the request's key and secret gives no part of either in message, cause or next", async () => {
    const seen: Array<Record<string, string>> = [];
    const detail = `Invalid key ${PAIR.apiKey} with secret ${PAIR.secretKey}; key starts ${PAIR.apiKey.slice(0, 6)}, `
      + `ends ${PAIR.secretKey.slice(-5)}, encoded ${encodeURIComponent(PAIR.apiKey)}`;
    const error = await refused(answer(401, { detail }, seen));
    expect(seen.length).toBe(1);
    const sent = Object.entries(seen[0]!).filter(([name]) => /^x-(api|secret)-key$/i.test(name)).map(([, value]) => value);
    expect(sent.sort()).toEqual([PAIR.apiKey, PAIR.secretKey].sort());
    const fields = hasShape(error, KEYS_REJECTED);
    expect(fields.cause).toContain("Invalid key [masked] with secret [masked]");
    expect(fields.next).toBe(REJECTED_NEXT);
    for (const text of [(error as Error).message, String(fields.cause), String(fields.next)]) {
      for (const value of sent) expect(text).not.toContain(value);
    }
  });

  test("a 403 body that repeats the key in a header line, a URL and a query is masked", async () => {
    const detail = `X-Api-Key: ${PAIR.apiKey} at https://user:${PAIR.secretKey}@platform.test/v1/?api_key=${PAIR.apiKey}&page=2`;
    const error = await refused(answer(403, { detail }));
    const fields = hasShape(error, KEYS_REJECTED);
    expect(fields.cause).toContain("https://[masked]@platform.test/v1/?api_key=[masked]&page=2");
  });

  test("secret-shaped text the server sends is masked even when it is not this call's key", async () => {
    const other = synthetic(83, 32);
    const detail = `Bearer ${other} rejected; token=${synthetic(97, 12)}; https://admin:${synthetic(5, 10)}@host.test/`;
    const error = await refused(answer(401, { detail }));
    const fields = hasShape(error, KEYS_REJECTED);
    const cause = String(fields.cause);
    expect(cause).not.toContain(other);
    expect(cause).toContain("Bearer [masked] rejected");
    expect(cause).toContain("token=[masked]");
    expect(cause).toContain("https://[masked]@host.test/");
  });

  test("terminal control sequences in the server's message are stripped", async () => {
    const detail = "\u001b[31mInvalid\u001b[0m key\u0007 \u001b]8;;https://evil.test\u0007click\u001b]8;;\u0007 \u009b2Jhere\u001b]0;title\u001b\\";
    const error = await refused(answer(401, { detail }));
    const fields = hasShape(error, KEYS_REJECTED);
    expect(fields.cause).toBe("The server refused this call for the API key pair (401: Invalid key click here).");
    for (const text of [(error as Error).message, String(fields.cause)]) {
      expect(text).not.toMatch(/[\u001b\u0007\u009b\u009d]/);
      expect(text).not.toContain("evil.test");
    }
  });

  test("markup and line breaks in the server's message become plain text on one line", async () => {
    const error = await refused(answer(403, { detail: "<html><b>Forbidden</b>\n\r\n  for this\tkey</html>" }));
    const fields = hasShape(error, KEYS_REJECTED);
    expect(fields.cause).toBe("The server refused this call for the API key pair (403: Forbidden for this key).");
  });
});

describe("calls that are not key refusals keep their own messages", () => {
  test("the wrong_region 403 carries no SDK_AUTH code and no refusal fields", async () => {
    const error = await refused(answer(403, { error: "wrong_region" }));
    expect(error).toBeInstanceOf(WrongRegionError);
    expect((error as WrongRegionError).code).toBe("wrong_region");
    expect((error as Error).message).toContain("wrong_region");
    hasNoRefusalFields(error);
  });

  test("context credentials: a 401 carries no SDK_AUTH code and keeps the server's code and message", async () => {
    const error = await refused(answer(401, { detail: "Invalid context credential", code: "bad_context" }), {
      apiKey: undefined, secretKey: undefined, auth: { type: "context", credential: TOKEN },
    } as Partial<ClientConfig>);
    expect(error).toBeInstanceOf(AuthenticationError);
    expect((error as APIError).message).toBe("401 Invalid context credential");
    expect((error as APIError).code).toBe("bad_context");
    hasNoRefusalFields(error);
    holdsNoValue(error);
  });

  test("context credentials: a 403 carries no SDK_AUTH code", async () => {
    const error = await refused(answer(403, { detail: "Grant missing" }), {
      apiKey: undefined, secretKey: undefined, auth: { type: "context", credential: TOKEN },
    } as Partial<ClientConfig>);
    expect(error).toBeInstanceOf(PermissionDeniedError);
    expect((error as APIError).message).toBe("403 Grant missing");
    hasNoRefusalFields(error);
  });

  test("a 500 whose text says refused stays an ordinary error without the refusal fields", async () => {
    const error = await refused(answer(500, { detail: "Key refused: access denied, invalid API key" }));
    expect(error).toBeInstanceOf(InternalServerError);
    expect(error).not.toBeInstanceOf(AuthenticationError);
    expect(error).not.toBeInstanceOf(PermissionDeniedError);
    expect((error as APIError).message).toBe("500 Key refused: access denied, invalid API key");
    hasNoRefusalFields(error);
  });

  test("errorFromResponse without key auth builds no refusal for 401", () => {
    const error = errorFromResponse(401, JSON.stringify({ detail: "refused" }), null, false);
    expect(error).toBeInstanceOf(AuthenticationError);
    expect(error.message).toBe("401 refused");
    hasNoRefusalFields(error);
  });
});

describe("the cause is one plain sentence whatever the server sends", () => {
  test("sentence breaks inside the server's message are joined with semicolons", () => {
    expect(causeOf("Invalid key. Contact your administrator to get a new one!")).toBe(
      "The server refused this call for the API key pair (401: Invalid key; Contact your administrator to get a new one).");
  });

  test("Markdown marks are removed and a link keeps its text and target", () => {
    expect(causeOf("Use `fi keys rotate` or see **docs**; [Docs](https://docs.test/auth) # explain a < b")).toBe(
      "The server refused this call for the API key pair (401: Use fi keys rotate or see docs; Docs (https://docs.test/auth) explain a b).");
  });

  test("structured field errors read as names and messages", () => {
    expect(causeOf({ non_field_errors: ["Invalid API key", "Try another"] })).toBe(
      "The server refused this call for the API key pair (401: non_field_errors: Invalid API key; Try another).");
  });

  test("zero-width, soft hyphen and bidi characters are removed", () => {
    expect(causeOf("In\u200bvalid\u00ad key\u2060 \u202edenied")).toBe(
      "The server refused this call for the API key pair (401: Invalid key denied).");
  });

  test("a very long server message is read in bounded time", () => {
    const started = process.hrtime.bigint();
    causeOf(".".repeat(200000) + "x");
    causeOf(". ".repeat(100000) + "x");
    causeOf("a".repeat(200000));
    expect(Number(process.hrtime.bigint() - started) / 1e6).toBeLessThan(2000);
  });
});

describe("no part of a key survives, however the server writes it", () => {
  const key = PAIR.apiKey;
  const cases: Array<[string, string]> = [
    ["split by zero-width spaces", key.match(/.{1,3}/g)!.join("\u200b")],
    ["split by markup tags", key.match(/.{1,3}/g)!.join("<i></i>")],
    ["in full-width letters", [...key].map((c) => String.fromCharCode(c.charCodeAt(0) + 0xfee0)).join("")],
    ["upper-cased", key.toUpperCase()],
    ["a three-character prefix", `starts ${key.slice(0, 3)}`],
    ["a three-character suffix", `ends ${key.slice(-3)}`],
    ["percent-encoded in a URL", `redirect=https%3A%2F%2Fadmin%3A${key}%40db.test`],
  ];
  test.each(cases)("%s", (_name, detail) => {
    const cause = causeOf(`Rejected ${detail} here`);
    expect(cause).toContain("Rejected");
    expect(cause.toLowerCase()).not.toContain(key.slice(0, 3).toLowerCase());
    expect(cause.toLowerCase()).not.toContain(key.slice(-3).toLowerCase());
  });

  test("a short key is masked too", () => {
    const cause = causeOf("key abc1234 unknown", ["abc1234", PAIR.secretKey]);
    expect(cause).not.toContain("abc1234");
    expect(cause).not.toContain("abc");
  });
});

describe("secret-shaped text in the server's message is masked", () => {
  const cases: Array<[string, string, string]> = [
    ["an Authorization line with a Bearer token", "Authorization: Bearer hunter2hunter", "hunter2"],
    ["an Authorization line with Basic credentials", "Authorization: Basic YWRtaW46c2VjcmV0", "YWRtaW46"],
    ["an Authorization line with another scheme", "Authorization: ApiKey s3cr3t-value", "s3cr3t"],
    ["a cookie line", "Cookie: sid hunter22", "hunter22"],
    ["JSON-quoted credential names", '{"password":"hunter22x","client_secret":"abcXYZqq"}', "hunter22x"],
    ["JSON-quoted client secret", '{"client_secret":"abcXYZqq"}', "abcXYZqq"],
    ["scheme-relative user info", "//admin:hunter22@db.test/", "hunter22"],
    ["user info split by a tag", "https://<b>admin:hunter22</b>@db.test/", "hunter22"],
    ["passphrase", "passphrase=correct-horse", "correct-horse"],
    ["pass", "pass=hunter22", "hunter22"],
    ["auth", "auth=hunter22", "hunter22"],
    ["pw", "pw=hunter22", "hunter22"],
    ["key", "key=hunter22", "hunter22"],
  ];
  test.each(cases)("%s", (_name, detail, secret) => {
    expect(causeOf(detail)).not.toContain(secret);
  });

  test("an ordinary word after Token is kept", () => {
    expect(causeOf("Token expired")).toBe("The server refused this call for the API key pair (401: Token expired).");
  });
});

describe("the SDK's own words do not depend on the key", () => {
  test.each([["secretKey-dev-01"], ["my-platform-key9"], ["Client42abcdefgh"], ["Xq7optionsZ81kd"], ["0because7d9e1c42"]])(
    "a key holding %s gives the same next step and the same SDK wording", (value) => {
      for (const status of [401, 403]) {
        const error = errorFromResponse(status, JSON.stringify({ detail: "Invalid key" }), null, true, [value, PAIR.secretKey]);
        const fields = record(error);
        expect(fields.code).toBe(KEYS_REJECTED);
        expect(fields.next).toBe(REJECTED_NEXT);
        expect(fields.cause).toBe(`The server refused this call for the API key pair (${status}: Invalid key).`);
      }
    });

  test("a key in the environment does not change the missing-keys refusal", () => {
    const saved = { ...process.env };
    try {
      delete process.env.FI_API_KEY;
      process.env.FI_SECRET_KEY = "0becafe-platform-Client";
      const error = construct({ fetch: ok, customFetchReceivesKeys: true });
      const fields = record(error);
      expect(fields.cause).toBe("The platform Client was not created because FI_API_KEY (apiKey) is not set.");
      expect(fields.next).toBe(MISSING_NEXT);
    } finally {
      process.env = saved;
    }
  });
});
