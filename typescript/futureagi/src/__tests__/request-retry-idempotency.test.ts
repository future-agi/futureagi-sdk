// Which failures HttpClient.request sends again.
//
// A request whose method is not GET, HEAD, OPTIONS, PUT or DELETE (POST, PATCH) can start work on the server that the
// server finishes, and bills, after the client gave up on it. Such a request is sent again only when it provably never
// reached a server: a connection that failed before any byte was written (codes ECONNREFUSED, ENOTFOUND, EAI_AGAIN) on
// its first hop. A timeout, a reset, any answer (any status), an error of the response handling, and any failure after a
// redirect hop are passed on after one attempt. GET, PUT and DELETE are retried as before.
//
// No connection is made: the client's axios instance gets an adapter function of the test's (as in
// plain-http-key-guard.test.ts), which counts each request it is handed and answers or fails as the case says. The base
// URL is https and the requests carry no key, so the client hands every request to that function.

/* eslint-disable @typescript-eslint/no-explicit-any */
import { AxiosError } from "axios";

import { HttpClient, ResponseHandler } from "../api/auth";
import { HttpMethod } from "../api/types";
import { ServiceUnavailableError } from "../utils/errors";

jest.setTimeout(30_000);

const BASE_URL = "https://retry-target.futureagi.com";

const ENV_NAMES = [
  "HTTP_PROXY",
  "HTTPS_PROXY",
  "ALL_PROXY",
  "NO_PROXY",
  "http_proxy",
  "https_proxy",
  "all_proxy",
  "no_proxy",
  "npm_config_https_proxy",
  "npm_config_http_proxy",
  "npm_config_proxy",
  "npm_config_no_proxy",
  "FI_ALLOW_INSECURE_HTTP",
];
let savedEnv = new Map<string, string | undefined>();

beforeEach(() => {
  savedEnv = new Map(ENV_NAMES.map((name) => [name, process.env[name]]));
  for (const name of ENV_NAMES) delete process.env[name];
});
afterEach(() => {
  for (const [name, value] of savedEnv) {
    if (value === undefined) delete process.env[name];
    else process.env[name] = value;
  }
});

// --- the adapter function --------------------------------------------------------------------------------------------

/** One step of the script: an answer with this status (and headers), or an axios error with this code and no response. */
type Step = { status: number; headers?: Record<string, string> } | { code: string };

interface Scripted {
  client: HttpClient;
  /** The requests handed to the adapter function: method and URL. */
  sent: Array<{ method: string; url: string }>;
}

/**
 * An HttpClient with `retryAttempts` 3 (unless `config` says otherwise) and a 10 ms retry delay, whose adapter function
 * takes the steps in turn; the last step repeats once the script is used up.
 */
function scripted(steps: Step[], config: Record<string, unknown> = {}): Scripted {
  const client = new HttpClient({ baseUrl: BASE_URL, retryAttempts: 3, retryDelay: 10, timeout: 5_000, ...config } as any);
  const sent: Array<{ method: string; url: string }> = [];
  (client as any)._axiosInstance.defaults.adapter = async (cfg: any) => {
    sent.push({ method: String(cfg.method).toUpperCase(), url: String(cfg.url) });
    const step = steps[Math.min(sent.length - 1, steps.length - 1)];
    if ("code" in step) {
      throw new AxiosError(`scripted failure ${step.code}`, step.code, cfg);
    }
    return {
      data: step.status < 400 ? { status: true, result: {} } : { message: `status ${step.status}` },
      status: step.status,
      statusText: String(step.status),
      headers: step.headers ?? {},
      config: cfg,
      request: {},
    };
  };
  return { client, sent };
}

type Outcome = { ok: true; value: unknown } | { ok: false; error: any };

async function outcomeOf(promise: Promise<unknown>): Promise<Outcome> {
  try {
    return { ok: true, value: await promise };
  } catch (error) {
    return { ok: false, error };
  }
}

/** The parts of an outcome that the assertions read. */
function shape(outcome: Outcome): { rejected: boolean; code: string; serviceUnavailable: boolean; status: number | string } {
  if (outcome.ok) {
    return { rejected: false, code: "(resolved)", serviceUnavailable: false, status: (outcome.value as any)?.status ?? "(no status)" };
  }
  const error = outcome.error;
  return {
    rejected: true,
    code: typeof error?.code === "string" ? error.code : "(no code)",
    serviceUnavailable: error instanceof ServiceUnavailableError,
    status: "(rejected)",
  };
}

/** A response handler whose parsing of a 2xx answer fails. */
class FailingParse extends ResponseHandler {
  public static _parseSuccess(): never {
    throw new Error("parse failed");
  }
}

// --- requests that are not idempotent ----------------------------------------------------------------------------------

describe("HttpClient.request: a POST or PATCH that may have reached a server is sent once", () => {
  test.each([["ETIMEDOUT"], ["ECONNABORTED"], ["ECONNRESET"], ["ERR_NETWORK"]])(
    "POST failing with %s: one send, and the call rejects with that code",
    async (code) => {
      const { client, sent } = scripted([{ code }, { status: 200 }]);
      const outcome = await outcomeOf(client.request({ method: HttpMethod.POST, url: "/v1/evals", json: { input: "x" } }));
      expect({ sends: sent.length, ...shape(outcome) }).toEqual({
        sends: 1,
        rejected: true,
        code,
        serviceUnavailable: false,
        status: "(rejected)",
      });
    },
  );

  test("PATCH failing with ETIMEDOUT: one send", async () => {
    const { client, sent } = scripted([{ code: "ETIMEDOUT" }, { status: 200 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.PATCH, url: "/v1/evals/1", json: { input: "x" } }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected, code: shape(outcome).code }).toEqual({ sends: 1, rejected: true, code: "ETIMEDOUT" });
  });

  test("POST answered 503: one send, and the call rejects with ServiceUnavailableError", async () => {
    const { client, sent } = scripted([{ status: 503 }, { status: 200 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.POST, url: "/v1/evals", json: { input: "x" } }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected, serviceUnavailable: shape(outcome).serviceUnavailable }).toEqual({
      sends: 1,
      rejected: true,
      serviceUnavailable: true,
    });
  });

  test.each([[400], [402], [429], [500], [502], [504]])("POST answered %s: one send, and the call rejects", async (status) => {
    const { client, sent } = scripted([{ status }, { status: 200 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.POST, url: "/v1/evals", json: { input: "x" } }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected }).toEqual({ sends: 1, rejected: true });
  });

  test("POST answered 200 whose response handling fails: one send, and the call rejects with that error", async () => {
    const { client, sent } = scripted([{ status: 200 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.POST, url: "/v1/evals", json: { input: "x" } }, FailingParse));
    expect({
      sends: sent.length,
      rejected: !outcome.ok,
      message: outcome.ok ? "(resolved)" : String(outcome.error?.message),
    }).toEqual({ sends: 1, rejected: true, message: "parse failed" });
  });

  test("POST redirected with 307 whose next hop fails with ECONNREFUSED: one attempt (two hops), not sent again", async () => {
    const { client, sent } = scripted([{ status: 307, headers: { location: "/v1/evals/next" } }, { code: "ECONNREFUSED" }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.POST, url: "/v1/evals", json: { input: "x" } }));
    expect({
      sends: sent.length,
      methods: sent.map((s) => s.method),
      rejected: shape(outcome).rejected,
      code: shape(outcome).code,
    }).toEqual({ sends: 2, methods: ["POST", "POST"], rejected: true, code: "ECONNREFUSED" });
  });
});

describe("HttpClient.request: a POST that provably never reached a server is sent again", () => {
  test.each([["ECONNREFUSED"], ["ENOTFOUND"], ["EAI_AGAIN"]])("POST failing with %s, then answered 200: two sends, and the call resolves", async (code) => {
    const { client, sent } = scripted([{ code }, { status: 200 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.POST, url: "/v1/evals", json: { input: "x" } }));
    expect({ sends: sent.length, ...shape(outcome) }).toEqual({
      sends: 2,
      rejected: false,
      code: "(resolved)",
      serviceUnavailable: false,
      status: 200,
    });
  });

  test("POST failing with ECONNREFUSED on every attempt: three sends, and the call rejects with ECONNREFUSED", async () => {
    const { client, sent } = scripted([{ code: "ECONNREFUSED" }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.POST, url: "/v1/evals", json: { input: "x" } }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected, code: shape(outcome).code }).toEqual({ sends: 3, rejected: true, code: "ECONNREFUSED" });
  });

  test("POST failing with ECONNREFUSED, then answered 503: two sends, and the call rejects with ServiceUnavailableError", async () => {
    const { client, sent } = scripted([{ code: "ECONNREFUSED" }, { status: 503 }, { status: 200 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.POST, url: "/v1/evals", json: { input: "x" } }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected, serviceUnavailable: shape(outcome).serviceUnavailable }).toEqual({
      sends: 2,
      rejected: true,
      serviceUnavailable: true,
    });
  });
});

// --- idempotent requests (unchanged) -------------------------------------------------------------------------------

describe("HttpClient.request: GET, PUT and DELETE are retried as before", () => {
  test("GET answered 503 on every attempt: three sends, and the call rejects with ServiceUnavailableError", async () => {
    const { client, sent } = scripted([{ status: 503 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.GET, url: "/v1/probe" }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected, serviceUnavailable: shape(outcome).serviceUnavailable }).toEqual({
      sends: 3,
      rejected: true,
      serviceUnavailable: true,
    });
  });

  test("GET answered 503, then 200: two sends, and the call resolves", async () => {
    const { client, sent } = scripted([{ status: 503 }, { status: 200 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.GET, url: "/v1/probe" }));
    expect({ sends: sent.length, ...shape(outcome) }).toEqual({ sends: 2, rejected: false, code: "(resolved)", serviceUnavailable: false, status: 200 });
  });

  test.each([["ETIMEDOUT"], ["ECONNRESET"]])("GET failing with %s, then answered 200: two sends, and the call resolves", async (code) => {
    const { client, sent } = scripted([{ code }, { status: 200 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.GET, url: "/v1/probe" }));
    expect({ sends: sent.length, ...shape(outcome) }).toEqual({ sends: 2, rejected: false, code: "(resolved)", serviceUnavailable: false, status: 200 });
  });

  test("GET failing with ETIMEDOUT on every attempt: three sends, and the call rejects with ETIMEDOUT", async () => {
    const { client, sent } = scripted([{ code: "ETIMEDOUT" }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.GET, url: "/v1/probe" }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected, code: shape(outcome).code }).toEqual({ sends: 3, rejected: true, code: "ETIMEDOUT" });
  });

  test("GET answered 200 whose response handling fails: three sends, as before", async () => {
    const { client, sent } = scripted([{ status: 200 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.GET, url: "/v1/probe" }, FailingParse));
    expect({ sends: sent.length, rejected: !outcome.ok }).toEqual({ sends: 3, rejected: true });
  });

  test.each([[HttpMethod.PUT], [HttpMethod.DELETE]])("%s answered 503 on every attempt: three sends", async (method) => {
    const { client, sent } = scripted([{ status: 503 }]);
    const outcome = await outcomeOf(client.request({ method, url: "/v1/item/1" }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected }).toEqual({ sends: 3, rejected: true });
  });
});

// --- retry_attempts ------------------------------------------------------------------------------------------------

describe("HttpClient.request: the number of attempts", () => {
  test("retry_attempts 0 on the request: one send of a GET answered 503", async () => {
    const { client, sent } = scripted([{ status: 503 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.GET, url: "/v1/probe", retry_attempts: 0 }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected }).toEqual({ sends: 1, rejected: true });
  });

  test("retryAttempts 0 on the client: one send of a GET answered 503", async () => {
    const { client, sent } = scripted([{ status: 503 }], { retryAttempts: 0 });
    const outcome = await outcomeOf(client.request({ method: HttpMethod.GET, url: "/v1/probe" }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected }).toEqual({ sends: 1, rejected: true });
  });

  test("retryAttempts not given on the client: three sends of a GET answered 503, as before", async () => {
    const { client, sent } = scripted([{ status: 503 }], { retryAttempts: undefined });
    const outcome = await outcomeOf(client.request({ method: HttpMethod.GET, url: "/v1/probe" }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected }).toEqual({ sends: 3, rejected: true });
  });

  test("retry_attempts 2 on the request: two sends of a GET answered 503", async () => {
    const { client, sent } = scripted([{ status: 503 }]);
    const outcome = await outcomeOf(client.request({ method: HttpMethod.GET, url: "/v1/probe", retry_attempts: 2 }));
    expect({ sends: sent.length, rejected: shape(outcome).rejected }).toEqual({ sends: 2, rejected: true });
  });
});
