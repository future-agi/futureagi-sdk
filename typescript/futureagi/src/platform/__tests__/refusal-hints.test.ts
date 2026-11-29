// What a refused platform call tells the user: which keys are missing, and what to check after a 401 or 403.
// The message is the refusal's cause, then " Next: " and the step to take.
// Mock fetch only; synthetic credentials built at run time; no message may carry a key or header value.

import { MissingAuthError } from "../../utils/errors";
import { Client, ClientConfig } from "../client";
import { APIError, AuthenticationError, NotFoundError, PermissionDeniedError, WrongRegionError } from "../errors";
import type { FetchLike } from "../transport";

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
const KEY = synthetic(3);
const SECRET = synthetic(7);
const TOKEN = "11111111-1111-4111-8111-111111111111." + synthetic(13, 40);
const PREFIX = "The platform Client was not created because";
const NEXT = "Set FI_API_KEY and FI_SECRET_KEY, or pass apiKey and secretKey to the platform Client.";
const HINT = "Check FI_API_KEY and FI_SECRET_KEY, or the apiKey and secretKey options of the platform Client.";
const REFUSED = "The server refused this call for the API key pair";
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
    expect(err.message).toBe(`${PREFIX} FI_API_KEY (apiKey) and FI_SECRET_KEY (secretKey) are not set. Next: ${NEXT}`);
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
    expect(err.message).toBe(`${PREFIX} FI_SECRET_KEY (secretKey) is not set. Next: ${NEXT}`);
    noValues(err);
  });

  test("only the API key missing, secret from the environment: names FI_API_KEY alone", () => {
    process.env.FI_SECRET_KEY = SECRET;
    const error = construct({ fetch: ok, customFetchReceivesKeys: true });
    expect(error).toBeInstanceOf(MissingAuthError);
    const err = error as MissingAuthError;
    expect(err.missingApiKey).toBe(true);
    expect(err.missingSecretKey).toBe(false);
    expect(err.message).toBe(`${PREFIX} FI_API_KEY (apiKey) is not set. Next: ${NEXT}`);
    noValues(err);
  });

  test("an empty key counts as missing", () => {
    const error = construct({ apiKey: "", secretKey: SECRET, fetch: ok, customFetchReceivesKeys: true });
    expect(error).toBeInstanceOf(MissingAuthError);
    expect((error as MissingAuthError).message).toBe(`${PREFIX} FI_API_KEY (apiKey) is not set. Next: ${NEXT}`);
    noValues(error);
  });

  test("no request is attempted", () => {
    const calls: string[] = [];
    construct({ fetch: async url => (calls.push(url), ok(url, {})), customFetchReceivesKeys: true });
    expect(calls).toEqual([]);
  });
});

describe("refused calls", () => {
  test("401: AuthenticationError with the server message in the cause, then what to check", async () => {
    const body = { detail: "Invalid API key or secret key" };
    const error = await refused(answer(401, body));
    expect(error).toBeInstanceOf(AuthenticationError);
    const err = error as AuthenticationError;
    expect(err.message).toBe(`${REFUSED} (401: Invalid API key or secret key). Next: ${HINT}`);
    expect(err.status).toBe(401);
    expect(err.body).toEqual(body);
    expect(err.requestId).toBe("req-hint");
    noValues(err);
  });

  test("a server message with trailing spaces and a full stop is trimmed inside the cause", async () => {
    const error = await refused(answer(403, { status: false, message: "Forbidden.  " }));
    expect((error as APIError).message).toBe(`${REFUSED} (403: Forbidden). Next: ${HINT}`);
    noValues(error);
  });

  test("403: PermissionDeniedError gets the same next step", async () => {
    const error = await refused(answer(403, { status: false, message: "Forbidden." }));
    expect(error).toBeInstanceOf(PermissionDeniedError);
    expect((error as APIError).message).toBe(`${REFUSED} (403: Forbidden). Next: ${HINT}`);
    noValues(error);
  });

  test("401 without a JSON body still names what to check", async () => {
    const error = await refused(answer(401, "unauthorized"));
    expect(error).toBeInstanceOf(AuthenticationError);
    expect((error as APIError).message).toBe(`${REFUSED} (401). Next: ${HINT}`);
    noValues(error);
  });

  test("a server message that names the settings stays in the cause; the next step is the same", async () => {
    const error = await refused(answer(401, { message: `Denied. ${HINT}` }));
    expect((error as APIError).message).toBe(`${REFUSED} (401: Denied; ${HINT.slice(0, -1)}). Next: ${HINT}`);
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
