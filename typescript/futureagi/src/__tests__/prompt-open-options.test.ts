// The client options of a Prompt instance in every request that Prompt.open() sends.
//
// open() sends no request for a template with an id. For a template with a name it looks the name up (the label
// lookup for "production", then the lookup by name when that label has no version) and creates the template when the
// name is not found; a template without a name is created directly. Each of these requests carries the keys of the
// instance and is sent with the options of the instance: an explicit `allowInsecureHttp: false` takes precedence over
// FI_ALLOW_INSECURE_HTTP=1, so a request to a plain-http host that is not loopback is refused with code
// insecure_http_origin before any connection is made, and open() rejects with that error (code at top level) instead
// of reading the refused lookup as "not found" and going on to create.
//
// Only a lookup that answers "not found" lets open() go on to create. Any other failure of the lookup (a 401 or 403, a
// server error, a dropped connection, any other bad request) is raised as it is and no create request is sent; a name
// the server holds more than once is raised as TemplateAlreadyExists. A duplicate refusal from the create request is
// raised as TemplateAlreadyExists for the name of the template, whichever field of the error body carries its code, or
// when the body carries only the server's message for it. A template that exists without a "production" version is
// adopted at the version the server chooses, with a warning, and not created.
//
// Prompt.getTemplateByName() with neither a version nor a label asks for the "production" label. When the server answers
// that the label or the template does not exist, it asks for the version the server chooses, and one warning per prompt
// name says which it is. With `allowDefaultFallback: false`, or when the server has none to choose, it rejects with
// TemplateNotFound or returns the caller's `fallback` template (as given, with a warning). Any other failure of the
// lookup is raised with either option.
//
// Every listener here is on the loopback address. The host name below resolves to 127.0.0.1 through a lookup shim, so
// a request to it counts as a request to a host that is not loopback while its bytes land in a listener of this file.
// The proxy variables point at a second listener (with no exemptions), which records any request that goes through
// a proxy. Keys are random marker strings made per test, and the bytes of them that reach each listener are counted.

/* eslint-disable @typescript-eslint/no-explicit-any */
import { randomBytes } from "node:crypto";
import * as net from "node:net";

import { HttpClient } from "../api/auth";
import { Prompt } from "../prompt/client";
import { PromptTemplate } from "../prompt/types";
import { InvalidAuthError, SDKException, ServerError, TemplateAlreadyExists, TemplateNotFound } from "../utils/errors";

/** Milliseconds from a monotonic clock. */
const clockMs = (): number => Number(process.hrtime.bigint()) / 1e6;

// eslint-disable-next-line @typescript-eslint/no-var-requires
const dns: typeof import("node:dns") = require("node:dns");

jest.setTimeout(60_000);

const SHIM_HOST = "guard-target.futureagi.com";
const CODE = "insecure_http_origin";
const BOUND_MS = 20_000;

const LABEL_ROUTE = "/model-hub/prompt-labels/get-by-name/";
const BY_NAME_ROUTE = "/model-hub/prompt-templates/get-template-by-name/";
const CREATE_ROUTE = "/model-hub/prompt-templates/create-draft/";

// --- lookup shim ----------------------------------------------------------------------------------------------

const realLookup = dns.lookup;
beforeAll(() => {
  (dns as any).lookup = function lookup(hostname: string, options: any, callback: any) {
    if (typeof options === "function") {
      callback = options;
      options = {};
    }
    if (String(hostname).toLowerCase() === SHIM_HOST) {
      const all = typeof options === "object" && options !== null && options.all === true;
      process.nextTick(() => (all ? callback(null, [{ address: "127.0.0.1", family: 4 }]) : callback(null, "127.0.0.1", 4)));
      return {};
    }
    return (realLookup as any).call(dns, hostname, options, callback);
  };
});
afterAll(() => {
  (dns as any).lookup = realLookup;
});

// --- listeners ------------------------------------------------------------------------------------------------

interface Reply {
  status: number;
  body: string;
  /** Close the connection with no answer at all. */
  drop?: true;
}

interface Sink {
  port: number;
  connections: number;
  /** "METHOD /path" of each request received, in order. */
  requests: string[];
  count(markers: string[]): number;
  close(): Promise<void>;
}

const STATUS_TEXT: Record<number, string> = {
  200: "OK",
  400: "Bad Request",
  401: "Unauthorized",
  403: "Forbidden",
  404: "Not Found",
  500: "Internal Server Error",
};

/** A raw listener that records every connection and byte, and answers each request with `respond(method, path)`
 * (one request per connection, Connection: close). */
async function sink(respond: (method: string, path: string) => Reply): Promise<Sink> {
  const chunks: string[] = [];
  const requests: string[] = [];
  const sockets = new Set<net.Socket>();
  const state = { connections: 0 };
  const server = net.createServer((socket) => {
    state.connections++;
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
    socket.on("error", () => undefined);
    let head = "";
    let answered = false;
    socket.on("data", (data) => {
      const text = data.toString("latin1");
      chunks.push(text);
      if (answered) return;
      head += text;
      if (!head.includes("\r\n\r\n")) return;
      answered = true;
      const [method = "", target = ""] = head.split("\r\n")[0].split(" ");
      let path = target;
      try {
        path = new URL(target, "http://listener.invalid").pathname;
      } catch {
        // the raw request target is kept
      }
      requests.push(`${method} ${path}`);
      const reply = respond(method, path);
      if (reply.drop) {
        socket.destroy();
        return;
      }
      socket.end(
        `HTTP/1.1 ${reply.status} ${STATUS_TEXT[reply.status] ?? "Status"}\r\nContent-Type: application/json\r\n` +
          `Content-Length: ${Buffer.byteLength(reply.body)}\r\nConnection: close\r\n\r\n${reply.body}`,
      );
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  return {
    port: (server.address() as net.AddressInfo).port,
    get connections() {
      return state.connections;
    },
    requests,
    count(markers: string[]) {
      const all = chunks.join("");
      let bytes = 0;
      for (const marker of markers) {
        for (let at = all.indexOf(marker); at >= 0; at = all.indexOf(marker, at + marker.length)) bytes += marker.length;
      }
      return bytes;
    },
    close: () =>
      new Promise<void>((resolve) => {
        for (const socket of sockets) socket.destroy();
        server.close(() => resolve());
      }),
  };
}

const marker = (tag: string) => `fitest_${tag}_${randomBytes(8).toString("hex")}`;

// --- the server side of each path -----------------------------------------------------------------------------

const json = (status: number, body: unknown): Reply => ({ status, body: JSON.stringify(body) });

function foundTemplate(id: string, name: string): Record<string, unknown> {
  return {
    id,
    name,
    version: "v1",
    prompt_config: [{ messages: [{ role: "user", content: "Hello {{who}}" }], configuration: { model: "gpt-4o-mini" } }],
  };
}

/** The label lookup finds the template (wrapped as { status, result } as the backend sends it). */
const lookupFinds = (name: string) => (method: string, path: string): Reply =>
  method === "GET" && path === LABEL_ROUTE ? json(200, { status: true, result: foundTemplate("tpl-found", name) }) : json(404, { result: "not here" });

/** The label lookup answers that the label has no version, and the lookup by name finds the template. */
const fallbackFinds = (name: string) => (method: string, path: string): Reply => {
  if (method === "GET" && path === LABEL_ROUTE) return json(400, { result: "No version found for label production" });
  if (method === "GET" && path === BY_NAME_ROUTE) return json(200, foundTemplate("tpl-by-name", name));
  return json(404, { result: "not here" });
};

/** Neither lookup finds the name; the create request is answered with a new template. */
const nothingFound = (name: string) => (method: string, path: string): Reply => {
  if (method === "POST" && path === CREATE_ROUTE) return json(200, { result: { id: "tpl-created", name, template_version: "v1" } });
  return json(404, { result: "no template with that name" });
};

// --- settling within a bound ----------------------------------------------------------------------------------

type Outcome =
  | { settled: true; rejected: false; value: unknown; elapsedMs: number }
  | { settled: true; rejected: true; error: unknown; elapsedMs: number }
  | { settled: false; elapsedMs: number };

/** `promise` raced against `ms`: an outcome that is not settled when the bound passes first. */
async function settleWithin(promise: Promise<unknown>, ms: number): Promise<Outcome> {
  const started = clockMs();
  let timer: NodeJS.Timeout | undefined;
  const expiry = new Promise<Outcome>((resolve) => {
    timer = setTimeout(() => resolve({ settled: false, elapsedMs: clockMs() - started }), ms);
  });
  const result = promise.then(
    (value): Outcome => ({ settled: true, rejected: false, value, elapsedMs: clockMs() - started }),
    (error: unknown): Outcome => ({ settled: true, rejected: true, error, elapsedMs: clockMs() - started }),
  );
  try {
    return await Promise.race([result, expiry]);
  } finally {
    clearTimeout(timer);
  }
}

// --- environment ----------------------------------------------------------------------------------------------

const ENV_NAMES = [
  "HTTP_PROXY",
  "http_proxy",
  "HTTPS_PROXY",
  "https_proxy",
  "ALL_PROXY",
  "all_proxy",
  "NO_PROXY",
  "no_proxy",
  "FI_ALLOW_INSECURE_HTTP",
  "FI_API_KEY",
  "FI_SECRET_KEY",
  "FI_BASE_URL",
];

let savedEnv: Map<string, string | undefined>;
let target: Sink | undefined;
let proxy: Sink | undefined;
let sent: string[] = [];
const closers: Array<() => Promise<void> | void> = [];

/** The listeners for one test, with the proxy variables set to the proxy listener and (with `optIn`) the opt-in
 * variable set to 1. */
async function setUp(respond: (method: string, path: string) => Reply, optIn = true): Promise<{ target: Sink; proxy: Sink; baseUrl: string }> {
  target = await sink(respond);
  proxy = await sink(() => json(200, {}));
  const proxyUrl = `http://127.0.0.1:${proxy.port}`;
  for (const name of ["HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"]) process.env[name] = proxyUrl;
  process.env.NO_PROXY = "";
  process.env.no_proxy = "";
  if (optIn) process.env.FI_ALLOW_INSECURE_HTTP = "1";
  return { target, proxy, baseUrl: `http://${SHIM_HOST}:${target.port}` };
}

beforeEach(() => {
  savedEnv = new Map(ENV_NAMES.map((name) => [name, process.env[name]]));
  for (const name of ENV_NAMES) delete process.env[name];
  sent = [];
  // Every request the SDK client makes (an instance or a client of its own) passes here: its method and URL are noted.
  const original = HttpClient.prototype.request;
  jest.spyOn(HttpClient.prototype, "request").mockImplementation(function (this: HttpClient, config: any, handler?: any) {
    sent.push(`${String(config?.method ?? "").toUpperCase()} ${String(config?.url ?? "")}`);
    return original.call(this, config, handler);
  } as any);
});

afterEach(async () => {
  jest.restoreAllMocks();
  for (const close of closers.splice(0)) await close();
  if (target) await target.close();
  if (proxy) await proxy.close();
  target = undefined;
  proxy = undefined;
  for (const [name, value] of savedEnv) {
    if (value === undefined) delete process.env[name];
    else process.env[name] = value;
  }
});

function prompt(template: PromptTemplate, keys: string[], baseUrl: string, extra: Record<string, unknown>): Prompt {
  const client = new Prompt(template, { fiApiKey: keys[0], fiSecretKey: keys[1], fiBaseUrl: baseUrl, timeout: 3_000, retryAttempts: 1, ...extra } as any);
  closers.push(() => client.close());
  return client;
}

function template(fields: Partial<PromptTemplate>): PromptTemplate {
  return new PromptTemplate({ messages: [{ role: "user", content: "Hello {{who}}" } as any], ...fields });
}

/** The outcome of open() as the caller and the listeners saw it, for a call that is expected to be refused. */
function observed(outcome: Outcome, keys: string[], sinks: { target: Sink; proxy: Sink }) {
  const error = outcome.settled && outcome.rejected ? outcome.error : undefined;
  const summary = {
    settled: outcome.settled,
    rejected: outcome.settled && outcome.rejected,
    isError: error instanceof Error,
    code: (error as { code?: unknown } | undefined)?.code,
    targetConnections: sinks.target.connections,
    targetKeyBytes: sinks.target.count(keys),
    proxyConnections: sinks.proxy.connections,
    proxyKeyBytes: sinks.proxy.count(keys),
    createAttempts: sent.filter((line) => line.startsWith("POST ") && line.includes(CREATE_ROUTE)).length,
    elapsedMs: outcome.elapsedMs,
    errorText: error instanceof Error ? `${error.name}: ${error.message}` : undefined,
  };
  if (process.env.FI_TEST_TRACE) console.log(JSON.stringify({ ...summary, received: sinks.target.requests, sent }));
  return summary;
}

const REFUSED = {
  settled: true,
  rejected: true,
  isError: true,
  code: CODE,
  targetConnections: 0,
  targetKeyBytes: 0,
  proxyConnections: 0,
  proxyKeyBytes: 0,
  createAttempts: 0,
  elapsedMs: expect.any(Number),
  errorText: expect.any(String),
};

// --- explicit false with the variable set ---------------------------------------------------------------------

describe("Prompt.open() with allowInsecureHttp: false and FI_ALLOW_INSECURE_HTTP=1, for a plain-http host that is not loopback", () => {
  test("a template with a name that the label lookup would find: open() rejects with code insecure_http_origin and no connection is made", async () => {
    const name = `tpl-${randomBytes(4).toString("hex")}`;
    const sinks = await setUp(lookupFinds(name));
    const keys = [marker("pok"), marker("pos")];
    const client = prompt(template({ name }), keys, sinks.baseUrl, { allowInsecureHttp: false });
    const outcome = await settleWithin(client.open(), BOUND_MS);
    expect(observed(outcome, keys, sinks)).toEqual(REFUSED);
    expect(client.template?.id).toBeUndefined();
  });

  test("a template with a name whose label has no version and that the lookup by name would find: open() rejects with code insecure_http_origin and no connection is made", async () => {
    const name = `tpl-${randomBytes(4).toString("hex")}`;
    const sinks = await setUp(fallbackFinds(name));
    const keys = [marker("pok"), marker("pos")];
    const client = prompt(template({ name }), keys, sinks.baseUrl, { allowInsecureHttp: false });
    const outcome = await settleWithin(client.open(), BOUND_MS);
    expect(observed(outcome, keys, sinks)).toEqual(REFUSED);
    expect(client.template?.id).toBeUndefined();
  });

  test("a template with a name that neither lookup would find: open() rejects with code insecure_http_origin from the lookup, makes no create attempt and no connection", async () => {
    const name = `tpl-${randomBytes(4).toString("hex")}`;
    const sinks = await setUp(nothingFound(name));
    const keys = [marker("pok"), marker("pos")];
    const client = prompt(template({ name }), keys, sinks.baseUrl, { allowInsecureHttp: false });
    const outcome = await settleWithin(client.open(), BOUND_MS);
    expect(observed(outcome, keys, sinks)).toEqual(REFUSED);
    expect(client.template?.id).toBeUndefined();
  });

  test("control: a template without a name goes to create, which is refused with code insecure_http_origin with no connection made", async () => {
    const sinks = await setUp(nothingFound("unnamed"));
    const keys = [marker("pok"), marker("pos")];
    const client = prompt(template({}), keys, sinks.baseUrl, { allowInsecureHttp: false });
    const outcome = await settleWithin(client.open(), BOUND_MS);
    // The create request is attempted (and refused before it connects); there is no lookup to make first.
    expect(observed(outcome, keys, sinks)).toEqual({ ...REFUSED, createAttempts: 1 });
    expect(sent.filter((line) => line.startsWith("GET "))).toEqual([]);
  });

  test("control: a template with an id sends no request and open() resolves to the same instance", async () => {
    const sinks = await setUp(lookupFinds("with-id"));
    const keys = [marker("pok"), marker("pos")];
    const client = prompt(template({ id: "tpl-given", name: "with-id" }), keys, sinks.baseUrl, { allowInsecureHttp: false });
    const outcome = await settleWithin(client.open(), BOUND_MS);
    expect({
      settled: outcome.settled,
      sameInstance: outcome.settled && !outcome.rejected && outcome.value === client,
      sent,
      targetConnections: sinks.target.connections,
      targetKeyBytes: sinks.target.count(keys),
      proxyConnections: sinks.proxy.connections,
      proxyKeyBytes: sinks.proxy.count(keys),
    }).toEqual({ settled: true, sameInstance: true, sent: [], targetConnections: 0, targetKeyBytes: 0, proxyConnections: 0, proxyKeyBytes: 0 });
  });
});

// --- a refusal from the lookup is not read as "not found" -----------------------------------------------------

describe("Prompt.open() surfaces a refused lookup", () => {
  test("with neither the option nor the variable, a template with a name rejects with code insecure_http_origin from the lookup and no create attempt is made", async () => {
    const name = `tpl-${randomBytes(4).toString("hex")}`;
    const sinks = await setUp(nothingFound(name), false);
    const keys = [marker("pok"), marker("pos")];
    const client = prompt(template({ name }), keys, sinks.baseUrl, {});
    const outcome = await settleWithin(client.open(), BOUND_MS);
    expect(observed(outcome, keys, sinks)).toEqual(REFUSED);
  });
});

// --- the variable alone ---------------------------------------------------------------------------------------

describe("without the option, FI_ALLOW_INSECURE_HTTP=1 lets Prompt.open() reach a plain-http host that is not loopback", () => {
  test("control: a template with a name that the label lookup finds is adopted, with the keys sent directly to the host", async () => {
    const name = `tpl-${randomBytes(4).toString("hex")}`;
    const sinks = await setUp(lookupFinds(name));
    const keys = [marker("pok"), marker("pos")];
    const client = prompt(template({ name }), keys, sinks.baseUrl, {});
    const outcome = await settleWithin(client.open(), BOUND_MS);
    const summary = {
      settled: outcome.settled,
      rejected: outcome.settled && outcome.rejected,
      errorText: outcome.settled && outcome.rejected ? String(outcome.error) : undefined,
      templateId: client.template?.id,
      templateVersion: client.template?.version,
      templateMessages: client.template?.messages,
      received: sinks.target.requests,
      targetCarriesKeys: sinks.target.count(keys) > 0,
      proxyConnections: sinks.proxy.connections,
      proxyKeyBytes: sinks.proxy.count(keys),
    };
    if (process.env.FI_TEST_TRACE) console.log(JSON.stringify({ ...summary, targetKeyBytes: sinks.target.count(keys) }));
    expect(summary).toEqual({
      settled: true,
      rejected: false,
      errorText: undefined,
      templateId: "tpl-found",
      templateVersion: "v1",
      templateMessages: [{ role: "user", content: "Hello {{who}}" }],
      received: [`GET ${LABEL_ROUTE}`],
      targetCarriesKeys: true,
      proxyConnections: 0,
      proxyKeyBytes: 0,
    });
  });

  test("control: a template with a name that neither lookup finds is created, with the keys sent directly to the host", async () => {
    const name = `tpl-${randomBytes(4).toString("hex")}`;
    const sinks = await setUp(nothingFound(name));
    const keys = [marker("pok"), marker("pos")];
    const client = prompt(template({ name }), keys, sinks.baseUrl, {});
    const outcome = await settleWithin(client.open(), BOUND_MS);
    const summary = {
      settled: outcome.settled,
      rejected: outcome.settled && outcome.rejected,
      errorText: outcome.settled && outcome.rejected ? String(outcome.error) : undefined,
      templateId: client.template?.id,
      lookedUp: sinks.target.requests.some((line) => line === `GET ${LABEL_ROUTE}`),
      created: sinks.target.requests.filter((line) => line === `POST ${CREATE_ROUTE}`).length,
      targetCarriesKeys: sinks.target.count(keys) > 0,
      proxyConnections: sinks.proxy.connections,
      proxyKeyBytes: sinks.proxy.count(keys),
    };
    if (process.env.FI_TEST_TRACE) console.log(JSON.stringify({ ...summary, received: sinks.target.requests, targetKeyBytes: sinks.target.count(keys) }));
    expect(summary).toEqual({
      settled: true,
      rejected: false,
      errorText: undefined,
      templateId: "tpl-created",
      lookedUp: true,
      created: 1,
      targetCarriesKeys: true,
      proxyConnections: 0,
      proxyKeyBytes: 0,
    });
  });
});

// --- only "not found" from the lookup lets open() create ------------------------------------------------------

/** The server's error envelope for a bad request with `text`. */
const badRequest = (text: string): Reply =>
  json(400, { status: false, type: "invalid_request_error", code: "bad_request", detail: text, message: text, error: text, result: text });

/** The by-name route's answer for a name the server does not have. */
const NAME_NOT_FOUND = badRequest("Failed to retrieve template: No PromptTemplate matches the given query.");
const ALREADY_EXISTS_TEXT = "A template with this name already exists.";

/** Both lookups answer `reply`; a create request is answered with a new template. */
const lookupsAnswer = (reply: Reply) => (method: string, path: string): Reply => {
  if (method === "POST" && path === CREATE_ROUTE) return json(200, { result: { id: "tpl-created", name: "created", template_version: "v1" } });
  if (method === "GET" && (path === LABEL_ROUTE || path === BY_NAME_ROUTE)) return reply;
  return json(404, { result: "not here" });
};

/** The label lookup answers 404 and the lookup by name answers `byName`; the create request is answered with `create`. */
const byNameThenCreate = (byName: Reply, create: Reply) => (method: string, path: string): Reply => {
  if (method === "POST" && path === CREATE_ROUTE) return create;
  if (method === "GET" && path === BY_NAME_ROUTE) return byName;
  return json(404, { result: "not here" });
};

/** What open() did, as the caller, the client and the listener saw it. */
async function openOutcome(respond: (method: string, path: string) => Reply) {
  const name = `tpl-${randomBytes(4).toString("hex")}`;
  const sinks = await setUp(respond);
  const keys = [marker("pok"), marker("pos")];
  const client = prompt(template({ name }), keys, sinks.baseUrl, {});
  const outcome = await settleWithin(client.open(), BOUND_MS);
  const error = outcome.settled && outcome.rejected ? outcome.error : undefined;
  const summary = {
    settled: outcome.settled,
    rejected: outcome.settled && outcome.rejected,
    lookedUp: sinks.target.requests.some((line) => line === `GET ${LABEL_ROUTE}`),
    createAttempts: sent.filter((line) => line.startsWith("POST ") && line.includes(CREATE_ROUTE)).length,
    createsReceived: sinks.target.requests.filter((line) => line === `POST ${CREATE_ROUTE}`).length,
    templateId: client.template?.id,
  };
  if (process.env.FI_TEST_TRACE) console.log(JSON.stringify({ ...summary, error: String(error), received: sinks.target.requests, sent }));
  return { name, error, summary };
}

const NOTHING_CREATED = { settled: true, rejected: true, lookedUp: true, createAttempts: 0, createsReceived: 0, templateId: undefined };

const LOOKUP_FAILURES: Array<[string, Reply, (error: unknown) => boolean]> = [
  ["401", json(401, { detail: "Authentication credentials were not provided." }), (error) => error instanceof InvalidAuthError],
  ["403", json(403, { detail: "You do not have permission to perform this action." }), (error) => error instanceof InvalidAuthError],
  ["500", json(500, { detail: "server error" }), (error) => error instanceof ServerError],
  // A connection closed with no answer: the transport's own error, not an SDK error made from it.
  ["a dropped connection", { status: 0, body: "", drop: true }, (error) => error instanceof Error && !(error instanceof SDKException)],
  // The by-name route puts this prefix on every error it catches; alone it is not a "not found".
  [
    "another bad request",
    badRequest("Failed to retrieve template: database is busy"),
    (error) => error instanceof SDKException && error.constructor === SDKException,
  ],
];

describe("Prompt.open() creates only after the lookup answers that the name is not found", () => {
  test.each(LOOKUP_FAILURES)("a lookup answered with %s rejects with that error and no create request is sent", async (_label, reply, expected) => {
    const { error, summary } = await openOutcome(lookupsAnswer(reply));
    expect({ ...summary, expectedError: expected(error), alreadyExists: error instanceof TemplateAlreadyExists }).toEqual({
      ...NOTHING_CREATED,
      expectedError: true,
      alreadyExists: false,
    });
  });

  test("a name the server holds more than once rejects with TemplateAlreadyExists and no create request is sent", async () => {
    const held = badRequest("Failed to retrieve template: get() returned more than one PromptTemplate -- it returned 2!");
    const { name, error, summary } = await openOutcome(byNameThenCreate(held, json(200, { result: { id: "tpl-created", name: "x" } })));
    expect({ ...summary, alreadyExists: error instanceof TemplateAlreadyExists, templateName: (error as TemplateAlreadyExists)?.templateName }).toEqual({
      ...NOTHING_CREATED,
      alreadyExists: true,
      templateName: name,
    });
  });

  test("control: the by-name route's not-found answer lets open() create the template once", async () => {
    const { summary } = await openOutcome(
      byNameThenCreate(NAME_NOT_FOUND, json(200, { result: { id: "tpl-created", name: "created", template_version: "v1" } })),
    );
    expect(summary).toEqual({ settled: true, rejected: false, lookedUp: true, createAttempts: 1, createsReceived: 1, templateId: "tpl-created" });
  });
});

const DUPLICATE_REFUSALS: Array<[string, Record<string, unknown>]> = [
  // The current envelope: the code at the top level, the result a plain message.
  ["the code at the top level", { status: false, type: "invalid_request_error", code: "TEMPLATE_ALREADY_EXIST", message: ALREADY_EXISTS_TEXT, result: ALREADY_EXISTS_TEXT }],
  // The code at the top level and no message at all.
  ["only the code at the top level", { status: false, code: "TEMPLATE_ALREADY_EXIST" }],
  // A dict result that carries the code and the name, under another top-level code.
  ["the code in a dict result", { status: false, code: "bad_request", result: { error_code: "TEMPLATE_ALREADY_EXIST", message: ALREADY_EXISTS_TEXT } }],
  // The older body, here without a name: open() names the template it was asked to create.
  ["the older error_code field", { error_code: "TEMPLATE_ALREADY_EXIST" }],
  // Only the message text, under the default code for a bad request.
  ["only the message", { status: false, code: "invalid", message: ALREADY_EXISTS_TEXT, result: ALREADY_EXISTS_TEXT }],
];

describe("Prompt.open() raises a duplicate refusal from the create request as TemplateAlreadyExists", () => {
  test.each(DUPLICATE_REFUSALS)("a refusal with %s", async (_label, body) => {
    const { name, error, summary } = await openOutcome(byNameThenCreate(NAME_NOT_FOUND, json(400, body)));
    expect({ ...summary, alreadyExists: error instanceof TemplateAlreadyExists, templateName: (error as TemplateAlreadyExists)?.templateName }).toEqual({
      settled: true,
      rejected: true,
      lookedUp: true,
      createAttempts: 1,
      createsReceived: 1,
      templateId: undefined,
      alreadyExists: true,
      templateName: name,
    });
  });
});

// --- a missing "production" label -----------------------------------------------------------------------------

/** The label route's answer when no version of the template has the label. */
const LABEL_MISSING = json(400, { result: "No version found for label production" });

/** The label route answers `label`; the by-name route answers `byName`, by default with the template. */
const labelThenByName = (label: Reply, byName: Reply = json(200, foundTemplate("tpl-by-name", "by-name"))) =>
  (method: string, path: string): Reply => {
    if (method === "GET" && path === LABEL_ROUTE) return label;
    if (method === "GET" && path === BY_NAME_ROUTE) return byName;
    return json(404, { result: "not here" });
  };

/** The console warnings that name `name`. */
const warningsFor = (warn: jest.SpyInstance, name: string): string[] =>
  warn.mock.calls.map((args) => args.map(String).join(" ")).filter((text) => text.includes(name));

/** What Prompt.getTemplateByName() did with `lookup` (version, label, fallback, allowDefaultFallback), as the caller and
 * the listener saw it. */
async function getByNameOutcome(respond: (method: string, path: string) => Reply, lookup: Record<string, unknown> = {}) {
  const name = `tpl-${randomBytes(4).toString("hex")}`;
  const sinks = await setUp(respond);
  const keys = [marker("gok"), marker("gos")];
  const warn = jest.spyOn(console, "warn").mockImplementation(() => undefined);
  const outcome = await settleWithin(
    Prompt.getTemplateByName(name, {
      fiApiKey: keys[0],
      fiSecretKey: keys[1],
      fiBaseUrl: sinks.baseUrl,
      timeout: 3_000,
      retryAttempts: 1,
      ...lookup,
    } as any),
    BOUND_MS,
  );
  const error = outcome.settled && outcome.rejected ? outcome.error : undefined;
  const value = outcome.settled && !outcome.rejected ? outcome.value : undefined;
  const result = {
    settled: outcome.settled,
    rejected: outcome.settled && outcome.rejected,
    received: [...sinks.target.requests],
    warnings: warningsFor(warn, name).length,
  };
  if (process.env.FI_TEST_TRACE) console.log(JSON.stringify({ ...result, error: String(error) }));
  return { name, error, value, result, texts: warningsFor(warn, name) };
}

const NOT_FOUND_ANSWERS: Array<[string, Reply]> = [
  ["that no version has the label", LABEL_MISSING],
  ["404", json(404, { detail: "Not found." })],
  ["that the name is not found", NAME_NOT_FOUND],
];

describe("Prompt.getTemplateByName() with neither a version nor a label uses the server's choice when none is labelled", () => {
  test.each(NOT_FOUND_ANSWERS)("a label lookup answered %s is followed by the server's choice, with a warning that names it", async (_label, reply) => {
    const { name, value, texts, result } = await getByNameOutcome(labelThenByName(reply));
    expect({ ...result, templateId: (value as PromptTemplate | undefined)?.id }).toEqual({
      settled: true,
      rejected: false,
      received: [`GET ${LABEL_ROUTE}`, `GET ${BY_NAME_ROUTE}`],
      warnings: 1,
      templateId: "tpl-by-name",
    });
    for (const text of [`'${name}'`, `version '${(value as PromptTemplate).version}' is used`, "assignLabelToTemplateVersion", "version or label option"]) {
      expect(texts[0]).toContain(text);
    }
    expect(texts[0]).not.toContain("draft");
  });

  test("the warning says that the version is an uncommitted draft, and only the warning does", async () => {
    const draft = json(200, { ...foundTemplate("tpl-draft", "by-name"), is_draft: true });
    const { value, texts, result } = await getByNameOutcome(labelThenByName(LABEL_MISSING, draft));
    expect(result.warnings).toBe(1);
    expect(texts[0]).toContain("This is an uncommitted draft and can change at any time; commit it");
    expect(JSON.stringify(value)).not.toContain("draft\":");
    expect(Object.keys(value as object)).not.toContain("is_draft");
  });

  test("a prompt is named in one warning however often it is fetched", async () => {
    const sinks = await setUp(labelThenByName(LABEL_MISSING));
    const name = `tpl-${randomBytes(4).toString("hex")}`;
    const warn = jest.spyOn(console, "warn").mockImplementation(() => undefined);
    const options = { fiApiKey: "k", fiSecretKey: "s", fiBaseUrl: sinks.baseUrl, timeout: 3_000, retryAttempts: 1 };
    for (const asked of [name, name, `${name}-other`]) await Prompt.getTemplateByName(asked, options);
    expect(warningsFor(warn, `'${name}'`)).toHaveLength(1);
    expect(warningsFor(warn, `'${name}-other'`)).toHaveLength(1);
  });

  // One case for each test: the listeners of a test are closed after it.
  test.each([
    { fallbackChain: [{ label: "staging" }] },
    { label: "staging" },
    { version: "v9" },
    { environment: "staging" },
  ])("a chain without allowDefaultFallback, or a version or label that does not exist, gets no other version: %j", async (lookup) => {
    const { error, result } = await getByNameOutcome(labelThenByName(LABEL_MISSING), lookup);
    expect({ rejected: result.rejected, defaultFetched: result.received.includes(`GET ${BY_NAME_ROUTE}`), warnings: result.warnings }).toEqual({
      rejected: true,
      defaultFetched: false,
      warnings: 0,
    });
    expect(error).toBeInstanceOf(SDKException);
  });

  test("a name the server does not have rejects with TemplateNotFound for the name", async () => {
    const { name, error, result } = await getByNameOutcome(labelThenByName(NAME_NOT_FOUND, NAME_NOT_FOUND));
    expect(result).toMatchObject({ rejected: true, warnings: 0, received: [`GET ${LABEL_ROUTE}`, `GET ${BY_NAME_ROUTE}`] });
    expect(error).toBeInstanceOf(TemplateNotFound);
    expect((error as TemplateNotFound).templateName).toBe(name);
  });

  test.each(NOT_FOUND_ANSWERS)("with allowDefaultFallback: false, a label lookup answered %s rejects with TemplateNotFound for the name and nothing else is fetched", async (_label, reply) => {
    const { name, error, result } = await getByNameOutcome(labelThenByName(reply), { allowDefaultFallback: false });
    expect({
      ...result,
      notFound: error instanceof TemplateNotFound,
      templateName: (error as TemplateNotFound | undefined)?.templateName,
    }).toEqual({
      settled: true,
      rejected: true,
      received: [`GET ${LABEL_ROUTE}`],
      warnings: 0,
      notFound: true,
      templateName: name,
    });
  });

  test("with allowDefaultFallback: true, a label with no version is answered with the default version and a warning", async () => {
    const { value, result } = await getByNameOutcome(labelThenByName(LABEL_MISSING), { allowDefaultFallback: true });
    expect({ ...result, templateId: (value as PromptTemplate | undefined)?.id }).toEqual({
      settled: true,
      rejected: false,
      received: [`GET ${LABEL_ROUTE}`, `GET ${BY_NAME_ROUTE}`],
      warnings: 1,
      templateId: "tpl-by-name",
    });
  });

  test("with a fallback template, the server's choice still comes first", async () => {
    const fallback = template({ name: "local-copy", version: "local" });
    const { value, result } = await getByNameOutcome(labelThenByName(LABEL_MISSING), { fallback });
    expect({ warnings: result.warnings, templateId: (value as PromptTemplate).id }).toEqual({ warnings: 1, templateId: "tpl-by-name" });
  });

  test("with a fallback template and allowDefaultFallback: false, a label with no version is answered with that template as given and a warning, and nothing else is fetched", async () => {
    const fallback = template({ name: "local-copy", version: "local" });
    const { value, result } = await getByNameOutcome(labelThenByName(LABEL_MISSING), { fallback, allowDefaultFallback: false });
    expect({ ...result, isFallback: value === fallback }).toEqual({
      settled: true,
      rejected: false,
      received: [`GET ${LABEL_ROUTE}`],
      warnings: 1,
      isFallback: true,
    });
  });

  test("with a fallback template and allowDefaultFallback: true, the fallback is returned when the default version is not found either", async () => {
    const fallback = template({ name: "local-copy", version: "local" });
    const { value, result } = await getByNameOutcome(labelThenByName(LABEL_MISSING, NAME_NOT_FOUND), {
      fallback,
      allowDefaultFallback: true,
    });
    expect({ ...result, isFallback: value === fallback }).toEqual({
      settled: true,
      rejected: false,
      received: [`GET ${LABEL_ROUTE}`, `GET ${BY_NAME_ROUTE}`],
      warnings: 1,
      isFallback: true,
    });
  });

  const EXPLICIT_MISSING: Array<[string, Record<string, unknown>, Reply]> = [
    ["an explicit label with no version", { label: "staging" }, json(400, { result: "No version found for label staging" })],
    ["an explicit version the template does not have", { version: "v9" }, json(400, { result: "No version 'v9' found for this template" })],
  ];

  test.each(EXPLICIT_MISSING)("with a fallback template, %s is answered with that template", async (_label, lookup, reply) => {
    const fallback = template({ name: "local-copy", version: "local" });
    const { value, result } = await getByNameOutcome(labelThenByName(reply), { ...lookup, fallback });
    expect({ ...result, isFallback: value === fallback }).toEqual({
      settled: true,
      rejected: false,
      received: [`GET ${LABEL_ROUTE}`],
      warnings: 1,
      isFallback: true,
    });
  });

  // Controls: these failures were raised before the options existed too; they pin that neither option hides them.
  test.each(LOOKUP_FAILURES)("control: with both options, a label lookup answered with %s rejects with that error", async (_label, reply, expected) => {
    const fallback = template({ name: "local-copy", version: "local" });
    const { error, value, result } = await getByNameOutcome(labelThenByName(reply), { fallback, allowDefaultFallback: true });
    expect({
      ...result,
      received: undefined,
      defaultFetched: result.received.includes(`GET ${BY_NAME_ROUTE}`),
      expectedError: expected(error),
      isFallback: value === fallback,
    }).toEqual({
      settled: true,
      rejected: true,
      received: undefined,
      defaultFetched: false,
      warnings: 0,
      expectedError: true,
      isFallback: false,
    });
  });
});

describe("Prompt.open() adopts a template that exists without a 'production' version", () => {
  test("the version the server chooses is adopted with a warning and no create request is sent", async () => {
    const warn = jest.spyOn(console, "warn").mockImplementation(() => undefined);
    const { name, summary } = await openOutcome(labelThenByName(LABEL_MISSING));
    expect({ ...summary, warnings: warningsFor(warn, name).length }).toEqual({
      settled: true,
      rejected: false,
      lookedUp: true,
      createAttempts: 0,
      createsReceived: 0,
      templateId: "tpl-by-name",
      warnings: 1,
    });
  });
});
