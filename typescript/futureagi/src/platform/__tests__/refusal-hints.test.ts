// What a refused platform call tells the user: which keys are missing, and what to check after a 401 or 403.
// Mock fetch only; synthetic credentials; no message may carry a key or header value.

import { MissingAuthError } from "../../utils/errors";
import { Client, ClientConfig } from "../client";
import { APIError, AuthenticationError, NotFoundError, PermissionDeniedError, WrongRegionError } from "../errors";
import type { FetchLike } from "../transport";

const BASE = "https://platform.test";
const KEY = "synthetic-hint-api-key-value";
const SECRET = "synthetic-hint-secret-key-value";
const TOKEN = "11111111-1111-4111-8111-111111111111." + "synthetic-hint-".repeat(4);
const PREFIX = "pass apiKey and secretKey, or set FI_API_KEY and FI_SECRET_KEY";
const HINT = "Check FI_API_KEY and FI_SECRET_KEY, or the apiKey and secretKey options of the platform Client.";
const SECRETS = [KEY, SECRET, TOKEN];

const ok: FetchLike = async () => new Response(JSON.stringify({ status: true, result: {} }), { status: 200 });

function answer(status: number, body: unknown): FetchLike {
  return async () => new Response(typeof body === "string" ? body : JSON.stringify(body), {
    status, headers: { "content-type": "application/json", "x-request-id": "req-hint" },
  });
}

function noValues(error: unknown): void {
  const err = error as Error & { getMessage?: () => string };
  const texts = [err.message, String(err), err.stack ?? "", err.getMessage?.() ?? ""];
  for (const text of texts) for (const value of SECRETS) expect(text).not.toContain(value);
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
    apiKey: KEY, secretKey: SECRET, baseUrl: BASE, maxRetries: 0, fetch, customFetchReceivesKeys: true, ...config,
  } as ClientConfig);
  try {
    await client.request("GET", "/hint-probe/");
  } catch (error) {
    return error;
  }
  throw new Error("the request succeeded");
}

describe("missing keys", () => {
  const env = { ...process.env };
  beforeEach(() => {
    delete process.env.FI_API_KEY;
    delete process.env.FI_SECRET_KEY;
  });
  afterEach(() => {
    process.env = { ...env };
  });

  test("no key at all: MissingAuthError naming both variables and both options", () => {
    const error = construct({ fetch: ok, customFetchReceivesKeys: true });
    expect(error).toBeInstanceOf(MissingAuthError);
    expect(error).toBeInstanceOf(Error);
    const err = error as MissingAuthError;
    expect(err.name).toBe("MissingAuthError");
    expect(err.missingApiKey).toBe(true);
    expect(err.missingSecretKey).toBe(true);
    expect(err.message.startsWith(PREFIX)).toBe(true);
    expect(err.message).toBe(`${PREFIX}. Missing: FI_API_KEY (apiKey) and FI_SECRET_KEY (secretKey).`);
    expect(err.getMessage()).toBe(err.message);
    expect(String(err)).toContain(err.message);
    expect(err.getErrorCode()).toBe("MISSING_FI_CLIENT_AUTHENTICATION");
  });

  test("only the secret key missing: names FI_SECRET_KEY alone, not the given key", () => {
    const error = construct({ apiKey: KEY, fetch: ok, customFetchReceivesKeys: true });
    expect(error).toBeInstanceOf(MissingAuthError);
    const err = error as MissingAuthError;
    expect(err.missingApiKey).toBe(false);
    expect(err.missingSecretKey).toBe(true);
    expect(err.message).toBe(`${PREFIX}. Missing: FI_SECRET_KEY (secretKey).`);
    noValues(err);
  });

  test("only the API key missing, secret from the environment: names FI_API_KEY alone", () => {
    process.env.FI_SECRET_KEY = SECRET;
    const error = construct({ fetch: ok, customFetchReceivesKeys: true });
    expect(error).toBeInstanceOf(MissingAuthError);
    const err = error as MissingAuthError;
    expect(err.missingApiKey).toBe(true);
    expect(err.missingSecretKey).toBe(false);
    expect(err.message).toBe(`${PREFIX}. Missing: FI_API_KEY (apiKey).`);
    noValues(err);
  });

  test("an empty key counts as missing", () => {
    const error = construct({ apiKey: "", secretKey: SECRET, fetch: ok, customFetchReceivesKeys: true });
    expect(error).toBeInstanceOf(MissingAuthError);
    expect((error as MissingAuthError).message).toBe(`${PREFIX}. Missing: FI_API_KEY (apiKey).`);
    noValues(error);
  });

  test("no request is attempted", () => {
    const calls: string[] = [];
    construct({ fetch: async url => (calls.push(url), ok(url, {})), customFetchReceivesKeys: true });
    expect(calls).toEqual([]);
  });
});

describe("refused calls", () => {
  test("401: AuthenticationError with the server message, then what to check", async () => {
    const body = { detail: "Invalid API key or secret key" };
    const error = await refused(answer(401, body));
    expect(error).toBeInstanceOf(AuthenticationError);
    const err = error as AuthenticationError;
    expect(err.message).toBe(`401 Invalid API key or secret key. ${HINT}`);
    expect(err.status).toBe(401);
    expect(err.body).toEqual(body);
    expect(err.requestId).toBe("req-hint");
    noValues(err);
  });

  test("a server message with trailing spaces gets one separator before the hint", async () => {
    const error = await refused(answer(403, { status: false, message: "Forbidden.  " }));
    expect((error as APIError).message).toBe(`403 Forbidden. ${HINT}`);
    noValues(error);
  });

  test("403: PermissionDeniedError gets the same hint", async () => {
    const error = await refused(answer(403, { status: false, message: "Forbidden." }));
    expect(error).toBeInstanceOf(PermissionDeniedError);
    expect((error as APIError).message).toBe(`403 Forbidden. ${HINT}`);
    noValues(error);
  });

  test("401 without a JSON body still names what to check", async () => {
    const error = await refused(answer(401, "unauthorized"));
    expect(error).toBeInstanceOf(AuthenticationError);
    expect((error as APIError).message).toBe(`401 HTTP 401. ${HINT}`);
    noValues(error);
  });

  test("a server message that already carries the hint is not repeated", async () => {
    const error = await refused(answer(401, { message: `Denied. ${HINT}` }));
    expect((error as APIError).message).toBe(`401 Denied. ${HINT}`);
  });

  test("the wrong_region 403 keeps its own remedy", async () => {
    const error = await refused(answer(403, { error: "wrong_region" }));
    expect(error).toBeInstanceOf(WrongRegionError);
    expect((error as APIError).message).not.toContain(HINT);
  });

  test("context credentials: no API key hint", async () => {
    const error = await refused(answer(401, { detail: "Invalid context credential" }), {
      apiKey: undefined, secretKey: undefined, auth: { type: "context", credential: TOKEN },
    } as Partial<ClientConfig>);
    expect(error).toBeInstanceOf(AuthenticationError);
    expect((error as APIError).message).toBe("401 Invalid context credential");
    noValues(error);
  });

  test.each([[404, NotFoundError], [400, APIError], [500, APIError]] as const)("%s: no hint", async (status, kind) => {
    const error = await refused(answer(status, { detail: "nope" }));
    expect(error).toBeInstanceOf(kind);
    expect((error as APIError).message).toBe(`${status} nope`);
  });
});
