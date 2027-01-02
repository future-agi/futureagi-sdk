import http from "node:http";
import { FutureAGIClient, Sandbox } from "../index";
import type { FutureAGIClientConfig } from "../sandbox";

const KEYS = { apiKey: "synthetic-key", secretKey: "synthetic-secret" };
const PLATFORM = "https://platform.example/sb";
const OMEGA = "https://omega.example/api";
const BASE = "https://base.example";
const VARIABLES = [
  "FI_API_KEY", "FI_SECRET_KEY", "FI_BASE_URL", "OMEGA_BASE_URL", "FI_PLATFORM_BASE_URL", "FUTUREAGI_OMEGA_API_KEY",
  "FI_WORKSPACE_ID", "FI_ORGANIZATION_ID",
];

const environment = { ...process.env };
let requested: string[];
beforeEach(() => {
  requested = [];
  for (const name of VARIABLES) delete process.env[name];
});
afterEach(() => {
  process.env = { ...environment };
});

async function connect(config: FutureAGIClientConfig): Promise<string[]> {
  const client = new FutureAGIClient({
    ...config,
    fetch: async (input) => {
      requested.push(String(input));
      return Response.json({ sandbox: { id: "sb-1" } });
    },
  });
  await client.sandboxes.connect("sb-1");
  return requested;
}

test.each([
  [{ platformBaseUrl: `${PLATFORM}/`, baseUrl: BASE }, PLATFORM],
  [{ baseUrl: BASE }, `${BASE}/omega/api`],
  [{ baseUrl: `${BASE}/omega/api/` }, `${BASE}/omega/api`],
])("%j goes before the environment", async (config, address) => {
  for (const name of ["FI_BASE_URL", "OMEGA_BASE_URL", "FI_PLATFORM_BASE_URL"]) process.env[name] = "https://environment.example";
  expect(await connect({ ...KEYS, ...config })).toEqual([`${address}/workspace/sandboxes/sb-1`]);
});

test.each<[Record<string, string>, string]>([
  [{ FI_PLATFORM_BASE_URL: PLATFORM, OMEGA_BASE_URL: OMEGA, FI_BASE_URL: BASE }, PLATFORM],
  [{ OMEGA_BASE_URL: OMEGA, FI_BASE_URL: BASE }, OMEGA],
  [{ FI_BASE_URL: BASE }, `${BASE}/omega/api`],
  [{ OMEGA_BASE_URL: " " }, "https://api.futureagi.com/omega/api"],
  [{}, "https://api.futureagi.com/omega/api"],
])("the environment %j", async (variables, address) => {
  Object.assign(process.env, variables);
  expect(await connect(KEYS)).toEqual([`${address}/workspace/sandboxes/sb-1`]);
});

test("a token needs an address", () => {
  expect(() => new FutureAGIClient({ platformToken: "synthetic-token" })).toThrow("missing_base_url");
});

test("other platform calls keep the address of the platform", async () => {
  const client = new FutureAGIClient({
    ...KEYS,
    baseUrl: BASE,
    fetch: async (input) => {
      requested.push(String(input));
      return Response.json({});
    },
  });
  await client.platform!.request("GET", "/model-hub/x");
  expect(requested).toEqual([`${BASE}/model-hub/x`]);
});

describe("the Sandbox class without a client", () => {
  let server: http.Server;
  let origin: string;
  beforeEach(async () => {
    server = http.createServer((request, response) => {
      requested.push(`${request.url} ${request.headers["x-api-key"] ?? request.headers.authorization}`);
      response.setHeader("content-type", "application/json").end(JSON.stringify({ sandbox: { id: "sb-1" }, caps: {} }));
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    origin = `http://127.0.0.1:${(server.address() as { port: number }).port}`;
  });
  afterEach(() => new Promise((resolve) => server.close(resolve)));

  test("uses the address of FI_BASE_URL", async () => {
    Object.assign(process.env, { FI_API_KEY: "synthetic-key", FI_SECRET_KEY: "synthetic-secret", FI_BASE_URL: origin });
    await Sandbox.connect("sb-1");
    await Sandbox.create();
    await Sandbox.templates();
    expect(requested).toEqual([
      "/omega/api/workspace/sandboxes/sb-1 synthetic-key",
      "/omega/api/workspace/sandboxes synthetic-key",
      "/omega/api/workspace/sandboxes/settings synthetic-key",
    ]);
  });

  test("uses the token and the address of a self-hosted server", async () => {
    Object.assign(process.env, { FUTUREAGI_OMEGA_API_KEY: "synthetic-token", OMEGA_BASE_URL: origin });
    await Sandbox.connect("sb-1");
    expect(requested).toEqual(["/workspace/sandboxes/sb-1 Bearer synthetic-token"]);
  });
});
