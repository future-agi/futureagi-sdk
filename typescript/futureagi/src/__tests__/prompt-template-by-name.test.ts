// The template that Prompt.getTemplateByName() and Prompt.open() return for a lookup by name.
//
// The label lookup (prompt-labels/get-by-name/) answers with the template wrapped as { status, result: {...} }. The
// returned PromptTemplate carries the id, version and messages of `result`, for an explicit version, an explicit label
// and the default "production" label, also after a redirect, and open() adopts that template. The lookup by name after
// the label has no version is read whether it is wrapped or flat. deleteTemplateByName() deletes the template of that id.
//
// The listener is on the loopback address, so the keyed plain-http requests are sent to it directly.

/* eslint-disable @typescript-eslint/no-explicit-any */
import * as net from "node:net";

import { Prompt } from "../prompt/client";
import { PromptTemplate } from "../prompt/types";

jest.setTimeout(30_000);

const LABEL_ROUTE = "/model-hub/prompt-labels/get-by-name/";
const BY_NAME_ROUTE = "/model-hub/prompt-templates/get-template-by-name/";
const TEMPLATES_ROUTE = "/model-hub/prompt-templates/";
const MOVED = "/moved";
const NAME = "greeting";
const MESSAGES = [
  { role: "system", content: "You are kind." },
  { role: "user", content: "Hello {{who}}" },
];

// --- listener -------------------------------------------------------------------------------------------------

interface Reply {
  status: number;
  body: string;
  location?: string;
}

interface Listener {
  port: number;
  /** "METHOD /path?query" of each request received, in order. */
  requests: string[];
  close(): Promise<void>;
}

const STATUS_TEXT: Record<number, string> = { 200: "OK", 302: "Found", 400: "Bad Request", 404: "Not Found" };

/** A raw listener that answers each request with `respond(method, url)` (one request per connection, Connection: close). */
async function listen(respond: (method: string, url: URL) => Reply): Promise<Listener> {
  const requests: string[] = [];
  const sockets = new Set<net.Socket>();
  const server = net.createServer((socket) => {
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
    socket.on("error", () => undefined);
    let head = "";
    let answered = false;
    socket.on("data", (data) => {
      if (answered) return;
      head += data.toString("latin1");
      if (!head.includes("\r\n\r\n")) return;
      answered = true;
      const [method = "", target = ""] = head.split("\r\n")[0].split(" ");
      const url = new URL(target, "http://listener.invalid");
      requests.push(`${method} ${url.pathname}${url.search}`);
      const reply = respond(method, url);
      socket.end(
        `HTTP/1.1 ${reply.status} ${STATUS_TEXT[reply.status] ?? "Status"}\r\nContent-Type: application/json\r\n` +
          (reply.location ? `Location: ${reply.location}\r\n` : "") +
          `Content-Length: ${Buffer.byteLength(reply.body)}\r\nConnection: close\r\n\r\n${reply.body}`,
      );
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  return {
    port: (server.address() as net.AddressInfo).port,
    requests,
    close: () =>
      new Promise<void>((resolve) => {
        for (const socket of sockets) socket.destroy();
        server.close(() => resolve());
      }),
  };
}

// --- the server side ------------------------------------------------------------------------------------------

const json = (status: number, body: unknown): Reply => ({ status, body: JSON.stringify(body) });

function savedTemplate(id: string, version: string): Record<string, unknown> {
  return {
    id,
    name: NAME,
    version,
    prompt_config: [{ messages: MESSAGES, configuration: { model: "gpt-4.1", temperature: 0.2 } }],
  };
}

/** The label lookup answers with the backend envelope: v2 for version=v2, v3 for label=staging, v1 for label=production. */
function labelLookup(method: string, url: URL): Reply {
  if (method !== "GET" || url.pathname !== LABEL_ROUTE || url.searchParams.get("name") !== NAME) {
    return json(404, { result: "not here" });
  }
  const version = url.searchParams.get("version");
  const label = url.searchParams.get("label");
  if (version === "v2") return json(200, { status: true, result: savedTemplate("tpl-v2", "v2") });
  if (label === "staging") return json(200, { status: true, result: savedTemplate("tpl-staging", "v3") });
  if (label === "production") return json(200, { status: true, result: savedTemplate("tpl-production", "v1") });
  return json(400, { status: false, result: "No version found for the given label" });
}

/** The label has no version for "production"; the lookup by name answers with a flat template. */
function fallbackLookup(method: string, url: URL): Reply {
  if (method === "GET" && url.pathname === LABEL_ROUTE) return json(400, { status: false, result: "No version found for label production" });
  if (method === "GET" && url.pathname === BY_NAME_ROUTE) return json(200, savedTemplate("tpl-by-name", "v4"));
  return json(404, { result: "not here" });
}

/** As fallbackLookup, but the lookup by name answers with the backend envelope. */
function wrappedFallbackLookup(method: string, url: URL): Reply {
  if (method === "GET" && url.pathname === BY_NAME_ROUTE) return json(200, { status: true, result: savedTemplate("tpl-by-name", "v4") });
  return fallbackLookup(method, url);
}

/** The label lookup has moved: it redirects to the same lookup (with its query) under /moved, which answers as labelLookup. */
function movedLabelLookup(method: string, url: URL): Reply {
  if (url.pathname === LABEL_ROUTE) return { status: 302, body: "", location: `${MOVED}${LABEL_ROUTE}${url.search}` };
  if (url.pathname === `${MOVED}${LABEL_ROUTE}`) return labelLookup(method, new URL(`${LABEL_ROUTE}${url.search}`, url));
  return json(404, { result: "not here" });
}

/** The label lookup by name only answers with the envelope of "tpl-delete"; a DELETE of that id succeeds. */
function deleteLookup(method: string, url: URL): Reply {
  if (method === "GET" && url.pathname === BY_NAME_ROUTE && url.searchParams.get("name") === NAME) {
    return json(200, { status: true, result: savedTemplate("tpl-delete", "v1") });
  }
  if (method === "DELETE" && url.pathname === `${TEMPLATES_ROUTE}tpl-delete`) return json(200, { status: true, result: "deleted" });
  return json(404, { result: "not here" });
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
let listener: Listener | undefined;
const closers: Array<() => Promise<void> | void> = [];

beforeEach(() => {
  savedEnv = new Map(ENV_NAMES.map((name) => [name, process.env[name]]));
  for (const name of ENV_NAMES) delete process.env[name];
});

afterEach(async () => {
  for (const close of closers.splice(0)) await close();
  if (listener) await listener.close();
  listener = undefined;
  for (const [name, value] of savedEnv) {
    if (value === undefined) delete process.env[name];
    else process.env[name] = value;
  }
});

async function setUp(respond: (method: string, url: URL) => Reply): Promise<{ listener: Listener; options: Record<string, unknown> }> {
  const opened = await listen(respond);
  listener = opened;
  const options = { fiApiKey: "test-api-key", fiSecretKey: "test-secret-key", fiBaseUrl: `http://127.0.0.1:${opened.port}`, timeout: 3_000, retryAttempts: 1 };
  return { listener: opened, options };
}

/** The fields of a looked-up template, and its messages compiled with who=world. */
function read(template: PromptTemplate, options: Record<string, unknown>) {
  const client = new Prompt(template, options as any);
  closers.push(() => client.close());
  let compiled: unknown;
  try {
    compiled = client.compile({ who: "world" });
  } catch (err) {
    compiled = err instanceof Error ? `${err.name}: ${err.message}` : String(err);
  }
  return {
    isPromptTemplate: template instanceof PromptTemplate,
    id: template.id,
    name: template.name,
    version: template.version,
    messages: template.messages,
    model: template.model_configuration?.model_name,
    temperature: template.model_configuration?.temperature,
    compiled,
  };
}

const COMPILED = [
  { role: "system", content: "You are kind." },
  { role: "user", content: "Hello world" },
];

const expected = (id: string, version: string) => ({
  isPromptTemplate: true,
  id,
  name: NAME,
  version,
  messages: MESSAGES,
  model: "gpt-4.1",
  temperature: 0.2,
  compiled: COMPILED,
});

// --- getTemplateByName ----------------------------------------------------------------------------------------

describe("Prompt.getTemplateByName() reads the template out of the label lookup's { status, result } envelope", () => {
  test("an explicit version returns the template of that version", async () => {
    const { listener, options } = await setUp(labelLookup);
    const template = await Prompt.getTemplateByName(NAME, { ...options, version: "v2" } as any);
    expect(read(template, options)).toEqual(expected("tpl-v2", "v2"));
    expect(listener.requests).toEqual([`GET ${LABEL_ROUTE}?name=${NAME}&version=v2`]);
  });

  test("an explicit label returns the template version of that label", async () => {
    const { listener, options } = await setUp(labelLookup);
    const template = await Prompt.getTemplateByName(NAME, { ...options, label: "staging" } as any);
    expect(read(template, options)).toEqual(expected("tpl-staging", "v3"));
    expect(listener.requests).toEqual([`GET ${LABEL_ROUTE}?name=${NAME}&label=staging`]);
  });

  test("with neither, the template version of the production label is returned", async () => {
    const { listener, options } = await setUp(labelLookup);
    const template = await Prompt.getTemplateByName(NAME, options as any);
    expect(read(template, options)).toEqual(expected("tpl-production", "v1"));
    expect(listener.requests).toEqual([`GET ${LABEL_ROUTE}?name=${NAME}&label=production`]);
  });

  test.each([{ version: "v2" }, { label: "staging" }, {}])("%j: the status and the result of the answer can be read, and are not listed", async (selector) => {
    const { options } = await setUp(labelLookup);
    const template: any = await Prompt.getTemplateByName(NAME, { ...options, ...selector } as any);
    expect([template.status, template.result.name, template.result.prompt_config[0].configuration.model]).toEqual([true, NAME, "gpt-4.1"]);
    expect(JSON.parse(JSON.stringify(template))).not.toHaveProperty("result");
    expect(Object.keys(template)).not.toContain("result");
  });

  test("a status of the template itself stays", async () => {
    const { options } = await setUp(() => json(200, { status: true, result: { ...savedTemplate("tpl", "v1"), status: "completed" } }));
    const template: any = await Prompt.getTemplateByName(NAME, { ...options, version: "v1" } as any);
    expect([template.status, template.result.status]).toEqual(["completed", "completed"]);
  });

  test.each([{ version: "v2" }, { label: "staging" }, {}])("%j: the template compiles as a prompt does", async (selector) => {
    const { options } = await setUp(labelLookup);
    const template = await Prompt.getTemplateByName(NAME, { ...options, ...selector } as any);
    expect(template.compile({ who: "world" })).toEqual(COMPILED);
    expect(Object.keys(template)).not.toContain("compile");
    // A template read from the platform holds its text in parts, and has a system message that can be empty.
    template.messages = [
      { role: "system", content: [{ type: "text", text: "" }] },
      { role: "user", content: [{ type: "text", text: "Hello {{ who }}" }] },
    ];
    const prompt = new Prompt(template, options as any);
    closers.push(() => prompt.close());
    expect(template.compile({ who: "world" })).toEqual(prompt.compile({ who: "world" }));
    expect(template.compile({ who: "world" }, { plainText: true })).toEqual([{ role: "user", content: "Hello world" }]);
  });

  test("a fallback template compiles too, and stays the object of the caller", async () => {
    const { options } = await setUp(() => json(404, { result: "not here" }));
    const warn = jest.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const own = new PromptTemplate({ name: "own", messages: MESSAGES });
      const template = await Prompt.getTemplateByName(NAME, { ...options, fallback: own } as any);
      expect(template).toBe(own);
      expect(template.compile({ who: "world" })).toEqual(COMPILED);
      expect(Object.keys(template)).not.toContain("compile");
      const frozen = await Prompt.getTemplateByName(NAME, { ...options, fallback: Object.freeze(new PromptTemplate({ messages: MESSAGES })) } as any);
      expect(frozen.compile({ who: "world" })).toEqual(COMPILED);
      const bare = await Prompt.getTemplateByName(NAME, { ...options, fallback: { name: "own" } } as any);
      expect(bare.compile({ who: "world" })).toEqual([]);
    } finally {
      warn.mockRestore();
    }
  });

  test.each([
    ["404", json(404, { result: "not here" })],
    ["400 with the words of the server", json(400, { status: false, result: "Failed to retrieve template: No PromptTemplate matches the given query." })],
  ])("a name that does not exist is in the error: %s", async (_name, reply) => {
    const { options } = await setUp(() => reply);
    for (const call of [
      () => Prompt.getTemplateByName("no such & prompt", { ...options, version: "v1" } as any),
      () => Prompt.getTemplateByName("no such & prompt", { ...options, label: "staging" } as any),
      () => Prompt.getTemplateByName("no such & prompt", options as any),
      () => Prompt.deleteTemplateByName("no such & prompt", options as any),
    ]) {
      await expect(call()).rejects.toMatchObject({ name: "TemplateNotFound", message: expect.stringContaining("'no such & prompt'") });
    }
  });

  test("control: when the production label has no version and allowDefaultFallback is set, the flat template of the lookup by name is returned", async () => {
    const { listener, options } = await setUp(fallbackLookup);
    const template = await Prompt.getTemplateByName(NAME, { ...options, allowDefaultFallback: true } as any);
    expect(read(template, options)).toEqual(expected("tpl-by-name", "v4"));
    expect(listener.requests).toEqual([`GET ${LABEL_ROUTE}?name=${NAME}&label=production`, `GET ${BY_NAME_ROUTE}?name=${NAME}`]);
  });

  test("when the production label has no version and allowDefaultFallback is set, the wrapped template of the lookup by name is returned", async () => {
    const { listener, options } = await setUp(wrappedFallbackLookup);
    const template = await Prompt.getTemplateByName(NAME, { ...options, allowDefaultFallback: true } as any);
    expect(read(template, options)).toEqual(expected("tpl-by-name", "v4"));
    expect(listener.requests).toEqual([`GET ${LABEL_ROUTE}?name=${NAME}&label=production`, `GET ${BY_NAME_ROUTE}?name=${NAME}`]);
  });

  test("a redirected lookup (its URL then carries the query) returns the template of that version", async () => {
    const { listener, options } = await setUp(movedLabelLookup);
    const template = await Prompt.getTemplateByName(NAME, { ...options, version: "v2" } as any);
    expect(read(template, options)).toEqual(expected("tpl-v2", "v2"));
    expect(listener.requests).toEqual([
      `GET ${LABEL_ROUTE}?name=${NAME}&version=v2`,
      `GET ${MOVED}${LABEL_ROUTE}?name=${NAME}&version=v2`,
    ]);
  });
});

// --- deleteTemplateByName -------------------------------------------------------------------------------------

describe("Prompt.deleteTemplateByName() deletes the template that the label lookup's envelope names", () => {
  test("the DELETE request goes to the id of the template in `result`", async () => {
    const { listener, options } = await setUp(deleteLookup);
    await expect(Prompt.deleteTemplateByName(NAME, options as any)).resolves.toBe(true);
    expect(listener.requests).toEqual([`GET ${BY_NAME_ROUTE}?name=${NAME}`, `DELETE ${TEMPLATES_ROUTE}tpl-delete`]);
  });
});

// --- open -----------------------------------------------------------------------------------------------------

describe("Prompt.open() adopts the template of the production label", () => {
  test("a template with a name that the label lookup finds is replaced by the saved template, with no create request", async () => {
    const { listener, options } = await setUp(labelLookup);
    const client = new Prompt(new PromptTemplate({ name: NAME, messages: [{ role: "user", content: "draft" } as any] }), options as any);
    closers.push(() => client.close());
    const opened = await client.open();
    expect(opened).toBe(client);
    expect({
      id: client.template?.id,
      version: client.template?.version,
      messages: client.template?.messages,
      compiled: client.compile({ who: "world" }),
    }).toEqual({ id: "tpl-production", version: "v1", messages: MESSAGES, compiled: COMPILED });
    expect(listener.requests).toEqual([`GET ${LABEL_ROUTE}?name=${NAME}&label=production`]);
  });
});
