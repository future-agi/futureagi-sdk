import { Client } from "../platform";
import { FutureAGIClient, Sandbox } from "../sandbox";
import type { SandboxCreateOptions } from "../sandbox";

const URL = "http://127.0.0.1:4100/omega/api";
const KEYS = { apiKey: "synthetic-key", secretKey: "synthetic-secret" };
const FIELDS = new Set(["name", "template", "image", "size", "limits", "metadata", "envs"]);
const CAPS = { templates: [{ id: "base" }, { id: "python-data" }], sizes: [{ id: "small" }] };
const ACTIVITY = [3, 2, 1].map((exitCode) => ({ verb: "sandbox.exec", detail: { exitCode } }));

let created: Record<string, unknown>[];
beforeEach(() => {
  created = [];
});

function create(body: Record<string, unknown>): Response {
  created.push(body);
  const refused =
    Object.keys(body).some((field) => !FIELDS.has(field)) ||
    ("template" in body && "image" in body) ||
    !["base", "python-data", undefined].includes(body.template as string | undefined);
  return refused
    ? Response.json({ message: "refused" }, { status: 400 })
    : Response.json({ sandbox: { id: "sb-1", state: "active" } }, { status: 201 });
}

/** Takes and refuses what the service does. */
const service = async (input: string | globalThis.URL, init?: RequestInit): Promise<Response> => {
  const route = `${init?.method} ${String(input).split("/workspace/sandboxes")[1]}`;
  if (route === "POST ") return create(JSON.parse(String(init?.body)));
  if (route === "GET /settings") return Response.json({ settings: {}, caps: CAPS });
  if (route.startsWith("GET /sb-1/activity")) return Response.json({ activity: ACTIVITY });
  const state = { "POST /sb-1/hibernate": "hibernated", "DELETE /sb-1": "destroyed" }[route] ?? "active";
  return Response.json({ schemaVersion: "v1", sandbox: { id: "sb-1", state } });
};

const platform = () => new Client({ ...KEYS, baseUrl: URL, fetch: service });
const facade = () => new FutureAGIClient({ ...KEYS, platformBaseUrl: URL, fetch: service });

describe.each([
  ["Sandbox.create", (options?: SandboxCreateOptions) => Sandbox.create({ ...options, client: platform() })],
  ["client.sandboxes.create", (options?: SandboxCreateOptions) => facade().sandboxes.create(options)],
])("%s", (_, open) => {
  test.each<[SandboxCreateOptions | undefined, Record<string, unknown>]>([
    [undefined, {}],
    [{ name: "a" }, { name: "a" }],
    [{ image: "registry/app:1" }, { image: "registry/app:1" }],
    [{ template: "python-data", size: "small" }, { template: "python-data", size: "small" }],
    [{ env: { A: "b" }, metadata: { team: "x" } }, { envs: { A: "b" }, metadata: { team: "x" } }],
    [{ cpu: 2, memoryGb: 0.5 }, { limits: { cpus: 2, memoryMb: 512 } }],
    [{ body: { name: "a", template: "base" }, template: "python-data" }, { name: "a", template: "python-data" }],
  ])("%j sends only what was asked for", async (options, sent) => {
    expect((await open(options)).id).toBe("sb-1");
    expect(created).toEqual([sent]);
  });
});

test("templates and sizes of the server", async () => {
  expect(await Sandbox.templates({ client: platform() })).toEqual(CAPS);
});

test("a change of state returns the record of the sandbox", async () => {
  const sandbox = await facade().sandboxes.connect("sb-1");
  expect([await sandbox.hibernate(), await sandbox.resume(), await sandbox.delete()]).toEqual([
    { id: "sb-1", state: "hibernated" },
    { id: "sb-1", state: "active" },
    { id: "sb-1", state: "destroyed" },
  ]);
});

test("logs with a limit are the newest", async () => {
  const sandbox = await facade().sandboxes.connect("sb-1");
  expect((await sandbox.logs()).activity).toHaveLength(3);
  expect((await sandbox.logs({ limit: 2 })).activity).toEqual(ACTIVITY.slice(0, 2));
});
